"""
Shared helpers for the Rask free-tier dubbing pipeline.

Everything is driven through the same HTTP APIs the Rask web app uses:
  - Cognito (SignUp / ConfirmSignUp / InitiateAuth) for accounts
  - emailnator for the dot-Gmail address + verification code
  - rst.rask.ai  (library / accounts)
  - app.rask.ai  (space / project)

Only the standard library + requests are required.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
import urllib.parse
from typing import Any, Optional

import requests

# ---------------------------------------------------------------------------
# Endpoints / constants (discovered from the Rask web app chunks)
# ---------------------------------------------------------------------------
COGNITO_URL = "https://cognito-idp.us-east-2.amazonaws.com/"
COGNITO_CLIENT_ID = "3l205dqshftlhc51jbgppfe68n"
APP = "https://app.rask.ai"
RST = "https://rst.rask.ai"
EMAILNATOR = "https://www.emailnator.com"

FREE_LANGS = {"fa-ir", "fa-af", "pt-pt"}  # languages known to accept free_dubbing

DEFAULT_TIMEOUT = 30


def log(*args: Any) -> None:
    print(*args, flush=True)


# ---------------------------------------------------------------------------
# Low level HTTP
# ---------------------------------------------------------------------------
def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": "rask-dub-pipeline/1.0"})
    return s


S = _session()


def json_call(method: str, url: str, *, headers: Optional[dict] = None,
              json_body: Any = None, params: Optional[dict] = None,
              timeout: int = DEFAULT_TIMEOUT) -> requests.Response:
    return S.request(method, url, headers=headers, json=json_body,
                     params=params, timeout=timeout)


RETRY_STATUS = {429, 500, 502, 503, 504}


def request_retry(method: str, url: str, *, headers: Optional[dict] = None,
                  json_body: Any = None, params: Optional[dict] = None,
                  timeout: int = DEFAULT_TIMEOUT, attempts: int = 6,
                  backoff: float = 4.0, log_fn=log) -> requests.Response:
    """HTTP call that survives Rask's transient 502/503/429 hiccups.

    Rask's API sporadically answers 502 Bad Gateway for a few seconds. Losing
    the whole run to that (the review stage starts ~25 min after the dubbing
    finished) is not acceptable, so we back off and retry.
    """
    delay = backoff
    last_exc: Optional[Exception] = None
    r: Optional[requests.Response] = None
    for attempt in range(1, attempts + 1):
        try:
            r = json_call(method, url, headers=headers, json_body=json_body,
                          params=params, timeout=timeout)
        except requests.RequestException as exc:
            last_exc = exc
            log_fn(f"  [http] {method} {url} attempt {attempt}/{attempts}: {exc}")
        else:
            if r.status_code not in RETRY_STATUS:
                return r
            log_fn(f"  [http] {method} {url} attempt {attempt}/{attempts}: "
                   f"{r.status_code} {r.text[:120]}")
        if attempt < attempts:
            time.sleep(min(delay, 20))
            delay *= 2
    if r is not None:
        return r
    raise RuntimeError(f"{method} {url} failed after {attempts} attempts: {last_exc}")


def auth_headers(id_token: str) -> dict:
    return {"authorization": f"Bearer {id_token}", "origin": APP}


# ---------------------------------------------------------------------------
# Emailnator
# ---------------------------------------------------------------------------
def generate_email() -> str:
    r = json_call("POST", f"{EMAILNATOR}/api/generate-email",
                  headers={"content-type": "application/json", "accept": "application/json"},
                  json_body={"ids": [3]})
    r.raise_for_status()
    d = r.json()
    email = d.get("email")
    if not email or not email.endswith("@gmail.com"):
        raise RuntimeError(f"emailnator returned bad address: {d}")
    return email


def list_messages(email: str) -> list[dict]:
    r = json_call("POST", f"{EMAILNATOR}/api/message-list",
                  headers={"content-type": "application/json", "accept": "application/json"},
                  json_body={"email": email, "limit": 30})
    if r.status_code != 200:
        return []
    try:
        return [m for m in r.json().get("messages", []) if not m.get("locked")]
    except Exception:
        return []


def message_content(msg_id: str) -> str:
    safe = urllib.parse.quote(msg_id, safe="")
    r = S.get(f"{EMAILNATOR}/api/message/{safe}", headers={"accept": "application/json"}, timeout=30)
    if r.status_code != 200:
        return ""
    try:
        d = r.json()
    except Exception:
        return r.text
    if isinstance(d, dict):
        return d.get("content") or d.get("html") or json.dumps(d)
    return str(d)


def extract_code(html: str) -> Optional[str]:
    text = re.sub(r"<[^>]+>", " ", html or "")
    text = re.sub(r"\s+", " ", text)
    # Prefer a 6-digit code near "verification / confirm / code", allowing
    # spaces or dashes between digits (e.g. "444 758").
    six = r"(\d(?:[\s\-]?\d){5})"
    near = re.search(r"(?i)(verification|confirm|code)[^0-9]{0,80}" + six, text)
    if near:
        return re.sub(r"\D", "", near.group(2))
    # Otherwise any standalone 6-digit group.
    m = re.search(r"(?<!\d)" + six + r"(?!\d)", text)
    return re.sub(r"\D", "", m.group(1)) if m else None


def find_rask_code(email: str, timeout: float = 180.0, interval: float = 8.0) -> Optional[str]:
    deadline = time.time() + timeout
    seen: set[str] = set()
    while time.time() < deadline:
        for m in list_messages(email):
            mid = m.get("id")
            if not mid or mid in seen:
                continue
            seen.add(mid)
            frm = (m.get("from") or "").lower()
            subj = (m.get("subject") or "").lower()
            if "rask" not in frm and "rask" not in subj and "verify" not in frm:
                continue
            code = extract_code(message_content(mid))
            if code:
                return code
        time.sleep(interval)
    return None


# ---------------------------------------------------------------------------
# Cognito
# ---------------------------------------------------------------------------
def cognito(target: str, body: dict) -> requests.Response:
    return json_call(
        "POST", COGNITO_URL,
        headers={
            "content-type": "application/x-amz-json-1.1",
            "x-amz-target": f"AWSCognitoIdentityProviderService.{target}",
            "origin": APP,
        },
        json_body=body, timeout=30,
    )


def generate_password() -> str:
    # Cognito default policy: upper, lower, digit, symbol, >= 8
    return "Rsk#" + secrets.token_hex(6) + "!A1"


def signup_once(email: str, password: str, log_fn=log) -> bool:
    r = cognito("SignUp", {
        "ClientId": COGNITO_CLIENT_ID,
        "Username": email,
        "Password": password,
        "UserAttributes": [{"Name": "email", "Value": email}],
        "ValidationData": None,
    })
    if r.status_code == 200 and "UserSub" in r.text:
        return True
    log_fn(f"  SignUp failed for {email}: {r.status_code} {r.text[:200]}")
    return False


def confirm_signup(email: str, code: str, log_fn=log) -> bool:
    r = cognito("ConfirmSignUp", {
        "ClientId": COGNITO_CLIENT_ID,
        "Username": email,
        "ConfirmationCode": code,
    })
    if r.status_code == 200:
        return True
    log_fn(f"  ConfirmSignUp failed: {r.status_code} {r.text[:200]}")
    return False


def login(email: str, password: str) -> dict:
    r = cognito("InitiateAuth", {
        "AuthFlow": "USER_PASSWORD_AUTH",
        "ClientId": COGNITO_CLIENT_ID,
        "AuthParameters": {"USERNAME": email, "PASSWORD": password},
    })
    if r.status_code != 200:
        raise RuntimeError(f"login failed: {r.status_code} {r.text[:300]}")
    d = r.json()
    return d["AuthenticationResult"]


def refresh(id_token: str, refresh_token: str) -> dict:
    r = cognito("InitiateAuth", {
        "AuthFlow": "REFRESH_TOKEN_AUTH",
        "ClientId": COGNITO_CLIENT_ID,
        "AuthParameters": {"REFRESH_TOKEN": refresh_token},
    })
    if r.status_code != 200:
        raise RuntimeError(f"refresh failed: {r.status_code} {r.text[:300]}")
    return r.json()["AuthenticationResult"]


# ---------------------------------------------------------------------------
# Account + space bootstrap
# ---------------------------------------------------------------------------
def get_or_create_backend_user(id_token: str, email: str) -> dict:
    h = auth_headers(id_token)
    r = S.get(f"{RST}/api/accounts/v1/users/current", headers=h, timeout=30)
    if r.status_code == 200:
        return r.json()
    # New Cognito user: create the backend record. The API wants the IdToken in
    # the body as well as in the Authorization header.
    r = S.post(f"{RST}/api/accounts/v1/users", headers=h,
               json={"email": email, "referral_id": "", "token": id_token},
               timeout=30)
    if r.status_code in (200, 201):
        data = r.json()
        if isinstance(data, dict) and data.get("id"):
            return data
    elif "already exists" not in r.text.lower():
        raise RuntimeError(f"create backend user failed: {r.status_code} {r.text[:300]}")
    r = S.get(f"{RST}/api/accounts/v1/users/current", headers=h, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"backend user lookup failed: {r.status_code} {r.text[:300]}")
    return r.json()


def get_or_create_space(id_token: str) -> str:
    """
    The app creates the user record *and* a default space in one call
    (`POST /api/user`), so we bootstrap there first and then read the space.
    """
    h = auth_headers(id_token)
    r = S.get(f"{APP}/api/user", headers=h, timeout=30)
    if r.status_code != 200:
        body = {"attribution": {}, "referral_id": "", "linkedin": None,
                "microsoft_ads": None, "openai_ads": None}
        r = S.post(f"{APP}/api/user", headers=h, json=body, timeout=30)
        if r.status_code not in (200, 201, 409):
            raise RuntimeError(f"create app user failed: {r.status_code} {r.text[:300]}")

    r = S.get(f"{APP}/api/space", headers=h, timeout=30)
    if r.status_code == 200:
        data = r.json()
        spaces = data if isinstance(data, list) else data.get("items", [])
        if spaces:
            default = [s for s in spaces if s.get("is_default")] or spaces
            return default[0]["id"]
    r = S.post(f"{APP}/api/space", headers=h,
               json={"name": "My Teamspace", "color": "#3d3de9"}, timeout=30)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"create space failed: {r.status_code} {r.text[:300]}")
    data = r.json()
    if isinstance(data, dict) and data.get("id"):
        return data["id"]
    return get_or_create_space(id_token)


def create_account(max_attempts: int = 10, log_fn=log) -> dict:
    """Register a fresh emailnator dot-Gmail account, verify it and return tokens."""
    for attempt in range(1, max_attempts + 1):
        email = generate_email()
        password = os.environ.get("RASK_PASSWORD") or generate_password()
        log_fn(f"[account] attempt {attempt}: {email}")
        if not signup_once(email, password, log_fn):
            continue
        log_fn("[account] waiting for the verification email ...")
        code = find_rask_code(email, timeout=180)
        if not code:
            log_fn("[account] no verification mail, trying another address")
            continue
        if not confirm_signup(email, code, log_fn):
            continue
        try:
            tok = login(email, password)
        except Exception as e:
            log_fn(f"[account] login failed: {e}")
            continue
        # Mirror the web app: app user + default space first, then the
        # library/accounts record used by the media + project APIs.
        space_id = get_or_create_space(tok["IdToken"])
        user = get_or_create_backend_user(tok["IdToken"], email)
        log_fn(f"[account] ready user={user.get('id')} space={space_id}")
        return {
            "email": email,
            "password": password,
            "id_token": tok["IdToken"],
            "access_token": tok.get("AccessToken"),
            "refresh_token": tok.get("RefreshToken"),
            "user_id": user.get("id"),
            "space_id": space_id,
        }
    raise RuntimeError(f"could not create an account after {max_attempts} attempts")


def accounts_from_env() -> list[dict]:
    raw = os.environ.get("RASK_ACCOUNTS", "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception as e:
        raise RuntimeError(f"RASK_ACCOUNTS is not valid JSON: {e}")
    if not isinstance(data, list):
        raise RuntimeError("RASK_ACCOUNTS must be a JSON list")
    return data


def materialize_account(acc: dict) -> dict:
    """Turn an env entry (token pair or email/password) into a ready account dict."""
    if acc.get("id_token") and acc.get("space_id"):
        return acc
    if acc.get("email") and acc.get("password"):
        tok = login(acc["email"], acc["password"])
        user = get_or_create_backend_user(tok["IdToken"], acc["email"])
        space = get_or_create_space(tok["IdToken"])
        return {
            "email": acc["email"], "password": acc["password"],
            "id_token": tok["IdToken"], "access_token": tok.get("AccessToken"),
            "refresh_token": tok.get("RefreshToken"),
            "user_id": user.get("id"), "space_id": space,
        }
    raise RuntimeError("RASK_ACCOUNTS entry needs id_token+space_id or email+password")


def account_key(acc: dict) -> str:
    return (acc.get("email") or acc.get("space_id")
            or (acc.get("id_token") or "")[:24] or "unknown")


def resolve_account(group_index: int, auto_signup: bool = True,
                    used: Optional[set] = None, log_fn=log) -> dict:
    """
    Pick an account for a group.

    Pre-made accounts (RASK_ACCOUNTS) are preferred and never reused: after an
    account runs out of free minutes the group falls through to the next unused
    one, and only when that list is exhausted (or empty) is a new emailnator
    account registered.
    """
    used = used if used is not None else set()
    accounts = accounts_from_env()
    if accounts:
        order = list(range(len(accounts)))
        if 0 <= group_index < len(accounts):
            order.remove(group_index)
            order.insert(0, group_index)
        for i in order:
            raw = accounts[i]
            if account_key(raw) in used:
                continue
            ready = materialize_account(raw)
            if account_key(ready) not in used:
                return ready
        if not auto_signup:
            raise RuntimeError(
                "all pre-made accounts are used up: add more entries to "
                "RASK_ACCOUNTS or enable auto_signup")
    if auto_signup:
        return create_account(log_fn=log_fn)
    raise RuntimeError("no accounts available: set RASK_ACCOUNTS or enable auto signup")


# ---------------------------------------------------------------------------
# Media upload / project / download
# ---------------------------------------------------------------------------
def upload_media(acc: dict, path: str, name: str) -> tuple[str, str]:
    h = {"authorization": f"Bearer {acc['id_token']}", "origin": APP}
    with open(path, "rb") as f:
        r = S.post(
            f"{RST}/api/library/v1/media",
            params={"space_id": acc["space_id"], "kind": "video"},
            headers=h,
            data={"name": name},
            files={"data": (os.path.basename(path), f, "video/mp4")},
            timeout=600,
        )
    if r.status_code != 200:
        raise RuntimeError(f"media upload failed: {r.status_code} {r.text[:300]}")
    d = r.json()
    return d["id"], d.get("status", "ready")


def wait_media(acc: dict, media_id: str, timeout: float = 300) -> None:
    h = {"authorization": f"Bearer {acc['id_token']}", "origin": APP}
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = S.get(f"{RST}/api/library/v1/media/{media_id}",
                  params={"space_id": acc["space_id"]}, headers=h, timeout=30)
        if r.status_code in (404, 405):
            return  # listing not exposed; upload already returned ready
        if r.status_code == 200:
            st = r.json().get("status")
            if st == "ready":
                return
            if st == "failed":
                raise RuntimeError("media processing failed")
        time.sleep(5)
    raise RuntimeError("media did not become ready in time")


def create_project(acc: dict, media_id: str, src_lang: str, dst_lang: str, name: str,
                   prompt: Optional[str] = None) -> str:
    h = auth_headers(acc["id_token"])
    attempts = [dst_lang in FREE_LANGS, dst_lang not in FREE_LANGS]
    last = None
    for free in attempts:
        body = {
            "name": name,
            "src_lang": src_lang,
            "dst_lang": dst_lang,
            "free_dubbing": free,
            "num_speakers": 1,
            "video_id": media_id,
            "space_id": acc["space_id"],
            # Same optional instruction box as the web UI ("formal tone", a
            # name to keep, pronunciation hints, ...). None = no instruction.
            "prompt": (prompt or None),
        }
        r = S.post(f"{APP}/api/project/", params={"space_id": acc["space_id"]},
                   headers=h, json=body, timeout=60)
        if r.status_code == 200:
            return r.json()["id"]
        last = r
        txt = r.text.lower()
        if "no video credits" in txt or "credits" in txt:
            raise QuotaExceeded(r.text[:300])
        if "not supported" not in txt and "free_dubbing" not in txt:
            break
    raise RuntimeError(f"create project failed: {last.status_code} {last.text[:300]}")


class QuotaExceeded(RuntimeError):
    pass


def wait_project(acc: dict, project_id: str, timeout: float = 1800,
                 poll: float = 10, log_fn=log) -> dict:
    h = auth_headers(acc["id_token"])
    deadline = time.time() + timeout
    last_status = None
    while time.time() < deadline:
        r = S.get(f"{APP}/api/project/{project_id}",
                  params={"space_id": acc["space_id"]}, headers=h, timeout=30)
        if r.status_code != 200:
            time.sleep(poll)
            continue
        d = r.json()
        st = d.get("status")
        if st != last_status:
            log_fn(f"  project {project_id[:8]} status={st}")
            last_status = st
        if d.get("error_message"):
            raise RuntimeError(f"project failed: {d.get('error_message')}")
        done = st in ("merging_done", "transcript_edited", "dubbing_done",
                      "done", "completed") or (st or "").endswith("_done")
        if d.get("translated_video") and done:
            return d
        if st in ("failed", "error"):
            raise RuntimeError(f"project failed with status {st}")
        time.sleep(poll)
    raise RuntimeError(f"project {project_id} not finished (last status={last_status})")


def download_path(path: str, dest: str) -> str:
    url = path if path.startswith("http") else APP + path
    with S.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
        with open(dest, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                if chunk:
                    f.write(chunk)
    return dest


def dub_chunk(acc: dict, video_path: str, src_lang: str, dst_lang: str,
              name: str, out_path: str, log_fn=log,
              prompt: Optional[str] = None) -> dict:
    media_id, status = upload_media(acc, video_path, name)
    if status != "ready":
        wait_media(acc, media_id)
    pid = create_project(acc, media_id, src_lang, dst_lang, name, prompt=prompt)
    log_fn(f"  media={media_id[:8]} project={pid[:8]}")
    d = wait_project(acc, pid, log_fn=log_fn)
    download_path(d["translated_video"], out_path)
    result = {"project_id": pid, "media_id": media_id, "video": out_path,
              "status": d.get("status")}
    # subtitles are a nice extra, never fail the run because of them
    for key, suffix in (("translation_srt_path", ".srt"), ("translation_vtt_path", ".vtt")):
        p = d.get(key)
        if p:
            try:
                download_path(p, os.path.splitext(out_path)[0] + suffix)
                result[suffix.lstrip(".")] = os.path.splitext(out_path)[0] + suffix
            except Exception as e:
                log_fn(f"  subtitle download skipped: {e}")
    return result
