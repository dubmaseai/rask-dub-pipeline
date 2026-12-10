#!/usr/bin/env python3
"""
Offline self-test: runs the whole pipeline on the bundled 75 s speech clip.

It exercises download/copy, silence detection, chunking, bin-packing, the
merge step and the invariants we care about (every chunk < 58 s, chunk count
matches the groups, final duration matches the source). It does not touch Rask,
so it is safe to run in CI on every push.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

CLIP = os.path.join(ROOT, "testdata", "test_speech_75s.mp4")


def sh(cmd):
    print("+", " ".join(cmd), flush=True)
    r = subprocess.run(cmd, cwd=ROOT)
    if r.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(cmd)}")


def main():
    if not os.path.exists(CLIP):
        raise SystemExit(f"missing test clip: {CLIP}")
    work = tempfile.mkdtemp(prefix="rask-selftest-")
    try:
        sh([sys.executable, "scripts/prepare.py", "--url", CLIP,
            "--workdir", work, "--quality", "720p",
            "--src-lang", "en", "--dst-lang", "fa-ir"])

        manifest = json.load(open(os.path.join(work, "manifest.json")))
        groups = json.load(open(os.path.join(work, "groups.json")))
        meta = json.load(open(os.path.join(work, "meta.json")))

        # the built-in Persian prompt is used when the input is empty
        from prompts import DEFAULT_PROMPT, resolve_prompt
        assert meta.get("prompt") == DEFAULT_PROMPT, "default prompt was not forwarded"
        assert resolve_prompt("") == DEFAULT_PROMPT
        assert resolve_prompt("  ", no_prompt=True) is None
        assert resolve_prompt(" informal tone ") == "informal tone"

        chunks = manifest["chunks"]
        assert chunks, "no chunks produced"
        for c in chunks:
            assert 0 < c["duration"] < 58.0, f"chunk {c['index']} is {c['duration']}s (must be < 58)"
        covered = sorted(i for g in groups for i in g["chunks"])
        assert covered == list(range(len(chunks))), f"groups do not cover every chunk: {covered}"
        for g in groups:
            assert g["total_seconds"] <= 165.5, f"group {g['index']} over budget: {g['total_seconds']}s"
            assert len(g["chunks"]) <= 3, f"group {g['index']} has too many chunks"
        assert sum(1 for _ in chunks) == meta["chunk_count"]

        # stand-in "dubbed" files: the source chunks themselves
        dubbed = os.path.join(work, "dubbed")
        os.makedirs(dubbed, exist_ok=True)
        for c in chunks:
            shutil.copy(c["file"], os.path.join(dubbed, f"part_{c['index']:03d}.mp4"))

        out = os.path.join(work, "final.mp4")
        sh([sys.executable, "scripts/merge.py", "--workdir", work,
            "--quality", "720p", "--out", out])

        dur = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", out],
            capture_output=True, text=True, check=True).stdout.strip())
        delta = abs(dur - meta["source_duration"])
        assert delta < 1.0, f"merged duration {dur:.2f}s vs source {meta['source_duration']:.2f}s"

        print("\nselftest OK")
        print(f"  source    : {meta['source_duration']:.2f}s")
        print(f"  chunks    : {len(chunks)} -> {[round(c['duration'], 2) for c in chunks]}")
        print(f"  groups    : {[(g['index'], g['chunks'], g['total_seconds']) for g in groups]}")
        print(f"  merged    : {dur:.2f}s")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
