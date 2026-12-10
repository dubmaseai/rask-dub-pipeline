#!/usr/bin/env python3
"""
Silence-aware chunking.

Each cut is placed at the centre of a real pause, every chunk is shorter than
`max_len` (default 57.5s, a safety margin under the 60s free-tier cap), and
chunks are as long as possible. If the last chunk would be shorter than
`min_len`, the last two chunks are rebalanced.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import wave

import numpy as np


def run(cmd):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def probe_duration(path: str) -> float:
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path])
    return float(r.stdout.strip())


def probe_height(path: str) -> int:
    r = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=height", "-of", "default=nw=1:nk=1", path])
    try:
        return int(r.stdout.strip())
    except Exception:
        return 0


def extract_wav(path: str, wav_path: str, sr: int = 16000) -> str:
    run(["ffmpeg", "-y", "-v", "error", "-i", path, "-vn", "-ac", "1",
         "-ar", str(sr), wav_path])
    return wav_path


def read_wav(path: str):
    w = wave.open(path)
    sr = w.getframerate()
    x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    return x, sr


def detect_silences(wav_path: str, noise_db: float = -30, min_sil: float = 0.25):
    r = run(["ffmpeg", "-hide_banner", "-i", wav_path, "-af",
             f"silencedetect=noise={noise_db}dB:d={min_sil}", "-f", "null", "-"])
    log = r.stderr
    starts = [float(m) for m in re.findall(r"silence_start:\s*([0-9.]+)", log)]
    ends = [float(m) for m in re.findall(r"silence_end:\s*([0-9.]+)", log)]
    out = []
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else None
        if e is not None and e > s:
            out.append((s, e))
    return out


def rms_curve(x, sr, hop=0.02):
    n = int(hop * sr)
    m = len(x) // n
    e = np.sqrt(np.mean(x[:m * n].reshape(m, n) ** 2, axis=1))
    return e, hop


def lowest_energy_point(x, sr, a, b):
    e, hop = rms_curve(x, sr, 0.02)
    i0, i1 = int(a / hop), int(b / hop)
    i0 = max(0, min(i0, len(e) - 1))
    i1 = max(i0 + 1, min(i1, len(e)))
    k = int(np.argmin(e[i0:i1])) + i0
    return k * hop


def choose_cuts(duration, silences, x, sr, max_len=57.5, min_len=12.0):
    """
    Cut as late as possible while staying under `max_len`, but prefer a *long*
    pause (a real sentence boundary) over a short breath mid-sentence.
    """
    cuts = []
    cursor = 0.0
    # (centre, length) of every detected pause
    pauses = [((s + e) / 2.0, e - s) for s, e in silences]
    while duration - cursor > max_len:
        limit = cursor + max_len
        cand = [(c, d) for c, d in pauses if cursor + min_len < c <= limit]
        if cand:
            near_end = [(c, d) for c, d in cand if c >= limit - 6.0]
            if near_end:
                # longest pause in the last few seconds = sentence boundary
                cut = max(near_end, key=lambda p: (p[1], p[0]))[0]
            else:
                cut = max(cand, key=lambda p: p[0])[0]
        else:
            a = max(cursor + min_len, limit - 4.0)
            cut = lowest_energy_point(x, sr, a, limit)
            if cut <= cursor + 0.5:
                cut = limit
        cuts.append(round(cut, 3))
        cursor = cut
    cuts.append(round(duration, 3))

    if len(cuts) >= 2 and (cuts[-1] - cuts[-2]) < min_len:
        prev = cuts[-3] if len(cuts) >= 3 else 0.0
        target = (prev + duration) / 2.0
        lo = max(prev + min_len, duration - max_len)
        hi = min(prev + max_len, duration - min_len)
        cand = [c for c, d in pauses if lo <= c <= hi]
        if cand:
            cuts[-2] = round(min(cand, key=lambda c: abs(c - target)), 3)
    return cuts


def split_video(path, cuts, outdir):
    os.makedirs(outdir, exist_ok=True)
    parts = []
    start = 0.0
    for i, end in enumerate(cuts):
        out = os.path.join(outdir, f"part_{i:03d}.mp4")
        dur = end - start
        r = run(["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}",
                 "-i", path, "-t", f"{dur:.3f}",
                 "-c:v", "libx264", "-crf", "18", "-preset", "veryfast",
                 "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                 "-movflags", "+faststart", out])
        if r.returncode != 0:
            raise RuntimeError(r.stderr[-800:])
        parts.append({"index": i, "start": round(start, 3), "end": round(end, 3),
                      "duration": round(probe_duration(out), 3), "file": out})
        start = end
    return parts


def chunk(path, outdir, max_len=57.5, min_len=12.0, noise_db=-30.0, min_sil=0.25):
    dur = probe_duration(path)
    wav = os.path.join(outdir, "_source.wav")
    os.makedirs(outdir, exist_ok=True)
    extract_wav(path, wav)
    x, sr = read_wav(wav)
    sil = detect_silences(wav, noise_db, min_sil)
    try:
        os.remove(wav)
    except OSError:
        pass
    cuts = choose_cuts(dur, sil, x, sr, max_len, min_len)
    parts = split_video(path, cuts, outdir)
    return {"duration": round(dur, 3), "silences": sil, "cuts": cuts, "chunks": parts}


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--outdir", default="chunks")
    ap.add_argument("--max-len", type=float, default=57.5)
    ap.add_argument("--min-len", type=float, default=12.0)
    ap.add_argument("--noise-db", type=float, default=-30.0)
    ap.add_argument("--min-sil", type=float, default=0.25)
    a = ap.parse_args()
    info = chunk(a.input, a.outdir, a.max_len, a.min_len, a.noise_db, a.min_sil)
    n = len(info["chunks"])
    print(f"duration={info['duration']:.2f}s chunks={n}")
    for p in info["chunks"]:
        print(f"  {p['index']}: {p['start']:.2f} -> {p['end']:.2f} ({p['duration']:.2f}s)")
    with open(os.path.join(a.outdir, "manifest.json"), "w") as f:
        json.dump({**info, "chunk_count": n,
                   "accounts_at_2": math.ceil(n / 2),
                   "accounts_at_3": math.ceil(n / 3)}, f, indent=2)


if __name__ == "__main__":
    main()
