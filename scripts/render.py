#!/usr/bin/env python3
"""
Audio reconstruction: background bed + translated segments on an absolute timeline.

Why this exists
---------------
Rask's free plan gives us one rendered video per chunk and one audio file per
segment. The rendered video cannot be re-cut for text edits, and its background
is glued to the (old) translated voice. So for the final film we rebuild the
sound track from scratch:

    final audio  =  background stem of the ORIGINAL video  (DBS-TIGER)
                  + every approved segment audio, placed at its absolute time

That single choice solves three problems at once:

* the original speaker is gone, music/effects stay untouched
* background stays continuous across the whole film (no jump at chunk seams)
* merge order stops mattering: every segment carries an absolute timestamp,
  so chunks can be dubbed in any order / in parallel / re-run individually
* chunk length stops influencing quality: chunks are only a transport unit
  (we keep ~55s to minimise projects and account overhead)

If text was edited, only that segment's audio changes; the background never
needs re-rendering.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import importlib.util
import shutil
import subprocess
import sys
from typing import Callable, Optional

SR = 44100
# bump when the mix graph changes so cached previews are rebuilt
MIX_VERSION = 5


def log(*a):
    print(*a, flush=True)


def probe_duration(path: str) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", path], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def measure_mean_db(path: str) -> Optional[float]:
    """Mean level of a file in dBFS (volumedetect), used for a static bed gain."""
    p = subprocess.run(["ffmpeg", "-hide_banner", "-i", path, "-af", "volumedetect",
                        "-f", "null", "-"], capture_output=True, text=True)
    m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", p.stderr or "")
    return float(m.group(1)) if m else None


def probe_height(path: str) -> int:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "stream=height", "-of", "default=nw=1:nk=1", path],
                       capture_output=True, text=True)
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def run(cmd: list[str], check: bool = True) -> int:
    p = subprocess.run(cmd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"command failed: {' '.join(cmd[:4])} ...\n{p.stderr[-1200:]}")
    return p.returncode


# ---------------------------------------------------------------------------
# background
# ---------------------------------------------------------------------------
def extract_audio(video: str, wav: str, start: float = 0.0, duration: Optional[float] = None) -> str:
    os.makedirs(os.path.dirname(wav) or ".", exist_ok=True)
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", video]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vn", "-ac", "2", "-ar", str(SR), wav]
    run(cmd)
    return wav


# Engine used to pull the speaker out of the original soundtrack:
#   mdx      MDX-Net (default: fast on CPU, trained for instrumental)
#   dbs      DBS-TIGER-DnR, trained for dialogue vs music+sfx (great, slow)
#   roformer BS-RoFormer through audio-separator (best for music, slower)
#   demucs   htdemucs two stems (last resort)
# `auto` takes the first one that is actually installed.
# Order = preference for `auto`. MDX-Net measured ~1.8x realtime on CPU while
# DBS-TIGER runs ~0.1x (10x the audio length) - same idea, 17x the cost.
BG_ENGINES = ("mdx", "dbs", "roformer", "demucs")

def tool_path(name: str) -> Optional[str]:
    """shutil.which, plus the bin/ next to the running interpreter (venvs)."""
    found = shutil.which(name)
    if found:
        return found
    cand = os.path.join(os.path.dirname(sys.executable), name)
    return cand if os.path.exists(cand) else None

def engine_available(name: str) -> bool:
    if name == "demucs":
        return tool_path("demucs") is not None
    if name in ("roformer", "mdx"):
        return tool_path("audio-separator") is not None
    if name == "dbs":
        return importlib.util.find_spec("dbs") is not None
    return False

def pick_engine(wanted: str = "") -> str:
    """
    Resolve the engine. `auto` (and the legacy value `demucs`, which the bot
    stored before the engine existed) means "best one installed", in the order
    of BG_ENGINES. An explicit engine is honoured when it is installed.
    """
    wanted = (wanted or "").lower()
    if wanted in ("", "auto", "demucs"):
        wanted = ""
    if wanted and wanted not in BG_ENGINES:
        log(f"  [bg] unknown engine {wanted!r}, falling back to auto")
        wanted = ""
    if wanted:
        if engine_available(wanted):
            return wanted
        log(f"  [bg] {wanted} is not installed, falling back to auto")
    for name in BG_ENGINES:
        if engine_available(name):
            return name
    raise RuntimeError(
        "no background separation engine is installed (need audio-separator, "
        "dbs or demucs) - refusing to fall back to the original voice track")

def separate_background(wav: str, outdir: str, wanted: str = "") -> str:
    """
    Return the music+effects stem of `wav` (speaker removed).

    The bed is never normalised or boosted: it keeps the level it had in the
    original mix. A failure is fatal - silently mixing the original voice back
    in is exactly what made the output unusable before.
    """
    engine = pick_engine(wanted)
    base = os.path.splitext(os.path.basename(wav))[0]
    target = os.path.join(outdir, "beds", base, f"{engine}.wav")
    if os.path.exists(target) and os.path.getsize(target) > 20000:
        log(f"  [bg] cached {engine} bed: {os.path.basename(target)}")
        return target
    os.makedirs(os.path.dirname(target), exist_ok=True)
    helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bg_separate.py")
    log(f"  [bg] separating the speaker out with {engine} ...")
    run([sys.executable, helper, "--engine", engine,
         "--input", wav, "--output", target])
    if not os.path.exists(target) or os.path.getsize(target) < 20000:
        raise RuntimeError(f"{engine} produced an empty background bed")
    return target

def assembled_bed(work: str, state: dict) -> Optional[str]:
    """
    Join the per-chunk beds produced by the parallel `sep` jobs into one
    film-long track. Each piece is trimmed/padded to its exact sample count, so
    26 chunks cannot drift even by a sample.

    Returns None when any chunk is missing (older runs, local review) - the
    caller then separates the film itself, which is correct but much slower.
    """
    import numpy as np
    import soundfile as sf

    total = float(state["source"]["duration"] or 0.0)
    if total <= 0:
        return None
    pieces = []
    for chunk in state["chunks"]:
        name = f"bed_{int(chunk['index']):03d}.wav"
        p = next((os.path.join(work, d, name) for d in ("beds", "dubbed")
                  if os.path.exists(os.path.join(work, d, name))), "")
        if not p or os.path.getsize(p) < 20000:
            log(f"  [bg] no per-chunk bed ({name}); separating the whole film "
                f"instead - this is much slower")
            return None
        pieces.append((chunk, p))
    if not pieces:
        return None

    out = os.path.join(work, "review", "bg", "full_bed.wav")
    if os.path.exists(out) and os.path.getsize(out) > 20000:
        return out
    os.makedirs(os.path.dirname(out), exist_ok=True)

    n_total = int(round(total * SR))
    bed = np.zeros((n_total, 2), dtype=np.float32)
    for chunk, path in pieces:
        data, sr = sf.read(path, dtype="float32", always_2d=True)
        if sr != SR:
            raise RuntimeError(f"{path}: expected {SR} Hz, found {sr}")
        if data.shape[1] == 1:
            data = np.repeat(data, 2, axis=1)
        start = int(round(float(chunk["start"]) * SR))
        need = int(round((float(chunk["end"]) - float(chunk["start"])) * SR))
        piece = data[:need, :2]
        if len(piece) < need:
            piece = np.pad(piece, ((0, need - len(piece)), (0, 0)))
        limit = min(need, n_total - start)
        if limit <= 0:
            continue
        bed[start:start + limit] = piece[:limit]

    sf.write(out, bed, SR, subtype="FLOAT")
    log(f"  [bg] joined {len(pieces)} chunk beds -> {os.path.basename(out)} "
        f"({total:.1f}s)")
    return out

def background_bed(work: str, source: str, start: float, duration: float,
                   key: str, mode: str = "auto") -> tuple[str, str]:
    """
    Returns (path, engine_used).

    mode: auto | dbs | roformer | demucs | source | none
    `source` keeps the original voice under the dub (opt-in only, for
    comparison) and `none` produces silence.
    """
    bgdir = os.path.join(work, "review", "bg")
    os.makedirs(bgdir, exist_ok=True)
    if mode == "none":
        return "", "none"

    wav = os.path.join(bgdir, f"{key}.wav")
    if not os.path.exists(wav):
        extract_audio(source, wav, start, duration)

    if mode == "source":
        return wav, "source"

    wanted = "" if mode in ("", "auto", "demucs") else mode
    bed = separate_background(wav, bgdir, wanted)
    return bed, os.path.splitext(os.path.basename(bed))[0]

# ---------------------------------------------------------------------------
# mixing
# ---------------------------------------------------------------------------
def build_mix(background: str, segments: list[dict], total: float, out: str,
              bg_gain: float = 1.0, normalize: bool = True) -> str:
    """
    segments: [{audio, start (seconds, absolute in the mix), tempo}]

    The two stems keep their own levels: the bed is not boosted or normalised.
    That is the whole point of the separation - the music/sfx stay exactly as
    loud as they were in the original mix, and only the speaker is replaced.
    """
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", background]
    for s in segments:
        cmd += ["-i", s["audio"]]

    graph: list[str] = []
    fmt = f"aformat=sample_fmts=fltp:sample_rates={SR}:channel_layouts=stereo"
    labels = "[b]"
    chain_bg = f"[0:a]{fmt}"
    if bg_gain != 1.0:
        chain_bg += f",volume={bg_gain:.2f}"
    chain_bg += "[b]"
    graph.append(chain_bg)

    for i, s in enumerate(segments):
        delay = max(0, int(round(s["start"] * 1000)))
        chain = f"[{i + 1}:a]{fmt}"
        tempo = float(s.get("tempo") or 1.0)
        if abs(tempo - 1.0) > 0.01:
            chain += f",atempo={tempo:.4f}"
        chain += f",adelay=delays={delay}:all=1[a{i}]"
        graph.append(chain)
        labels += f"[a{i}]"

    n = len(segments) + 1
    tail = f"amix=inputs={n}:duration=first:normalize=0"
    if normalize:
        # Peak safety only: a limiter cannot pump the way loudnorm does.
        tail += ",alimiter=limit=0.95:level=disabled"
    tail += ",aresample=48000"
    graph.append(f"{labels}{tail}[out]")

    codec = ["-c:a", "pcm_s16le"] if out.lower().endswith(".wav") else ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-filter_complex", ";".join(graph), "-map", "[out]",
            "-ar", "48000"] + codec + ["-t", f"{total:.3f}", out]
    run(cmd)
    return out


def build_silence(total: float, out: str) -> str:
    run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"anullsrc=r={SR}:cl=stereo", "-t", f"{total:.3f}",
         "-c:a", "aac", "-b:a", "192k", out])
    return out


# ---------------------------------------------------------------------------
# chunk preview (what the reviewer listens to before approving)
# ---------------------------------------------------------------------------
def chunk_preview(work: str, chunk: dict, segments: list[dict],
                  mode: str = "auto") -> str:
    """
    Build (and cache) a preview mix for one chunk: original background +
    the current audio of every segment of that chunk.
    """
    total = float(chunk["end"]) - float(chunk["start"])
    sig = hashlib.sha1(json.dumps(
        {"v": MIX_VERSION, "mode": mode,
         "segs": [[s["id"], s.get("version"), round(s["start"] - chunk["start"], 3)] for s in segments]}
    ).encode()).hexdigest()[:10]
    cache_dir = os.path.join(work, "review", "previews")
    os.makedirs(cache_dir, exist_ok=True)
    out = os.path.join(cache_dir, f"chunk_{chunk['index']:03d}_{sig}.m4a")
    if os.path.exists(out):
        return out

    source = os.path.join(work, "source.mp4")
    name = f"bed_{int(chunk['index']):03d}.wav"
    prec = next((os.path.join(work, d, name) for d in ("beds", "dubbed")
                 if os.path.exists(os.path.join(work, d, name))), "")
    if prec and os.path.getsize(prec) > 20000:
        bg, used = prec, "precomputed"
    else:
        bg, used = background_bed(work, source, chunk["start"], total,
                                  f"chunk_{chunk['index']:03d}", mode)

    rel = []
    for s in segments:
        start = max(0.0, s["start"] - float(chunk["start"]))
        dur = probe_duration(s["audio"]) or 0.0
        slot = max(0.4, s["end"] - s["start"])
        tempo = 1.0
        if dur > slot * 1.05:
            tempo = min(dur / slot, 1.35)
        rel.append({"audio": s["audio"], "start": start, "tempo": tempo})

    if used == "none":
        tmp_bg = os.path.join(cache_dir, f"chunk_{chunk['index']:03d}_silence.wav")
        if not os.path.exists(tmp_bg):
            run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                 f"anullsrc=r={SR}:cl=stereo", "-t", f"{total:.3f}", tmp_bg])
        bg = tmp_bg

    # keep the preview short enough for the browser
    build_mix(bg, rel, min(total, probe_duration(bg) or total), out)
    return out


# ---------------------------------------------------------------------------
# final render
# ---------------------------------------------------------------------------
QUALITY_HEIGHTS = {"source": None, "2160p": 2160, "1440p": 1440,
                   "1080p": 1080, "720p": 720, "480p": 480, "360p": 360}


def render_final(work: str, state: dict, quality: str, out: str,
                 mode: str = "auto",
                 progress: Optional[Callable[[str], None]] = None) -> dict:
    """
    state['chunks'][i]['segments'][j] with fields:
      audio, start, end, chunk_start, approved, id
    Only approved segments are used.
    """
    say = progress or log
    source = os.path.join(work, "source.mp4")
    total = float(state["source"]["duration"])

    say("ساخت بستر پس‌زمینه (بدون گفتار) از ویدیوی اصلی…")
    bed = assembled_bed(work, state)
    if bed:
        bg, used = bed, "precomputed"
    else:
        bg, used = background_bed(work, source, 0.0, total, "full", mode)
    if used == "source":
        say("⚠️ حالت «صدای اصلی» انتخاب شده؛ گوینده‌ی اصلی زیر دوبله شنیده می‌شود.")
        bg_gain = 0.25
    elif used == "none":
        say("⚠️ حالت بدون پس‌زمینه انتخاب شده است.")
        tmp = os.path.join(work, "review", "bg", "silence.wav")
        if not os.path.exists(tmp):
            os.makedirs(os.path.dirname(tmp), exist_ok=True)
            run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                 f"anullsrc=r={SR}:cl=stereo", "-t", f"{total:.3f}", tmp])
        bg = tmp
        bg_gain = 0.0
    elif used == "precomputed":
        say("بستر از تکه‌های جدا‌شده‌ی همان چانک‌ها ساخته شد (بدون تغییر سطح).")
        bg_gain = 1.0
    else:
        say(f"بستر با موتور {used} جدا شد (بدون تغییر سطح).")
        bg_gain = 1.0

    say("چیدن سگمنت‌ها روی خط زمانی مطلق…")
    segs = []
    for chunk in state["chunks"]:
        for s in chunk["segments"]:
            if not s.get("approved"):
                continue
            start_abs = float(chunk["start"]) + float(s["start"])
            slot = max(0.4, float(s["end"]) - float(s["start"]))
            dur = probe_duration(s["audio"]) or 0.0
            tempo = 1.0
            if dur > slot * 1.05:
                tempo = min(dur / slot, 1.35)
            segs.append({"audio": s["audio"], "start": start_abs, "tempo": tempo})
    if not segs:
        raise RuntimeError("no approved segments")

    say(f"میکس {len(segs)} سگمنت روی {total:.1f} ثانیه…")
    audio = os.path.join(work, "review", "final.wav")
    tmp_audio = audio[:-4] + ".part.wav"
    build_mix(bg, segs, total, tmp_audio, bg_gain=bg_gain)
    os.replace(tmp_audio, audio)

    say("چسباندن صدا به ویدیو و اعمال کیفیت…")
    h = QUALITY_HEIGHTS.get(quality)
    src_h = probe_height(source)
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", source, "-i", audio,
           "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-crf", "20",
           "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac",
           "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", "-shortest"]
    if h and (src_h == 0 or h < src_h):
        cmd += ["-vf", f"scale=-2:{h}"]
    # Render to a temp name and rename atomically: the CI job treats the mere
    # existence of final.mp4 as "done", so it must never see a partial file.
    tmp = out[:-4] + ".part.mp4" if out.endswith(".mp4") else out + ".part"
    cmd.append(tmp)
    run(cmd)
    os.replace(tmp, out)
    size = os.path.getsize(out)
    say(f"خروجی ساخته شد: {os.path.basename(out)} ({size / 1e6:.1f} MB)")
    return {"path": out, "size": size, "duration": probe_duration(out),
            "background": used, "segments": len(segs)}
