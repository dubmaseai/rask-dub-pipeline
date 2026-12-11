#!/usr/bin/env python3
"""
Isolate the background of a soundtrack: everything except the speaker.

    input.wav  ->  output.wav    (music + effects, speaker removed, same level)

The dub pipeline needs exactly this: throw the original voice away, keep the
music/effects untouched, then place Rask's voice on top.

Engines
-------
dbs        DBS-TIGER-DnR (Tsinghua, 1M params). Trained on the DnR corpus,
           i.e. literally "dialogue vs music vs sound effects", which is our
           task - not "vocals vs instrumental" of a song. Small enough for a
           4-vCPU GitHub runner (no GPU required).
roformer   BS-RoFormer through audio-separator. Best separation scores for
           music (SDR 12.9), but it was trained on songs, not film dialogue,
           and it is several times slower on CPU.
mdx        UVR MDX-Net through audio-separator. Much lighter than RoFormer,
           trained for instrumental extraction.
demucs     htdemucs --two-stems=vocals. The old default, kept as last resort.

No gain is applied: the bed keeps the level it had in the original mix, so the
music/sfx sit exactly where the mixer put them.
"""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys

DBS_MODEL = os.environ.get("DBS_MODEL", "JusperLee/DBS-TIGER-DnR")
ROFORMER_MODEL = os.environ.get("ROFORMER_MODEL",
                                "model_bs_roformer_ep_317_sdr_12.9755.ckpt")
# MDX-Net is far lighter on CPU than RoFormer (a few times faster than the
# audio it processes) and was trained for instrumental extraction.
MDX_MODEL = os.environ.get("MDX_MODEL", "UVR-MDX-NET-Inst_HQ_5.onnx")
# 6 s windows with a 3 s hop is the DnR recipe the model was trained with.
DBS_PROTOCOL = {"mode": "chunked", "chunk_seconds": 6.0, "hop_seconds": 3.0}
BLOCK_SECONDS = float(os.environ.get("BG_BLOCK_SECONDS", "240"))
# Windows are evaluated in batches: a 1M-parameter model on CPU is dominated by
# per-call overhead, so 8 windows per forward pass is several times faster than
# the library's one-by-one loop.
BATCH = int(os.environ.get("BG_BATCH", "1"))
THREADS = os.environ.get("BG_THREADS", "")
BLOCK_OVERLAP = float(os.environ.get("BG_BLOCK_OVERLAP", "2"))
CENTER_ONLY = os.environ.get("BG_CENTER", "") not in ("", "0", "false")


def which_tool(name: str):
    """shutil.which, plus the bin/ next to the running interpreter (venvs)."""
    found = shutil.which(name)
    if found:
        return found
    cand = os.path.join(os.path.dirname(sys.executable), name)
    return cand if os.path.exists(cand) else None


def log(*a) -> None:
    print(*a, flush=True)


def run(cmd: list[str], check: bool = True) -> int:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd[:4])} ...\n{p.stderr[-1500:]}")
    return p.returncode


# ---------------------------------------------------------------------------
# DBS-TIGER (dialogue / music / sfx)
# ---------------------------------------------------------------------------
def _dbs_piece(model, mix, sr: int):
    """Separate one block with sliding windows, batched, overlap-added."""
    import numpy as np
    import torch
    from dbs.engine.inference import model_output

    chunk = int(round(sr * DBS_PROTOCOL["chunk_seconds"]))
    hop = max(1, int(round(sr * DBS_PROTOCOL["hop_seconds"])))
    n = len(mix)
    if n <= chunk:
        pad = max(0, chunk - n)
        t = torch.from_numpy(np.pad(mix, (0, pad))).view(1, 1, -1)
        with torch.inference_mode():
            out = model_output(model, t)[0, :, :n]   # [sources, samples]
        return out.numpy()

    starts = list(range(0, n - chunk + 1, hop))
    if starts[-1] != n - chunk:
        starts.append(n - chunk)

    acc = np.zeros((3, n), dtype=np.float32)
    weight = np.zeros(n, dtype=np.float32)
    for i in range(0, len(starts), max(1, BATCH)):
        group = starts[i:i + max(1, BATCH)]
        parts = [mix[s:s + chunk] for s in group]
        batch = torch.from_numpy(np.stack(parts)).unsqueeze(1)
        with torch.inference_mode():
            est = model_output(model, batch)   # [B, sources, chunk]
        est = est.numpy()
        for j, s in enumerate(group):
            acc[:, s:s + chunk] += est[j]
            weight[s:s + chunk] += 1.0
        log(f"  [dbs] windows {min(i + len(group), len(starts))}/{len(starts)}")
    return acc / np.maximum(weight, 1e-6)


