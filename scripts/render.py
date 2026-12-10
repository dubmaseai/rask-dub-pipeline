#!/usr/bin/env python3
"""
Audio reconstruction: background bed + translated segments on an absolute timeline.

Why this exists
---------------
Rask's free plan gives us one rendered video per chunk and one audio file per
segment. The rendered video cannot be re-cut for text edits, and its background
is glued to the (old) translated voice. So for the final film we rebuild the
sound track from scratch:

    final audio  =  background stem of the ORIGINAL video  (Demucs)
                  + every approved segment audio, placed at its absolute time

That single choice solves three problems at once:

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
import shutil
import subprocess
from typing import Callable, Optional

SR = 44100
# bump when the mix graph changes so cached previews are rebuilt
MIX_VERSION = 3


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


def demucs_available() -> bool:
    return shutil.which("demucs") is not None


def separate_background(wav: str, outdir: str, model: str = "htdemucs") -> Optional[str]:
    """Return the 'no_vocals' stem (music + ambience) of `wav`, or None."""
    if not demucs_available():
        return None
    base = os.path.splitext(os.path.basename(wav))[0]
    target = os.path.join(outdir, model, base, "no_vocals.wav")
    if os.path.exists(target):
        return target
    os.makedirs(outdir, exist_ok=True)
    rc = run(["demucs", "--two-stems=vocals", "-n", model, "-j", "2",
              "--out", outdir, wav], check=False)
    if rc != 0 or not os.path.exists(target):
        log("  [bg] demucs failed, falling back")
        return None
    return target


def background_bed(work: str, source: str, start: float, duration: float,
                   key: str, mode: str = "demucs") -> tuple[str, str]:
    """
    Returns (path, mode_used). mode: demucs | source | none
    `source` keeps the original speech under the dub at low volume (last resort),
    `none` produces silence.
    """
    bgdir = os.path.join(work, "review", "bg")
    os.makedirs(bgdir, exist_ok=True)
    if mode == "none":
        return "", "none"

    if mode in ("demucs", "source"):
        cache = os.path.join(bgdir, f"{key}_novocals.wav")
        if os.path.exists(cache):
            return cache, "demucs"
        wav = os.path.join(bgdir, f"{key}.wav")
        if not os.path.exists(wav):
            extract_audio(source, wav, start, duration)
        stem = separate_background(wav, bgdir)
        if stem:
            return stem, "demucs"
        if mode == "demucs":
            return wav, "source"
        return wav, "source"
    return "", "none"


# ---------------------------------------------------------------------------
# mixing
# ---------------------------------------------------------------------------
def build_mix(background: str, segments: list[dict], total: float, out: str,
              bg_gain: float = 0.85, normalize: bool = True,
              bg_level: bool = False, bg_target_db: float = -22.0) -> str:
    """
    segments: [{audio, start (seconds, absolute in the mix), tempo}]

    `bg_level` applies a single *static* gain to the isolated bed, measured
    once with volumedetect. Demucs does not preserve the absolute gain (the
    `no_vocals` stem comes out 6-12 dB quieter), but a dynamic loudnorm there
    pumps the music and amplifies Demucs' vocal residue, so only the offset is
    corrected - and the boost is capped.
    """
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", background]
    for s in segments:
        cmd += ["-i", s["audio"]]

    graph: list[str] = []
    fmt = f"aformat=sample_fmts=fltp:sample_rates={SR}:channel_layouts=stereo"
    labels = "[b]"
    chain_bg = f"[0:a]{fmt}"
    if bg_level:
        mean = measure_mean_db(background)
        if mean is not None:
            gain_db = max(0.0, min(bg_target_db - mean, 14.0))
            chain_bg += f",volume={gain_db:.1f}dB"
    else:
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

    cmd += ["-filter_complex", ";".join(graph), "-map", "[out]",
            "-ar", "48000", "-c:a", "aac", "-b:a", "192k",
            "-t", f"{total:.3f}", out]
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
                  mode: str = "demucs") -> str:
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
    build_mix(bg, rel, min(total, probe_duration(bg) or total), out,
              bg_level=(used == "demucs"))
    return out


# ---------------------------------------------------------------------------
# final render
# ---------------------------------------------------------------------------
QUALITY_HEIGHTS = {"source": None, "2160p": 2160, "1440p": 1440,
                   "1080p": 1080, "720p": 720, "480p": 480, "360p": 360}


def render_final(work: str, state: dict, quality: str, out: str,
                 mode: str = "demucs",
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
    bg, used = background_bed(work, source, 0.0, total, "full", mode)
    if used == "source":
        say("⚠️ Demucs نصب نیست؛ از صدای اصلی با ولوم کم به‌عنوان بستر استفاده می‌شود.")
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
    else:
        bg_gain = 0.95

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
    audio = os.path.join(work, "review", "final.m4a")
    tmp_audio = audio[:-4] + ".part.m4a"
    build_mix(bg, segs, total, tmp_audio, bg_gain=bg_gain,
              bg_level=(used == "demucs"))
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
