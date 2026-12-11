#!/usr/bin/env python3
"""
Separate the speaker out of one group's chunks, on the runner that dubbed them.

Why per chunk (and not once for the whole film): the model is CPU-bound
(~5 min of work per minute of stereo audio on a 4-vCPU runner), so a 46-minute
film is 4 hours in one job but ~15 minutes when the chunks are spread over the
parallel account runners. Chunks are cut at silences, so the pieces join
without audible seams.

    <outdir>/bed_<index>.wav   background of that chunk, speaker removed
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
import render  # noqa: E402

def load(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)

def group_chunks(work: str, index: int) -> list[int]:
    groups = load(os.path.join(work, "groups.json"), []) or []
    for g in groups:
        if int(g.get("index", -1)) == index:
            return [int(c) for c in (g.get("chunks") or [])]
    return []

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="work")
    ap.add_argument("--group", type=int, required=True)
    ap.add_argument("--engine", default=os.environ.get("BG_ENGINE", "auto"))
    ap.add_argument("--outdir", default="")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()

    work = a.workdir
    manifest = load(os.path.join(work, "manifest.json"), {}) or {}
    chunks = {int(c["index"]): c for c in manifest.get("chunks", [])}
    source = os.path.join(work, "source.mp4")
    if not os.path.exists(source):
        raise SystemExit(f"missing {source}")

    indices = group_chunks(work, a.group)
    if not indices:
        print(f"[bg] group {a.group}: no chunks", flush=True)
        return 0

    outdir = a.outdir or os.path.join(work, "dubbed")
    os.makedirs(outdir, exist_ok=True)
    engine = render.pick_engine("" if a.engine in ("", "auto", "demucs") else a.engine)
    print(f"[bg] group {a.group}: {len(indices)} chunks with {engine}", flush=True)

    tmpdir = os.path.join(work, "bg_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    for idx in indices:
        c = chunks.get(idx)
        if not c:
            print(f"[bg] chunk {idx}: not in manifest, skipped", flush=True)
            continue
        out = os.path.join(outdir, f"bed_{idx:03d}.wav")
        if os.path.exists(out) and os.path.getsize(out) > 20000 and not a.force:
            print(f"[bg] chunk {idx}: bed cached", flush=True)
            continue
        wav = os.path.join(tmpdir, f"chunk_{idx:03d}.wav")
        try:
            render.extract_audio(source, wav, float(c["start"]),
                                 float(c["end"]) - float(c["start"]))
            helper = os.path.join(os.path.dirname(__file__), "bg_separate.py")
            render.run([sys.executable, helper, "--engine", engine,
                        "--input", wav, "--output", out])
            print(f"[bg] chunk {idx}: {os.path.getsize(out) / 1e6:.1f} MB", flush=True)
        except Exception as e:      # keep the other chunks; review can retry
            print(f"[bg] chunk {idx}: failed ({e})", flush=True)
        finally:
            if os.path.exists(wav):
                os.unlink(wav)

    return 0

if __name__ == "__main__":
    sys.exit(main())
