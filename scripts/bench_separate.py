#!/usr/bin/env python3
"""
Measure the separation engine on the machine we actually run it on.

A GitHub runner has 4 vCPUs and no GPU, so the only honest number is the one
measured there. Prints seconds of work per second of audio (higher is better).

    python scripts/bench_separate.py --input clip.wav [--engine dbs]
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))


def cpus() -> str:
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "unknown"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--engine", default="dbs")
    a = ap.parse_args()

    print(f"cpu: {cpus()}", flush=True)
    print(f"cores: {os.cpu_count()}", flush=True)
    dur = float(subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", a.input], capture_output=True, text=True).stdout.strip())

    print(f"clip: {a.input} ({dur:.1f}s)", flush=True)
    t0 = time.time()
    helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bg_separate.py")
    rc = subprocess.run([sys.executable, helper, "--engine", a.engine,
                         "--input", a.input, "--output", "/tmp/bench_bed.wav"]).returncode
    dt = time.time() - t0
    if rc != 0:
        print(f"FAILED (exit {rc})")
        return rc
    print(f"RESULT: {dur:.1f}s of stereo audio in {dt:.1f}s "
          f"-> {dur / dt:.2f}x realtime "
          f"({dt / dur * 60:.1f} min of CPU per 1 min of audio)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
