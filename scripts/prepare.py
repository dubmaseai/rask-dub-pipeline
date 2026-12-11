#!/usr/bin/env python3
"""
Stage 1 (main runner): download the source video, cut it at silences and
bin-pack the chunks into account groups.

Outputs in --workdir:
  source.mp4
  chunks/part_000.mp4 ...
  manifest.json      (chunk times + manifest)
  groups.json        (which chunks each account/dub job handles)
  meta.json          (source metadata, languages, quality)
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(__file__))
import chunk_video  # noqa: E402
import vpn_tunnel  # noqa: E402
from prompts import resolve_prompt  # noqa: E402

QUALITY_HEIGHTS = {
    "source": None,
    "2160p": 2160,
    "1440p": 1440,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
    "360p": 360,
}


def run(cmd, check=True):
    print("+", " ".join(cmd), flush=True)
    r = subprocess.run(cmd)
    if check and r.returncode != 0:
        raise SystemExit(f"command failed: {cmd[0]}")
    return r.returncode


def download(url: str, dest: str, quality: str, proxy: str | None = None) -> None:
    height = QUALITY_HEIGHTS.get(quality)
    if os.path.exists(url):
        shutil.copy(url, dest)
        return

    direct = url.lower().split("?")[0].endswith((".mp4", ".mov", ".mkv", ".webm", ".m4v"))

    # yt-dlp handles YouTube/Vimeo, HLS and plain media links (it sends sane
    # headers, so hosts that reject bare requests work too).
    if shutil.which("yt-dlp") is not None:
        fmt = "bv*+ba/b"
        if height:
            fmt = f"bv*[height<={height}]+ba/b[height<={height}]/b"
        extra = []
        if proxy:
            # The tunnel comes from a different network; the stored cookies
            # belong to the old one and only add noise.
            extra += ["--proxy", proxy]
            print(f"[prepare] downloading through the VPN ({proxy})", flush=True)
        cookies = None if proxy else os.environ.get("YT_COOKIES_FILE")
        if cookies and os.path.exists(cookies):
            extra += ["--cookies", cookies]
            try:
                with open(cookies, encoding="utf-8", errors="ignore") as fh:
                    n = sum(1 for line in fh if "youtube.com" in line)
            except OSError:
                n = -1
            print(f"[prepare] using YT_COOKIES_FILE ({n} youtube cookies)", flush=True)
        # YouTube now requires solving a JS challenge; without a runtime the
        # download dies with "The page needs to be reloaded".
        if shutil.which("node"):
            extra += ["--js-runtimes", "node"]
        rc = run(["yt-dlp", "-f", fmt, "--merge-output-format", "mp4",
                  "--no-playlist", "--no-progress", "-o", dest] + extra + [url],
                 check=False)
        if rc == 0 and os.path.exists(dest) and os.path.getsize(dest) > 0:
            return
        print("[prepare] yt-dlp failed, falling back to a direct request", flush=True)

    if not direct:
        raise SystemExit(
            "could not download this link. YouTube blocks datacenter IPs with "
            "'Sign in to confirm you\'re not a bot'. The awmvpn tunnel (if "
            "configured) avoids that; otherwise export a fresh cookies.txt and "
            "send it to the bot, or pass a direct .mp4 URL."
        )

    import requests
    proxies = {"http": proxy, "https": proxy} if proxy else None
    headers = {
        "user-agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/124.0 Safari/537.36"),
        "referer": url,
    }
    with requests.get(url, stream=True, timeout=600, headers=headers, proxies=proxies) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for c in r.iter_content(1 << 20):
                f.write(c)


def group_chunks(chunks, budget=120.0, max_chunks=3):
    groups = []
    cur = {"index": 0, "chunks": [], "total_seconds": 0.0}
    for c in chunks:
        d = float(c["duration"])
        if cur["chunks"] and (cur["total_seconds"] + d > budget or len(cur["chunks"]) >= max_chunks):
            groups.append(cur)
            cur = {"index": len(groups), "chunks": [], "total_seconds": 0.0}
        cur["chunks"].append(int(c["index"]))
        cur["total_seconds"] = round(cur["total_seconds"] + d, 2)
    if cur["chunks"]:
        groups.append(cur)
    for i, g in enumerate(groups):
        g["index"] = i
    return groups


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--workdir", default="work")
    ap.add_argument("--quality", default="1080p")
    ap.add_argument("--src-lang", default="en")
    ap.add_argument("--dst-lang", default="fa-ir")
    ap.add_argument("--max-len", type=float, default=57.5)
    ap.add_argument("--min-len", type=float, default=12.0)
    ap.add_argument("--budget", type=float, default=120.0,
                    help="seconds of dubbing per account (free tier is 180s)")
    ap.add_argument("--max-chunks-per-account", type=int, default=3)
    ap.add_argument("--prompt", default="",
                    help="instruction sent to Rask with every project "
                         "(empty = the built-in default from prompts.py)")
    ap.add_argument("--no-prompt", action="store_true",
                    help="send no instruction at all (Rask default behaviour)")
    args = ap.parse_args()

    prompt = resolve_prompt(args.prompt, no_prompt=args.no_prompt)
    if prompt and not (args.prompt or "").strip():
        print("[prepare] using the built-in dubbing prompt", flush=True)

    os.makedirs(args.workdir, exist_ok=True)
    source = os.path.join(args.workdir, "source.mp4")
    print(f"[prepare] downloading {args.url} ({args.quality})", flush=True)
    # The VPN is only up while the file is being fetched (YouTube blocks the
    # runner's own IP); the tunnel is torn down before any chunking starts.
    tunnel = vpn_tunnel.maybe_start(args.workdir)
    try:
        download(args.url, source, args.quality, proxy=tunnel.proxy if tunnel else None)
    finally:
        if tunnel:
            tunnel.stop()
    duration = chunk_video.probe_duration(source)
    height = chunk_video.probe_height(source)
    print(f"[prepare] source: {duration:.1f}s {height}p", flush=True)

    chunks_dir = os.path.join(args.workdir, "chunks")
    print("[prepare] detecting silences and cutting ...", flush=True)
    info = chunk_video.chunk(source, chunks_dir, args.max_len, args.min_len)
    chunks = info["chunks"]
    print(f"[prepare] {len(chunks)} chunks: " +
          ", ".join(f"{c['duration']:.1f}s" for c in chunks), flush=True)

    groups = group_chunks(chunks, args.budget, args.max_chunks_per_account)
    print(f"[prepare] {len(groups)} account groups", flush=True)

    with open(os.path.join(args.workdir, "manifest.json"), "w") as f:
        json.dump({**info, "chunk_count": len(chunks)}, f, indent=2, ensure_ascii=False)
    with open(os.path.join(args.workdir, "groups.json"), "w") as f:
        json.dump(groups, f, indent=2)
    meta = {
        "source": args.url,
        "src_lang": args.src_lang,
        "dst_lang": args.dst_lang,
        "quality": args.quality,
        "source_duration": round(duration, 3),
        "source_height": height,
        "chunk_count": len(chunks),
        "group_count": len(groups),
        "prompt": prompt,
    }
    with open(os.path.join(args.workdir, "meta.json"), "w") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)

    matrix = [{"index": g["index"]} for g in groups]
    matrix_json = json.dumps(matrix, separators=(",", ":"))
    print(f"[prepare] matrix={matrix_json}", flush=True)
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as f:
            f.write(f"groups={matrix_json}\n")
            f.write(f"chunk_count={len(chunks)}\n")
            f.write(f"group_count={len(groups)}\n")
            f.write(f"duration={duration:.3f}\n")


if __name__ == "__main__":
    main()