def _dbs_stem(model, mix, sr: int):
    """music+sfx of one mono signal, as numpy, with block crossfade."""
    import numpy as np

    n = len(mix)
    if n == 0:
        return mix
    block = int(BLOCK_SECONDS * sr)
    overlap = int(BLOCK_OVERLAP * sr)
    if block <= overlap:
        block, overlap = n, 0

    out = np.zeros(n, dtype=np.float32)
    weight = np.zeros(n, dtype=np.float32)
    fade = np.linspace(0.0, 1.0, overlap, dtype=np.float32) if overlap else None

    start = 0
    while start < n:
        end = min(start + block, n)
        stems = _dbs_piece(model, np.ascontiguousarray(mix[start:end]), sr)
        seg = (stems[0] + stems[1])[: end - start]

        w = np.ones(len(seg), dtype=np.float32)
        if fade is not None and start > 0:
            k = min(overlap, len(seg))
            w[:k] = fade[:k]
        if fade is not None and end < n:
            k = min(overlap, len(seg))
            w[-k:] = np.minimum(w[-k:], fade[::-1][:k])
        out[start:end] += seg * w
        weight[start:end] += w
        log(f"  [dbs] {end / sr:7.1f} / {n / sr:7.1f} s")
        if end >= n:
            break
        start = end - overlap

    return out / np.maximum(weight, 1e-6)


def separate_dbs(inp: str, out: str) -> str:
    import numpy as np
    import soundfile as sf
    import torch
    from dbs.models import DBSTIGER

    if THREADS:
        torch.set_num_threads(int(THREADS))
    log(f"[bg] DBS-TIGER-DnR ({DBS_MODEL}) batch={BATCH} threads={torch.get_num_threads()}")
    model = DBSTIGER.from_pretrained(DBS_MODEL).eval()

    data, sr = sf.read(inp, dtype="float32", always_2d=True)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)

    if CENTER_ONLY:
        # Dialogue is centre-panned in almost every film: split into mid/side,
        # remove it from mid, keep side untouched -> stereo image survives.
        mid = ((data[:, 0] + data[:, 1]) / 2.0).astype(np.float32)
        side = ((data[:, 0] - data[:, 1]) / 2.0).astype(np.float32)
        bed_mid = _dbs_stem(model, mid, sr)
        bed = np.stack([bed_mid + side, bed_mid - side], axis=1)
    else:
        cols = [_dbs_stem(model, np.ascontiguousarray(data[:, ch]), sr)
                for ch in range(data.shape[1])]
        bed = np.stack(cols, axis=1)

    # 24-bit keeps the chunk artifacts small (they travel as CI artifacts) and
    # is lossless enough for a final AAC encode. Only fall back to float when
    # removing speech somehow pushed a peak above full scale.
    peak = float(np.max(np.abs(bed))) if bed.size else 0.0
    sf.write(out, bed, sr, subtype="FLOAT" if peak > 0.999 else "PCM_24")
    log(f"  [dbs] bed peak {peak:.3f}")
    return out


# ---------------------------------------------------------------------------
# BS-RoFormer / Demucs
# ---------------------------------------------------------------------------
def separate_audio_separator(inp: str, out: str, model: str) -> str:
    exe = which_tool("audio-separator")
    if not exe:
        raise RuntimeError("audio-separator is not installed")
    work = out + ".sep"
    os.makedirs(work, exist_ok=True)
    run([exe, inp, "--model_filename", model,
         "--output_dir", work, "--output_format", "WAV",
         "--single_stem", "instrumental", "--log_level", "warning"])
    hits = [f for f in glob.glob(os.path.join(work, "*.wav"))
            if "instrumental" in os.path.basename(f).lower()]
    if not hits:
        raise RuntimeError("audio-separator produced no instrumental stem")
    src = max(hits, key=os.path.getsize)
    # keep the original sample rate/format so nothing is resampled twice
    run(["ffmpeg", "-y", "-v", "error", "-i", src, "-c:a", "pcm_s24le", out])
    shutil.rmtree(work, ignore_errors=True)
    return out


def separate_roformer(inp: str, out: str) -> str:
    log(f"[bg] BS-RoFormer ({ROFORMER_MODEL})")
    return separate_audio_separator(inp, out, ROFORMER_MODEL)


def separate_mdx(inp: str, out: str) -> str:
    log(f"[bg] MDX-Net ({MDX_MODEL})")
    return separate_audio_separator(inp, out, MDX_MODEL)


def separate_demucs(inp: str, out: str) -> str:
    if not which_tool("demucs"):
        raise RuntimeError("demucs is not installed")
    work = out + ".demucs"
    os.makedirs(work, exist_ok=True)
    log("[bg] htdemucs --two-stems=vocals")
    run([which_tool("demucs"), "--two-stems=vocals", "-n", "htdemucs", "-j", "4",
         "--out", work, inp])
    hits = glob.glob(os.path.join(work, "**", "no_vocals.wav"), recursive=True)
    if not hits:
        raise RuntimeError("demucs produced no no_vocals stem")
    run(["ffmpeg", "-y", "-v", "error", "-i", hits[0], "-c:a", "pcm_s24le", out])
    shutil.rmtree(work, ignore_errors=True)
    return out


ENGINES = {"dbs": separate_dbs, "roformer": separate_roformer,
           "mdx": separate_mdx, "demucs": separate_demucs}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", default=os.environ.get("BG_ENGINE", "dbs"),
                    choices=sorted(ENGINES))
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    a = ap.parse_args()

    out_dir = os.path.dirname(a.output)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    ENGINES[a.engine](a.input, a.output)
    # A bed of silence means the engine "succeeded" while removing everything.
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                        "format=duration", "-of", "csv=p=0", a.output],
                       capture_output=True, text=True)
    if not r.stdout.strip():
        raise RuntimeError("the separated bed is unreadable")
    log(f"[bg] done: {a.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
