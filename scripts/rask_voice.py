#!/usr/bin/env python3
"""
Voice / transcript operations on a Rask project.

The web editor does exactly this, and it works on the free plan:

  GET   /api/project/{id}/transcript      -> segments (src text + dst text + per-segment audio)
  PATCH /api/project/{id}/transcript      -> save the edited text of one segment
  POST  /api/project/{id}/preview_voiceover  {"segment_ids": [id]}  -> re-synthesise only that segment
  GET   /api/project/{id}/transcript      -> poll until dst.audio points at the new file

The per-segment `dst.audio` link is presigned and expires in ~1 hour, so it is
always downloaded immediately.
"""
from __future__ import annotations

import json
import os
import time
from typing import Optional

import common


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------
def parse_tc(tc: str) -> float:
    """'00:01:06,180' -> 66.18"""
    tc = (tc or "0").replace(",", ".")
    parts = [float(p) for p in tc.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def fmt_tc(seconds: float) -> str:
    seconds = max(0.0, seconds)
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:05.2f}"


# ---------------------------------------------------------------------------
# tokens
# ---------------------------------------------------------------------------
def token_expired(id_token: Optional[str], skew: int = 120) -> bool:
    if not id_token:
        return True
    try:
        import base64
        import json
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        return int(data.get("exp", 0)) - skew < time.time()
    except Exception:
        return False


def ensure_token(acc: dict) -> str:
    """Refresh the IdToken in place if needed. Returns a usable token."""
    tok = acc.get("id_token")
    if tok and not token_expired(tok):
        return tok
    rt = acc.get("refresh_token")
    if rt:
        try:
            res = common.refresh(tok or "", rt)
            acc["id_token"] = res["IdToken"]
            acc["access_token"] = res.get("AccessToken") or acc.get("access_token")
            return acc["id_token"]
        except Exception as e:
            print(f"  [token] refresh failed: {e}", flush=True)
    email, password = acc.get("email"), acc.get("password")
    if email and password:
        res = common.login(email, password)
        acc["id_token"] = res["IdToken"]
        acc["access_token"] = res.get("AccessToken")
        acc["refresh_token"] = res.get("RefreshToken") or acc.get("refresh_token")
        return acc["id_token"]
    raise RuntimeError(f"cannot refresh token for {acc.get('email')}: no refresh token and no password")


def _h(acc: dict) -> dict:
    return {"authorization": f"Bearer {ensure_token(acc)}", "origin": common.APP}


# ---------------------------------------------------------------------------
# transcript
# ---------------------------------------------------------------------------
def get_transcript(acc: dict, project_id: str, attempts: int = 6) -> list[dict]:
    """Read the transcript, retrying Rask's transient 5xx answers."""
    url = f"{common.APP}/api/project/{project_id}/transcript"
    for auth_try in range(2):
        r = common.request_retry("GET", url, headers=_h(acc),
                                 params={"space_id": acc["space_id"]},
                                 timeout=60, attempts=attempts)
        if r.status_code in (401, 403) and auth_try == 0:
            acc["id_token"] = None  # force a token refresh on the next attempt
            continue
        r.raise_for_status()
        return r.json().get("segments", [])
    raise RuntimeError("transcript request unauthorized after token refresh")


def shaped_segments(acc: dict, project_id: str) -> list[dict]:
    """Normalised view: absolute-free times (relative to the chunk), texts, audio url."""
    out = []
    for s in get_transcript(acc, project_id):
        dst = s.get("dst") or {}
        src = s.get("src") or {}
        if not dst.get("text") and not src.get("text"):
            continue
        out.append({
            "id": s.get("id"),
            "start": parse_tc(s.get("start")),
            "end": parse_tc(s.get("end")),
            "src_text": (src.get("text") or "").strip(),
            "dst_text": (dst.get("text") or "").strip(),
            "dst_lang": dst.get("lang") or src.get("lang"),
            "audio_url": dst.get("audio"),
            "src_audio": src.get("audio"),
        })
    out.sort(key=lambda x: x["start"])
    return out


def set_segment_text(acc: dict, project_id: str, seg_id: str, text: str,
                     lang: Optional[str] = None) -> None:
    body = {"segments": [{"id": seg_id, "dst": {"lang": lang, "text": text}}]}
    for attempt in range(3):
        r = common.S.patch(f"{common.APP}/api/project/{project_id}/transcript",
                           params={"space_id": acc["space_id"]}, headers=_h(acc),
                           json=body, timeout=60)
        if r.status_code == 200:
            return
        if r.status_code == 401:
            acc["id_token"] = None
            continue
        if r.status_code >= 500 and attempt < 2:
            time.sleep(2)
            continue
        raise RuntimeError(f"save text failed: {r.status_code} {r.text[:300]}")
    raise RuntimeError("save text failed after retries")


