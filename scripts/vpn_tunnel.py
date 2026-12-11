"""Bring up the awmvpn tunnel just for the video download.

The runner's datacenter IP is what YouTube blocks ("Sign in to confirm you're
not a bot").  awmvpn (https://github.com/aiwithMase/awmvpn) is an open-source
client that exits through Mozilla's proxy network, which YouTube accepts.

Only the download uses it: the core is started right before the fetch and
killed as soon as the file is on disk, so the dubbing stages never see it.

Input, all optional (the bot hands them out as one-time URLs):

  AWMVPN_TOKEN_URL   URL that returns an ``awm_...`` subscription token
  AWMVPN_TOKEN       the token itself, for a manual dispatch
  AWMVPN_CORE_URL    override the pinned awmvpn-core tarball
  AWMVPN_CORE_SHA    sha256 of that tarball ("" disables the check)
  AWMVPN_LICENSE_API override the token->credentials endpoint

Nothing here is fatal: when the tunnel cannot start, the caller falls back to
cookies / a direct request and the log says why.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.parse

import requests

CORE_VERSION = "1.0.9"
CORE_URL = (
    "https://github.com/AiWithMase/awmvpn/releases/download/v1.0.9/"
    "awmvpn-core-linux-amd64.tar.gz"
)
CORE_SHA = "83e5be3fba69b9d1b57b76de9db6a104ab822c5bde84ce97565b0070ec3ae6f6"
LICENSE_API = "https://www.aiwithmase.ir/wp-json/awmvpn/v1"

PROXY = "http://127.0.0.1:10810"
DASHBOARD = "http://127.0.0.1:10820"

TOKEN_RE = re.compile(r"^awm_[0-9a-f]{16,}$", re.I)


def log(msg: str) -> None:
    print(f"[vpn] {msg}", flush=True)


class Tunnel:
    """A running core plus the proxy it serves; stop() kills it."""

    def __init__(self, proc: subprocess.Popen, proxy: str, egress: str):
        self.proc = proc
        self.proxy = proxy
        self.egress = egress

    def stop(self) -> None:
        if self.proc.poll() is not None:
            return
        log("stopping the tunnel")
        try:
            self.proc.terminate()
            self.proc.wait(timeout=10)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass

    def __enter__(self) -> "Tunnel":
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def _token() -> str | None:
    token = (os.environ.get("AWMVPN_TOKEN") or "").strip()
    if not token:
        url = (os.environ.get("AWMVPN_TOKEN_URL") or "").strip()
        if not url:
            return None
        try:
            token = requests.get(url, timeout=20).text.strip()
        except Exception as e:  # noqa: BLE001 - the download must still happen
            log(f"could not fetch the token: {e}")
            return None
    if not TOKEN_RE.match(token):
        log("the token does not look like awm_<hex>; ignoring it")
        return None
    return token


def _redeem(token: str) -> dict | None:
    api = (os.environ.get("AWMVPN_LICENSE_API") or LICENSE_API).rstrip("/")
    try:
        r = requests.post(
            f"{api}/client/redeem",
            json={"token": token},
            headers={"user-agent": "awmvpn-client/1.0"},
            timeout=30,
        )
    except Exception as e:  # noqa: BLE001
        log(f"could not reach the license server: {e}")
        return None
    if r.status_code >= 400:
        log(f"the license server refused the token: {r.status_code} {r.text[:160]}")
        return None
    try:
        creds = r.json()
    except ValueError:
        log("the license server answered with something unreadable")
        return None
    if not creds.get("refresh_token"):
        log("the license answer carried no refresh token")
        return None
    return creds


def _core_binary(workdir: str) -> str | None:
    """The awmvpn-core executable, downloaded once per run."""
    explicit = os.environ.get("AWMVPN_CORE_BIN")
    if explicit:
        return explicit
    local = shutil.which("awmvpn-core")
    if local:
        return local

    url = os.environ.get("AWMVPN_CORE_URL") or CORE_URL
    sha = os.environ.get("AWMVPN_CORE_SHA", CORE_SHA)
    cache = os.path.join(workdir, "awmvpn")
    os.makedirs(cache, exist_ok=True)
    archive = os.path.join(cache, "awmvpn-core.tar.gz")
    if not os.path.exists(archive):
        log(f"downloading awmvpn-core {CORE_VERSION}")
        try:
            with requests.get(url, stream=True, timeout=120) as r:
                r.raise_for_status()
                with open(archive, "wb") as f:
                    for block in r.iter_content(1 << 20):
                        f.write(block)
        except Exception as e:  # noqa: BLE001
            log(f"download failed: {e}")
            return None

    if sha:
        digest = hashlib.sha256(open(archive, "rb").read()).hexdigest()
        if digest != sha:
            log(f"checksum mismatch ({digest}); refusing to run it")
            os.unlink(archive)
            return None

    try:
        with tarfile.open(archive, "r:gz") as tar:
            try:
                tar.extractall(cache, filter="data")
            except TypeError:  # Python < 3.12
                tar.extractall(cache)
    except Exception as e:  # noqa: BLE001
        log(f"could not unpack the core: {e}")
        return None

    for root, _dirs, files in os.walk(cache):
        if "awmvpn-core" in files:
            path = os.path.join(root, "awmvpn-core")
            os.chmod(path, 0o755)
            return path
    log("the archive held no awmvpn-core")
    return None


def _wait_port(port: int, seconds: float) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(1)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.3)
    return False


def _import_account(binary: str, workdir: str, creds: dict) -> subprocess.Popen | None:
    data = os.path.join(workdir, "awmvpn-data")
    os.makedirs(data, exist_ok=True)
    log_file = open(os.path.join(workdir, "awmvpn.log"), "w")
    proc = subprocess.Popen(
        [binary, "-plain", "-data-dir", data],
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    token_file = os.path.join(data, "local-api.token")
    deadline = time.time() + 30
    while time.time() < deadline and not os.path.exists(token_file):
        if proc.poll() is not None:
            log("the core exited while starting")
            return None
        time.sleep(0.3)
    if not os.path.exists(token_file):
        log("the core did not come up in 30s")
        return None

    if not _wait_port(10820, 15):
        log("the dashboard port never opened")
        return None

    api_token = open(token_file).read().strip()
    body = {
        "email": creds.get("email", ""),
        "refresh_token": creds["refresh_token"],
        "access_token": creds.get("access_token", ""),
        "scope": creds.get("scope", ""),
        "expires_in": int(creds.get("expires_in") or 0),
    }
    try:
        r = requests.post(
            f"{DASHBOARD}/api/accounts/import",
            json=body,
            headers={"x-local-token": api_token},
            timeout=30,
        )
    except Exception as e:  # noqa: BLE001
        log(f"importing the account failed: {e}")
        return None
    if r.status_code >= 400:
        log(f"the core refused the account: {r.status_code} {r.text[:200]}")
        return None
    return proc


def _egress(proxy: str) -> str | None:
    """The public IP behind the tunnel, as YouTube will see it."""
    try:
        r = requests.get(
            "https://api.ipify.org",
            proxies={"http": proxy, "https": proxy},
            timeout=15,
        )
        if r.ok:
            return r.text.strip()
    except Exception:  # noqa: BLE001
        return None
    return None


def maybe_start(workdir: str) -> Tunnel | None:
    """Start the tunnel when a token is configured; None otherwise."""
    token = _token()
    if not token:
        return None

    creds = _redeem(token)
    if not creds:
        return None
    expires = creds.get("expires_at")
    if expires:
        log(f"subscription ends {expires}")

    binary = _core_binary(workdir)
    if not binary:
        return None

    proc = _import_account(binary, workdir, creds)
    if not proc:
        return None

    # The proxy connects to Mozilla lazily, on the first request; polling the
    # public IP is both the readiness check and the log line that proves it.
    deadline = time.time() + 60
    ip = None
    while time.time() < deadline:
        ip = _egress(PROXY)
        if ip:
            break
        if proc.poll() is not None:
            log("the core exited after the account import")
            return None
        time.sleep(2)
    if not ip:
        log("the tunnel did not carry traffic in 60s")
        proc.terminate()
        return None

    log(f"ready, egress {ip}")
    return Tunnel(proc, PROXY, ip)
