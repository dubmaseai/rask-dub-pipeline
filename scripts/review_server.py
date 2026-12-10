#!/usr/bin/env python3
"""
Review studio: a small web app to listen to every dubbed segment, fix the text,
re-generate it with Rask's own TTS and approve it — then merge.

Run it on the same machine/workdir where the pipeline downloaded the chunks:

    python scripts/review_server.py --workdir work --quality 1080p
    python scripts/review_server.py --workdir work --tunnel      # public cloudflared link

Endpoints (all JSON unless stated):
    GET  /api/state
    GET  /api/audio/{segment_id}
    GET  /api/preview/{chunk_index}      chunk mix (background + segments)
    GET  /api/video/{chunk_index}        the dubbed chunk as produced by Rask
    POST /api/segment/{id}/text          {"text": "..."}
    POST /api/segment/{id}/regen         {"text": "..."}  save + re-voice
    POST /api/segment/{id}/approve       {"approved": true}
    POST /api/approve-all                {"approved": true, "chunk": 0?}
    POST /api/merge                      {"quality": "1080p"}
    GET  /api/merge
    GET  /api/final
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(__file__))

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import common          # noqa: E402
import render          # noqa: E402
import rask_voice      # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
UI = os.path.join(os.path.dirname(HERE), "ui")

STATE_LOCK = threading.RLock()
SEG_LOCKS: dict[str, threading.Lock] = {}

app = FastAPI(title="Rask Review Studio")

WORK = "work"
KEY = ""  # optional access key


# ---------------------------------------------------------------------------
# state helpers
# ---------------------------------------------------------------------------
def state_path() -> str:
    return os.path.join(WORK, "review", "state.json")


def marker_path() -> str:
    """Written only after the merge (and the release upload) really finished."""
    return os.path.join(WORK, "review", "merge.json")


def write_marker(payload: dict) -> None:
    path = marker_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def load_state() -> dict:
    with STATE_LOCK:
        with open(state_path()) as f:
            return json.load(f)


def save_state(state: dict) -> None:
    with STATE_LOCK:
        path = state_path()
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
        os.replace(tmp, path)


def load_accounts() -> dict:
    with open(os.path.join(WORK, "review", "accounts.json")) as f:
        return json.load(f)


def save_accounts(data: dict) -> None:
    path = os.path.join(WORK, "review", "accounts.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def find_segment(state: dict, seg_id: str):
    for chunk in state["chunks"]:
        for seg in chunk["segments"]:
            if seg["id"] == seg_id:
                return chunk, seg
    raise HTTPException(404, "segment not found")


def seg_lock(seg_id: str) -> threading.Lock:
    return SEG_LOCKS.setdefault(seg_id, threading.Lock())


def account_for(chunk: dict) -> dict:
    accounts = load_accounts()
    acc = accounts.get(chunk.get("account") or "")
    if not acc:
        raise HTTPException(500, f"no credentials stored for {chunk.get('account')}")
    return acc


# ---------------------------------------------------------------------------
# public state
# ---------------------------------------------------------------------------
def public_state() -> dict:
    state = load_state()
    total = 0
    approved = 0
    for chunk in state["chunks"]:
        for seg in chunk["segments"]:
            total += 1
            approved += 1 if seg.get("approved") else 0
        chunk["segments"] = [{
            "id": s["id"],
            "start": s["start"],
            "end": s["end"],
            "src_text": s["src_text"],
            "dst_text": s["dst_text"],
            "version": s.get("version", 1),
            "regen": s.get("regen", 0),
            "approved": bool(s.get("approved")),
            "dirty": bool(s.get("dirty")),
            "audio_url": f"/api/audio/{s['id']}?v={s.get('version', 1)}",
        } for s in chunk["segments"] if os.path.exists(s["audio"])]
    state["stats"] = {"total": total, "approved": approved}
    state.pop("created_at", None)
    return state


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.get("/")
def index(request: Request):
    if KEY:
        if request.query_params.get("k") == KEY:
            resp = RedirectResponse("/")
            resp.set_cookie("review_key", KEY, httponly=True, samesite="lax")
            return resp
        if request.cookies.get("review_key") != KEY:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return FileResponse(os.path.join(UI, "index.html"))


@app.get("/api/state")
def api_state():
    return public_state()


@app.get("/api/audio/{seg_id}")
def api_audio(seg_id: str):
    state = load_state()
    _, seg = find_segment(state, seg_id)
    if not os.path.exists(seg["audio"]):
        raise HTTPException(404, "audio missing")
    return FileResponse(seg["audio"], media_type="audio/mpeg")


@app.get("/api/video/{index}")
def api_video(index: int):
    state = load_state()
    chunk = next((c for c in state["chunks"] if int(c["index"]) == index), None)
    if not chunk or not chunk.get("video") or not os.path.exists(chunk["video"]):
        raise HTTPException(404, "video missing")
    return FileResponse(chunk["video"], media_type="video/mp4")


@app.get("/api/preview/{index}")
def api_preview(index: int):
    state = load_state()
    chunk = next((c for c in state["chunks"] if int(c["index"]) == index), None)
    if not chunk:
        raise HTTPException(404, "chunk not found")
    try:
        path = render.chunk_preview(WORK, chunk, chunk["segments"],
                                    state.get("background_mode", "demucs"))
    except Exception as e:
        raise HTTPException(500, f"preview failed: {e}")
    return FileResponse(path, media_type="audio/mp4")


class TextBody(BaseModel):
    text: str


class ApproveBody(BaseModel):
    approved: bool = True


class MergeBody(BaseModel):
    quality: str = ""


@app.post("/api/segment/{seg_id}/text")
def api_text(seg_id: str, body: TextBody):
    chunk, seg = find_segment(load_state(), seg_id)
    acc = account_for(chunk)
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "empty text")
    rask_voice.set_segment_text(acc, chunk["project_id"], seg_id, text, seg.get("dst_lang"))
    state = load_state()
    _, seg = find_segment(state, seg_id)
    seg["dst_text"] = text
    seg["dirty"] = seg.get("text_at_audio") != text
    save_state(state)
    return {"ok": True, "dirty": seg["dirty"]}


@app.post("/api/segment/{seg_id}/regen")
def api_regen(seg_id: str, body: TextBody | None = None):
    lock = seg_lock(seg_id)
    if not lock.acquire(timeout=5):
        raise HTTPException(429, "another regeneration is running for this segment")
    try:
        chunk, seg = find_segment(load_state(), seg_id)
        acc = account_for(chunk)
        text = (body.text.strip() if body and body.text.strip() else seg["dst_text"])

        if text != seg["dst_text"]:
            rask_voice.set_segment_text(acc, chunk["project_id"], seg_id, text, seg.get("dst_lang"))
            state = load_state()
            _, seg = find_segment(state, seg_id)
            seg["dst_text"] = text
            save_state(state)

        old_url = seg.get("remote_audio") or ""
        new_url = rask_voice.regenerate_segment(acc, chunk["project_id"], seg_id, old_url,
                                               local_path=seg.get("audio"))

        ext = ".wav" if ".wav" in new_url.split("?")[0].lower() else ".mp3"
        version = int(seg.get("version", 1)) + 1
        dest = os.path.join(WORK, "review", "audio", f"{seg_id}_v{version}{ext}")
        rask_voice.download(new_url, dest)

        state = load_state()
        _, seg = find_segment(state, seg_id)
        seg["audio"] = dest
        seg["version"] = version
        seg["regen"] = int(seg.get("regen", 0)) + 1
        seg["remote_audio"] = new_url
        seg["approved"] = False
        seg["dirty"] = False
        seg["text_at_audio"] = seg["dst_text"]
        save_state(state)

        # keep credentials fresh (refresh tokens rotate)
        accounts = load_accounts()
        if chunk.get("account") in accounts:
            accounts[chunk["account"]].update({
                "id_token": acc.get("id_token"),
                "refresh_token": acc.get("refresh_token") or accounts[chunk["account"]].get("refresh_token"),
            })
            save_accounts(accounts)

        return {"ok": True, "version": version, "audio_url": f"/api/audio/{seg_id}?v={version}"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))
    finally:
        lock.release()


@app.post("/api/segment/{seg_id}/approve")
def api_approve(seg_id: str, body: ApproveBody):
    state = load_state()
    _, seg = find_segment(state, seg_id)
    seg["approved"] = bool(body.approved)
    if seg["approved"]:
        seg["dirty"] = False
    save_state(state)
    return {"ok": True, "stats": public_state()["stats"]}


@app.post("/api/approve-all")
def api_approve_all(body: ApproveBody, chunk: int | None = None):
    state = load_state()
    for c in state["chunks"]:
        if chunk is not None and int(c["index"]) != int(chunk):
            continue
        for s in c["segments"]:
            s["approved"] = bool(body.approved)
    save_state(state)
    return {"ok": True, "stats": public_state()["stats"]}


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------
MERGE = {"status": "idle", "log": [], "result": None}


def _gh(args: list[str], env: dict) -> str:
    p = subprocess.run(["gh"] + args, capture_output=True, text=True, env=env)
    return (p.stdout or p.stderr).strip()


def run_merge(quality: str):
    env = dict(os.environ)
    out = os.path.join(WORK, "review", "final.mp4")
    try:
        try:
            os.remove(marker_path())
        except FileNotFoundError:
            pass
        MERGE.update({"status": "running", "log": ["شروع مرج…"], "result": None})
        state = load_state()

        def progress(msg: str):
            MERGE["log"].append(msg)

        result = render.render_final(WORK, state, quality or state.get("quality", "1080p"),
                                     out, state.get("background_mode", "demucs"),
                                     progress=progress)

        release_url = ""
        token = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN")
        repo = env.get("GITHUB_REPOSITORY")
        if token and repo and shutil.which("gh"):
            tag = env.get("RELEASE_TAG") or f"review-{time.strftime('%Y%m%d-%H%M%S')}"
            name = f"dubbed_{state.get('dst_lang','xx')}_{quality or state.get('quality','1080p')}.mp4"
            staged = os.path.join(WORK, "review", name)
            shutil.copy(out, staged)
            progress("آپلود روی GitHub Release…")
            e = dict(env, GH_TOKEN=token)
            _gh(["release", "create", tag, "--title", f"دوبله {state.get('dst_lang')} ({quality})",
                 "--notes", f"review studio merge — {result['segments']} segments"], e)
            _gh(["release", "upload", tag, staged, "--clobber"], e)
            release_url = f"https://github.com/{repo}/releases/tag/{tag}"
            progress(f"ریلیز: {release_url}")

        MERGE.update({"status": "done", "result": {**result, "release_url": release_url}})
        state = load_state()
        state["merge"] = {"status": "done", "result": result, "release_url": release_url}
        save_state(state)
        write_marker({"status": "done", "result": {**result, "release_url": release_url}})
    except Exception as e:
        MERGE.update({"status": "error", "log": MERGE["log"] + [f"خطا: {e}"]})
        try:
            write_marker({"status": "error", "error": str(e)})
        except Exception:
            pass
        try:
            state = load_state()
            state["merge"] = {"status": "error", "error": str(e)}
            save_state(state)
        except Exception:
            pass


@app.post("/api/merge")
def api_merge(body: MergeBody):
    if MERGE.get("status") == "running":
        return {"ok": False, "status": "running"}
    state = load_state()
    missing = [s["id"] for c in state["chunks"] for s in c["segments"] if not s.get("approved")]
    if missing:
        raise HTTPException(400, f"{len(missing)} segments are not approved yet")
    threading.Thread(target=run_merge, args=(body.quality,), daemon=True).start()
    return {"ok": True, "status": "running"}


@app.get("/api/merge")
def api_merge_status():
    return MERGE


@app.get("/api/final")
def api_final():
    path = os.path.join(WORK, "review", "final.mp4")
    if not os.path.exists(path):
        raise HTTPException(404, "not rendered yet")
    return FileResponse(path, media_type="video/mp4", filename="final.mp4")


@app.get("/api/health")
def health():
    return {"ok": True, "workdir": os.path.abspath(WORK)}


@app.get("/api/marker")
def api_marker():
    if not os.path.exists(marker_path()):
        return {"status": "pending"}
    with open(marker_path()) as f:
        return json.load(f)


app.mount("/ui", StaticFiles(directory=UI), name="ui")


# ---------------------------------------------------------------------------
# tunnel helper
# ---------------------------------------------------------------------------
def start_tunnel(port: int) -> str:
    exe = shutil.which("cloudflared")
    if not exe:
        return ""
    proc = subprocess.Popen([exe, "tunnel", "--url", f"http://127.0.0.1:{port}",
                             "--no-autoupdate"], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, bufsize=1)
    deadline = time.time() + 60
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            time.sleep(0.2)
            continue
        m = re.search(r"https://[-a-z0-9]+\.trycloudflare\.com", line)
        if m:
            return m.group(0)
    return ""


def main():
    global WORK, KEY
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="work")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--quality", default="", help="default output quality")
    ap.add_argument("--tunnel", action="store_true", help="expose through a cloudflared quick tunnel")
    ap.add_argument("--key", default="", help="optional access key (added to the printed link)")
    ap.add_argument("--no-key", action="store_true")
    a = ap.parse_args()

    WORK = os.path.abspath(a.workdir)
    if not os.path.exists(state_path()):
        raise SystemExit(f"{state_path()} not found — run scripts/review_build.py first")

    KEY = "" if a.no_key else (a.key or uuid.uuid4().hex[:10])
    state = load_state()
    if a.quality:
        state["quality"] = a.quality
        save_state(state)

    url = f"http://{a.host}:{a.port}/" + (f"?k={KEY}" if KEY else "")
    print("\n" + "=" * 70, flush=True)
    print("  Rask Review Studio", flush=True)
    print(f"  local : {url}", flush=True)

    if a.tunnel:
        import uvicorn
        t = threading.Thread(target=lambda: uvicorn.run(app, host=a.host, port=a.port,
                                                       log_level="warning"), daemon=True)
        t.start()
        time.sleep(1.0)
        public = start_tunnel(a.port)
        if public:
            print(f"  public: {public}/" + (f"?k={KEY}" if KEY else ""), flush=True)
        else:
            print("  public: cloudflared not available/failed", flush=True)
        print("=" * 70 + "\n", flush=True)
        while True:
            time.sleep(3600)

    import uvicorn
    print("=" * 70 + "\n", flush=True)
    uvicorn.run(app, host=a.host, port=a.port, log_level="info")


if __name__ == "__main__":
    main()