def regenerate_segment(acc: dict, project_id: str, seg_id: str, old_audio: Optional[str],
                       local_path: Optional[str] = None,
                       timeout: float = 240, poll: float = 2.0) -> str:
    """
    Re-synthesise one segment and return the new (presigned) audio url.

    Rask keeps the same object key for a re-voiced segment (`tts_<id>.mp3`) and
    only re-signs it, so a changed signature *or* changed bytes both count as
    "done". The byte comparison is the reliable one when the signature was
    refreshed within the same second.
    """
    import hashlib

    r = common.request_retry("POST", f"{common.APP}/api/project/{project_id}/preview_voiceover",
                             params={"space_id": acc["space_id"]}, headers=_h(acc),
                             json_body={"segment_ids": [seg_id]}, timeout=60)
    if r.status_code not in (200, 201, 202):
        raise RuntimeError(f"preview_voiceover failed: {r.status_code} {r.text[:300]}")

    old_hash = None
    if local_path and os.path.exists(local_path):
        with open(local_path, "rb") as f:
            old_hash = hashlib.md5(f.read()).hexdigest()

    started = time.time()
    next_hash_check = started + 10
    last_url = old_audio
    while time.time() < started + timeout:
        time.sleep(poll)
        try:
            current = shaped_segments(acc, project_id)
        except Exception as e:  # transient Rask error while polling
            print(f"  [regen] poll failed, retrying: {e}", flush=True)
            continue
        for s in current:
            if s["id"] != seg_id:
                continue
            url = s.get("audio_url") or ""
            if not url:
                continue
            last_url = url
            if url != old_audio:
                return url
            if old_hash and time.time() >= next_hash_check:
                next_hash_check = time.time() + 8
                try:
                    with common.S.get(media_url(url), timeout=60) as resp:
                        resp.raise_for_status()
                        h = hashlib.md5(resp.content).hexdigest()
                    if h != old_hash:
                        return url
                except Exception:
                    pass
            break
    raise RuntimeError("re-voicing timed out (segment audio did not change)")


# ---------------------------------------------------------------------------
# media
# ---------------------------------------------------------------------------
def media_url(url: str) -> str:
    if url.startswith("http"):
        return url
    if url.startswith("s3://"):
        raise RuntimeError("got an s3:// uri, expected a presigned url")
    return common.APP + url


def download(url: str, dest: str) -> str:
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    with common.S.get(media_url(url), stream=True, timeout=300) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                if chunk:
                    f.write(chunk)
    return dest


def save_chunk_assets(acc: dict, project_id: str, out_dir: str, index: int) -> str:
    """
    Persist the transcript and the segment audio next to the dubbed video.

    The review stage runs on a different runner, often half an hour later:
    the per-segment presigned links expire in ~1h and Rask sometimes answers
    502. Keeping a copy inside the account runner's artifact removes both
    dependencies, so the studio can always be built from local files.
    """
    segs = shaped_segments(acc, project_id)
    audio_dir = os.path.join(out_dir, "seg_audio")
    os.makedirs(audio_dir, exist_ok=True)
    keep = []
    for s in segs:
        url = s.get("audio_url") or ""
        name = ""
        if url:
            ext = ".wav" if ".wav" in url.split("?")[0].lower() else ".mp3"
            name = f"{s['id']}{ext}"
            dest = os.path.join(audio_dir, name)
            if not (os.path.exists(dest) and os.path.getsize(dest) > 500):
                try:
                    download(url, dest)
                except Exception as e:
                    print(f"  [warn] segment audio {s['id']} failed: {e}", flush=True)
                    name = ""
        keep.append({
            "id": s["id"],
            "start": s["start"],
            "end": s["end"],
            "src_text": s["src_text"],
            "dst_text": s["dst_text"],
            "dst_lang": s["dst_lang"],
            "audio": name,
            "remote_audio": url,
        })
    path = os.path.join(out_dir, f"segments_{int(index):03d}.json")
    with open(path, "w") as f:
        json.dump({"index": int(index), "project_id": project_id, "segments": keep},
                  f, ensure_ascii=False, indent=2)
    return path
