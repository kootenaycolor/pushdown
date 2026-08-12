"""Dropbox OAuth token management for Pushdown.

Uses PKCE (no client secret needed for public apps).
Tokens: ~/.pushdown/dropbox-accounts/<account_id>/token.json (chmod 600, atomic).
Index:  ~/.pushdown/dropbox-accounts/index.json
"""

import base64
import hashlib
import http.server
import json
import os
import secrets
import time
import uuid
import webbrowser
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse, urlencode

import requests

OAUTH_PORT   = 51433
REDIRECT_URI = f"http://localhost:{OAUTH_PORT}"
AUTH_URL     = "https://www.dropbox.com/oauth2/authorize"
TOKEN_URL    = "https://api.dropboxapi.com/oauth2/token"
ACCOUNTS_URL = "https://api.dropboxapi.com/2/users/get_current_account"

ACCOUNTS_DIR = Path.home() / ".pushdown" / "dropbox-accounts"
INDEX_PATH   = ACCOUNTS_DIR / "index.json"

SCOPES = [
    "account_info.read",
    "files.content.read",
    "files.metadata.read",
    "sharing.read",
]


# ── Index helpers ─────────────────────────────────────────────────────────────

def _load_index() -> list[dict]:
    if INDEX_PATH.exists():
        try:
            return json.loads(INDEX_PATH.read_text())
        except Exception:
            pass
    return []


def _save_index(accounts: list[dict]) -> None:
    ACCOUNTS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(accounts, indent=2))
    tmp.replace(INDEX_PATH)


def list_accounts() -> list[dict]:
    return _load_index()


def get_account(account_id: str) -> Optional[dict]:
    for a in _load_index():
        if a["id"] == account_id:
            return a
    return None


# ── Token storage ─────────────────────────────────────────────────────────────

def _token_path(account_id: str) -> Path:
    return ACCOUNTS_DIR / account_id / "token.json"


def _load_token(account_id: str) -> dict:
    p = _token_path(account_id)
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            pass
    return {}


def _save_token(account_id: str, data: dict) -> None:
    p = _token_path(account_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(p)
    p.chmod(0o600)


def _refresh_token(account_id: str, token: dict) -> dict:
    """Refresh access token if a refresh_token is available."""
    refresh = token.get("refresh_token")
    app_key = token.get("app_key")
    if not refresh or not app_key:
        return token
    try:
        resp = requests.post(TOKEN_URL, data={
            "grant_type":    "refresh_token",
            "refresh_token": refresh,
            "client_id":     app_key,
        }, timeout=15)
        if resp.ok:
            new = resp.json()
            token = {**token, **new}
            _save_token(account_id, token)
    except Exception:
        pass
    return token


def get_access_token(account_id: str) -> Optional[str]:
    """Return a valid access token, refreshing if needed. None if not found."""
    token = _load_token(account_id)
    if not token.get("access_token"):
        return None
    token = _refresh_token(account_id, token)
    return token.get("access_token")


# ── OAuth PKCE flow ───────────────────────────────────────────────────────────

class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    code: Optional[str] = None

    def do_GET(self) -> None:
        qs = parse_qs(urlparse(self.path).query)
        _CallbackHandler.code = (qs.get("code") or [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(
            b"<html><body style='font-family:sans-serif;padding:40px'>"
            b"<h2>&#10003; Dropbox connected to Pushdown</h2>"
            b"<p>You can close this tab.</p></body></html>"
        )

    def log_message(self, *_):  # type: ignore[override]
        pass


def add_account(app_key: str, display_name: str = "") -> dict:
    """Run PKCE flow, store token, return account record {id, name, email}."""
    # Generate PKCE pair
    verifier  = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=").decode()
    )

    auth_url = (
        f"{AUTH_URL}?client_id={app_key}"
        f"&response_type=code"
        f"&code_challenge={challenge}"
        f"&code_challenge_method=S256"
        f"&redirect_uri={REDIRECT_URI}"
        f"&token_access_type=offline"
        f"&scope={'+'.join(SCOPES)}"
    )

    _CallbackHandler.code = None
    server = http.server.HTTPServer(("localhost", OAUTH_PORT), _CallbackHandler)
    server.timeout = 120

    webbrowser.open(auth_url)

    deadline = time.monotonic() + 120
    while _CallbackHandler.code is None and time.monotonic() < deadline:
        server.handle_request()
    server.server_close()

    code = _CallbackHandler.code
    if not code:
        raise RuntimeError("OAuth timed out — no authorisation code received.")

    resp = requests.post(TOKEN_URL, data={
        "code":          code,
        "grant_type":    "authorization_code",
        "client_id":     app_key,
        "code_verifier": verifier,
        "redirect_uri":  REDIRECT_URI,
    }, timeout=15)
    resp.raise_for_status()
    token_data = resp.json()
    token_data["app_key"] = app_key

    # Fetch account info for display
    info_resp = requests.post(ACCOUNTS_URL, headers={
        "Authorization": f"Bearer {token_data['access_token']}",
        "Content-Type":  "application/json",
    }, data="null", timeout=10)

    if info_resp.ok:
        info = info_resp.json()
        name  = info.get("name", {}).get("display_name", display_name or "Dropbox")
        email = info.get("email", "")
    else:
        name  = display_name or "Dropbox"
        email = ""

    account_id = str(uuid.uuid4())
    _save_token(account_id, token_data)

    record = {"id": account_id, "name": name, "email": email}
    accounts = _load_index()
    accounts.append(record)
    _save_index(accounts)

    return record


def remove_account(account_id: str) -> None:
    """Delete token file and remove from index."""
    import shutil
    acct_dir = ACCOUNTS_DIR / account_id
    if acct_dir.exists():
        shutil.rmtree(acct_dir, ignore_errors=True)
    accounts = [a for a in _load_index() if a["id"] != account_id]
    _save_index(accounts)
