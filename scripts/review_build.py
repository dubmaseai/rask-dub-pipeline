#!/usr/bin/env python3
"""
Build the review dataset right after the dub stage.

For every dubbed chunk:
  * read the chunk's project transcript (src text, translated text, per-segment audio)
  * download every segment audio file locally (the presigned links live ~1h)
  * record absolute chunk offsets so the renderer never depends on chunk order

Outputs:
  work/review/state.json     what the web UI reads and edits
  work/review/accounts.json  tokens per account (server side only, never sent to the browser)
  work/review/audio/*        segment audio
  work/review/chunks.json    the plan that was used (debug / re-runs)
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(__file__))
import common          # noqa: E402
import rask_voice      # noqa: E402


def load(path, default=None):
    if not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def dump(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def collect_plan(work: str) -> list[dict]:
    """Merge groups.json + dubbed/group_*.json into a flat chunk plan."""
    groups = load(os.path.join(work, "groups.json"), []) or []
    manifest = load(os.path.join(work, "manifest.json"), {}) or {}
    chunks = {int(c["index"]): c for c in manifest.get("chunks", [])}

    plan: list[dict] = []
    for path in sorted(glob.glob(os.path.join(work, "dubbed", "group_*.json"))):
        g = load(path, {}) or {}
        acc = g.get("account") or {}
        for res in g.get("results", []):
            idx = int(res.get("index", -1))
            if idx < 0:
                continue
            c = chunks.get(idx, {})
            video = res.get("video") or ""
            if video:
                # the dub runner wrote an absolute path on its own machine
                video = os.path.join(work, "dubbed", os.path.basename(video))
            plan.append({
                "index": idx,
                "start": float(c.get("start", 0.0)),
                "end": float(c.get("end", 0.0)),
                "duration": float(c.get("duration", 0.0)),
                "project_id": res.get("project_id"),
                "media_id": res.get("media_id"),
                "account": acc.get("email") or g.get("account"),
                "space_id": acc.get("space_id"),
                "refresh_token": acc.get("refresh_token"),
                "id_token": acc.get("id_token"),
                "video": video or None,
            })
    plan.sort(key=lambda x: x["index"])

    if not plan and groups:
        raise SystemExit("no group_*.json found: run the dub stage first")
    return plan


def account_pool(work: str, plan: list[dict]) -> dict:
    """email -> account dict, using group artifacts + optional RASK_ACCOUNTS secret."""
    pool: dict[str, dict] = {}
    for p in plan:
        email = p.get("account")
        if not email:
            continue
        pool.setdefault(email, {
            "email": email,
            "space_id": p.get("space_id"),
            "refresh_token": p.get("refresh_token"),
            "id_token": p.get("id_token"),
        })
    for acc in common.accounts_from_env():
        email = acc.get("email")
        if not email:
            continue
        base = pool.get(email, {"email": email})
        for k in ("password", "refresh_token", "id_token", "space_id"):
            if acc.get(k):
                base[k] = acc[k]
        pool[email] = base
    return pool


def build(work: str, bg_mode: str = "auto", log_fn=print) -> dict:
    plan = collect_plan(work)
    meta = load(os.path.join(work, "meta.json"), {}) or {}
    pool = account_pool(work, plan)

    rev = os.path.join(work, "review")
    audio_dir = os.path.join(rev, "audio")
    os.makedirs(audio_dir, exist_ok=True)

    state = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "src_lang": meta.get("src_lang"),
        "dst_lang": meta.get("dst_lang"),
        "quality": meta.get("quality", "1080p"),
        "source": {
            "path": os.path.join(work, "source.mp4"),
            "duration": float(meta.get("source_duration") or 0.0),
            "height": int(meta.get("source_height") or 0),
        },
        "background_mode": bg_mode,
        "chunks": [],
        "merge": {"status": "idle"},
    }

    for p in plan:
        email = p.get("account")
        acc = pool.get(email)
        if not acc:
            raise SystemExit(f"no credentials for account {email!r} (add it to RASK_ACCOUNTS)")
        log_fn(f"[review] chunk {p['index']}: project {p['project_id']} ({email})")
        # The account runner saved the transcript + segment audio inside the
        # artifact, so the usual path is fully local (no API, no expiring URLs).
        segs = None
        saved = os.path.join(work, "dubbed", f"segments_{int(p['index']):03d}.json")
        if os.path.exists(saved):
            try:
                data = load(saved, {}) or {}
                segs = data.get("segments") or []
                if segs:
                    log_fn(f"  transcript from artifact ({len(segs)} segments)")
                else:
                    segs = None
            except Exception as e:
                log_fn(f"  [warn] saved transcript unreadable: {e}")
                segs = None
        if segs is None:
            log_fn("  fetching transcript from Rask ...")
            segs = rask_voice.shaped_segments(acc, p["project_id"])

        out_segs = []
        for i, s in enumerate(segs):
            url = s.get("audio_url") or s.get("remote_audio") or ""
            local = ""
            if s.get("audio"):
                cand = os.path.join(work, "dubbed", "seg_audio", s["audio"])
                if os.path.exists(cand) and os.path.getsize(cand) > 500:
                    local = cand
            ext = ".mp3"
            if (url.split("?")[0].lower().endswith(".wav")
                    or local.lower().endswith(".wav")):
                ext = ".wav"
            fn = os.path.join(audio_dir, f"{s['id']}{ext}")
            # A previous run (or a local review) may already hold a newer take.
            older = sorted(glob.glob(os.path.join(audio_dir, f"{s['id']}*")),
                           key=lambda p: os.path.getmtime(p))
            if older and os.path.getsize(older[-1]) >= 500:
                fn = older[-1]
            elif local:
                if not os.path.exists(fn) or os.path.getsize(fn) < 500:
                    shutil.copy2(local, fn)
            elif not os.path.exists(fn) or os.path.getsize(fn) < 500:
                if not url:
                    log_fn(f"  [warn] segment {i} has no audio")
                    continue
                try:
                    rask_voice.download(url, fn)
                except Exception as e:
                    log_fn(f"  [warn] segment {i} audio failed: {e}")
                    continue
            version = 1
            m = re.search(r"_v(\d+)\.[a-z0-9]+$", fn)
            if m:
                version = int(m.group(1))
            out_segs.append({
                "id": s["id"],
                "start": round(s["start"], 3),
                "end": round(s["end"], 3),
                "src_text": s["src_text"],
                "dst_text": s["dst_text"],
                "dst_lang": s["dst_lang"],
                "audio": fn,
                "remote_audio": url,
                "version": version,
                "regen": max(0, version - 1),
                "approved": False,
                "dirty": False,
                "text_at_audio": s["dst_text"],
            })
        log_fn(f"  {len(out_segs)} segments")

        state["chunks"].append({
            "index": p["index"],
            "start": p["start"],
            "end": p["end"],
            "duration": p["duration"],
            "account": email,
            "project_id": p["project_id"],
            "media_id": p["media_id"],
            "video": p.get("video"),
            "segments": out_segs,
        })

    dump(os.path.join(rev, "chunks.json"), plan)
    dump(os.path.join(rev, "accounts.json"), pool)
    dump(os.path.join(rev, "state.json"), state)
    total = sum(len(c["segments"]) for c in state["chunks"])
    log_fn(f"[review] ready: {len(state['chunks'])} chunks, {total} segments -> {rev}/state.json")
    return state


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="work")
    ap.add_argument("--background", default="auto",
                    choices=["auto", "dbs", "roformer", "mdx", "demucs", "source", "none"])
    a = ap.parse_args()
    build(a.workdir, a.background)


if __name__ == "__main__":
    main()
