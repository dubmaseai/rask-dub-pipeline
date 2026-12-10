#!/usr/bin/env python3
"""
Stage 3 (main runner): merge the dubbed chunks in order, apply the requested
output quality and normalise the audio.

The chunks were cut at silences, so a plain concat does not clip words. A final
loudness normalisation hides small level differences between accounts.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess

QUALITY_HEIGHTS = {
    "source": None, "2160p": 2160, "1440p": 1440,
    "1080p": 1080, "720p": 720, "480p": 480, "360p": 360,
}


def run(cmd):
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="work")
    ap.add_argument("--quality", default="1080p")
    ap.add_argument("--out", default="final.mp4")
    ap.add_argument("--copy", action="store_true",
                    help="try stream-copy (only when no scaling/normalisation is needed)")
    args = ap.parse_args()

    with open(os.path.join(args.workdir, "manifest.json")) as f:
        manifest = json.load(f)
    with open(os.path.join(args.workdir, "meta.json")) as f:
        meta = json.load(f)

    parts = sorted(manifest["chunks"], key=lambda c: c["index"])
    files = []
    list_path = os.path.join(args.workdir, "concat.txt")
    with open(list_path, "w") as f:
        for p in parts:
            fn = os.path.join(args.workdir, "dubbed", f"part_{p['index']:03d}.mp4")
            if not os.path.exists(fn) or os.path.getsize(fn) < 1000:
                raise SystemExit(f"missing dubbed chunk: {fn}")
            files.append(fn)
            f.write(f"file '{os.path.abspath(fn)}'\n")

    src_h = int(meta.get("source_height") or 0)
    target_h = QUALITY_HEIGHTS.get(args.quality)
    scale = bool(target_h and (src_h == 0 or target_h < src_h))

    base = ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", list_path]

    if args.copy and not scale:
        r = run(base + ["-c", "copy", "-movflags", "+faststart", args.out])
        if r.returncode == 0:
            print(f"[merge] stream-copy done -> {args.out}", flush=True)
            return
        print("[merge] stream-copy failed, re-encoding ...", flush=True)

    cmd = base + [
        "-c:v", "libx264", "-crf", "20", "-preset", "veryfast",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-movflags", "+faststart",
    ]
    if scale:
        cmd += ["-vf", f"scale=-2:{target_h}"]
    cmd.append(args.out)
    r = run(cmd)
    if r.returncode != 0:
        raise SystemExit("merge failed")
    size = os.path.getsize(args.out)
    print(f"[merge] done -> {args.out} ({size/1e6:.1f} MB)", flush=True)


if __name__ == "__main__":
    main()
