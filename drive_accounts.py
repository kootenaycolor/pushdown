# ── Drive account manager ─────────────────────────────────────────────────────
# Shares the account store with Uplift so accounts added in either app are
# immediately visible in the other. Storage paths and Keychain service names
# are intentionally identical to Uplift's drive_accounts.py.
# ─────────────────────────────────────────────────────────────────────────────
"""Named Google Drive accounts for Pushdown.

Account store is SHARED with Uplift — adding an account in either app makes it
available in the other automatically.

Default storage layout (local files, no Keychain):
  ~/.drive-accounts/index.json                       — account list (id, name, email) — not sensitive
  ~/.drive-accounts/.token_cache.json                — token cache (chmod 600, shared with Uplift)
  ~/.pushdown/accounts/<account_id>/token.json       — OAuth token JSON (chmod 600, Pushdown-only fallback)
  ~/.pushdown/accounts/<account_id>/credentials.json — OAuth client credentials (chmod 600, Pushdown-only fallback)

Optional Keychain backend (set PUSHDOWN_USE_KEYCHAIN=1):
  macOS Keychain "kootenay-drive-accounts"  key=account_id  — credentials.json content (same as Uplift)
  macOS Keychain "kootenay-drive-tokens"    key=account_id  — OAuth token JSON (same as Uplift)

By default Pushdown does NOT touch the macOS Keychain. Unsigned / dev Python
apps receive error -25244 from the Security framework, which previously surfaced
as a fatal dialog. Tokens are read from the shared disk cache (written by Uplift)
or from Pushdown-specific fallback files. All token files are chmod 600 and
written atomically; treat them like passwords — never commit or share them.
"""

import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path

_log = logging.getLogger(__name__)

import keyring
import requests as _requests
from google.auth.transport.requests import Request, AuthorizedSession as _AuthorizedSession
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build


# ── requests-based HTTP adapter (replaces httplib2 + OpenSSL) ─────────────────
# Mirrors drive.py. httplib2's OpenSSL buffer handling trips macOS 26's xzone
# allocator; routing all Drive API traffic through requests/urllib3 avoids it.
class _FakeResponse(dict):
    fromcache = False
    version = 11
    previous = None

    def __init__(self, r: "_requests.Response") -> None:
        super().__init__({k.lower(): v for k, v in r.headers.items()})
        self.status = r.status_code
        self.reason = r.reason


_HTTP_TIMEOUT = 30  # seconds for all Drive API calls


class _RequestsHttp:
    def __init__(self, creds: Credentials) -> None:
        self._session = _AuthorizedSession(creds)

    def request(self, uri, method="GET", body=None, headers=None,
                redirections=10, connection_type=None):
        resp = self._session.request(method=method, url=uri, data=body,
                                     headers=headers or {},
                                     allow_redirects=(redirections > 0),
                                     timeout=_HTTP_TIMEOUT)
        return _FakeResponse(resp), resp.content

    def close(self) -> None:
        self._session.close()


def _build_service(creds: Credentials):
    return build("drive", "v3", http=_RequestsHttp(creds))


# Shared with Uplift — same paths so accounts are visible in both apps.
ACCOUNTS_DIR = Path.home() / ".drive-accounts"
INDEX_PATH = ACCOUNTS_DIR / "index.json"

# Pushdown-specific fallback files (used when Keychain is unavailable).
# Uplift doesn't write here; this is Pushdown's private token store.
FALLBACK_DIR = Path.home() / ".pushdown" / "accounts"

# Full drive scope: required so the quota-copy fallback (files.copy into the
# user's own Drive) works. Downloading link-shared files you don't own also
# needs more than drive.file. See README "Scopes" for the full rationale.
SCOPES = ["https://www.googleapis.com/auth/drive"]

# Same Keychain service names as Uplift — tokens are fully shared when Keychain is enabled.
KEYRING_SERVICE = "kootenay-drive-accounts"    # credentials.json
TOKEN_KEYRING_SERVICE = "kootenay-drive-tokens"  # OAuth token JSON

# Shared disk cache — Uplift writes here too, so Pushdown can read Uplift tokens without Keychain.
DISK_CACHE_PATH = ACCOUNTS_DIR / ".token_cache.json"
DISK_CACHE_MAX_AGE = 7 * 24 * 3600  # re-read Keychain after 7 days

# In-memory token JSON cache — avoids repeated Keychain reads within a session.
_token_cache: dict[str, str] = {}
_token_cache_lock = threading.Lock()


# ── Storage helpers ───────────────────────────────────────────────────────────

def _ensure() -> None:
    ACCOUNTS_DIR.mkdir(exist_ok=True)
    os.chmod(ACCOUNTS_DIR, 0o700)


def list_accounts() -> list:
    """Return [{id, name, email}] for all saved accounts."""
    _ensure()
    if not INDEX_PATH.exists():
        return []
    try:
        return json.loads(INDEX_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return []


def _save_index(accounts: list) -> None:
    INDEX_PATH.write_text(json.dumps(accounts, indent=2))


def token_path(account_id: str) -> Path:
    """Legacy disk path — only used for migration detection."""
    return ACCOUNTS_DIR / f"token_{account_id}.json"


def has_token(account_id: str) -> bool:
    """Return True if a token exists for this account."""
    with _token_cache_lock:
        if account_id in _token_cache:
            return True
    disk = _read_disk_cache()
    if account_id in disk:
        return True
    if _keychain_enabled():
        try:
            if keyring.get_password(TOKEN_KEYRING_SERVICE, account_id):
                return True
        except Exception:
            pass
    return _fallback_token_path(account_id).exists() or token_path(account_id).exists()


def get_account(account_id: str) -> dict | None:
    """Return the account dict for account_id, or None if not found."""
    for a in list_accounts():
        if a["id"] == account_id:
            return a
    return None


# ── Disk token cache (chmod 600, refreshed from Keychain weekly) ──────────────

def _read_disk_cache() -> dict:
    try:
        return json.loads(DISK_CACHE_PATH.read_text())
    except Exception:
        return {}


def _write_disk_cache(cache: dict) -> None:
    try:
        _ensure()
        DISK_CACHE_PATH.write_text(json.dumps(cache))
        os.chmod(DISK_CACHE_PATH, 0o600)
    except Exception:
        pass


# ── Token Keychain helpers ────────────────────────────────────────────────────

def _save_token(account_id: str, creds: Credentials) -> None:
    """Persist OAuth token to Keychain (with file fallback), in-memory cache, and disk cache."""
    token_json = creds.to_json()
    _keyring_set(TOKEN_KEYRING_SERVICE, account_id, token_json,
                 _fallback_token_path(account_id))
    with _token_cache_lock:
        _token_cache[account_id] = token_json
    disk = _read_disk_cache()
    disk[account_id] = {"token_json": token_json, "cached_at": time.time()}
    _write_disk_cache(disk)


def _load_token(account_id: str) -> Credentials | None:
    """Load OAuth token: in-memory -> disk cache -> Keychain/fallback (at most once per week)."""
    with _token_cache_lock:
        token_json = _token_cache.get(account_id)
    if token_json:
        return Credentials.from_authorized_user_info(json.loads(token_json), SCOPES)

    disk = _read_disk_cache()
    entry = disk.get(account_id)
    if entry and time.time() - entry.get("cached_at", 0) < DISK_CACHE_MAX_AGE:
        token_json = entry["token_json"]
        with _token_cache_lock:
            _token_cache[account_id] = token_json
        return Credentials.from_authorized_user_info(json.loads(token_json), SCOPES)

    token_json = _keyring_get(TOKEN_KEYRING_SERVICE, account_id,
                              _fallback_token_path(account_id))
    if not token_json:
        # Legacy migration: old flat token file.
        tp = token_path(account_id)
        if tp.exists():
            token_json = tp.read_text()
            _keyring_set(TOKEN_KEYRING_SERVICE, account_id, token_json,
                         _fallback_token_path(account_id))
            tp.unlink()
        else:
            return None

    with _token_cache_lock:
        _token_cache[account_id] = token_json
    disk[account_id] = {"token_json": token_json, "cached_at": time.time()}
    _write_disk_cache(disk)

    return Credentials.from_authorized_user_info(json.loads(token_json), SCOPES)


def _evict_token_cache(account_id: str) -> None:
    with _token_cache_lock:
        _token_cache.pop(account_id, None)
    disk = _read_disk_cache()
    disk.pop(account_id, None)
    _write_disk_cache(disk)


# ── Keychain fallback file helpers ────────────────────────────────────────────

def _fallback_token_path(account_id: str) -> Path:
    return FALLBACK_DIR / account_id / "token.json"


def _fallback_creds_path(account_id: str) -> Path:
    return FALLBACK_DIR / account_id / "credentials.json"


def _atomic_secret_write(path: Path, content: str) -> None:
    """Write content to path atomically with chmod 600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(content)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _keychain_enabled() -> bool:
    """Return True only when the user explicitly opts in via env var."""
    return os.environ.get("PUSHDOWN_USE_KEYCHAIN", "").lower() in {"1", "true", "yes"}


def _keyring_set(service: str, key: str, value: str, fallback_path: Path) -> None:
    """Write to Keychain if opted in; otherwise write directly to fallback_path."""
    if _keychain_enabled():
        try:
            keyring.set_password(service, key, value)
            return
        except Exception as exc:
            _log.warning(
                "Keychain unavailable (%s), using local credential file: %s",
                exc, fallback_path,
            )
    _atomic_secret_write(fallback_path, value)


def _keyring_get(service: str, key: str, fallback_path: Path) -> str | None:
    """Read from Keychain if opted in; otherwise read directly from fallback_path."""
    if _keychain_enabled():
        try:
            value = keyring.get_password(service, key)
            if value:
                return value
        except Exception as exc:
            _log.warning(
                "Keychain read failed (%s), trying local credential file: %s",
                exc, fallback_path,
            )
    if fallback_path.exists():
        try:
            return fallback_path.read_text()
        except Exception:
            pass
    return None


def _keyring_delete(service: str, key: str, fallback_path: Path) -> None:
    """Remove Keychain entry (if opted in) and fallback file; silently ignore missing."""
    if _keychain_enabled():
        try:
            keyring.delete_password(service, key)
        except Exception:
            pass
    try:
        fallback_path.unlink(missing_ok=True)
        # Remove the per-account dir if now empty.
        if fallback_path.parent.exists() and not any(fallback_path.parent.iterdir()):
            fallback_path.parent.rmdir()
    except Exception:
        pass


# ── Account management ────────────────────────────────────────────────────────

def add_account(source_credentials_path, display_name: str = "") -> dict:
    """Run OAuth flow, save token to Keychain, return account dict."""
    _ensure()
    flow = InstalledAppFlow.from_client_secrets_file(
        str(source_credentials_path), SCOPES
    )
    creds = flow.run_local_server(port=0, timeout_seconds=120)

    svc = _build_service(creds)
    email = (
        svc.about().get(fields="user").execute()
        .get("user", {}).get("emailAddress", "")
    )

    account_id = uuid.uuid4().hex[:8]
    _save_token(account_id, creds)
    creds_text = Path(source_credentials_path).read_text()
    _keyring_set(KEYRING_SERVICE, account_id, creds_text,
                 _fallback_creds_path(account_id))

    existing = list_accounts()
    acct = {
        "id": account_id,
        "name": display_name or email or f"Account {len(existing) + 1}",
        "email": email,
    }
    existing.append(acct)
    _save_index(existing)
    return acct


def remove_account(account_id: str) -> None:
    """Delete an account and all its Keychain/fallback entries."""
    _save_index([a for a in list_accounts() if a["id"] != account_id])
    _evict_token_cache(account_id)
    _keyring_delete(TOKEN_KEYRING_SERVICE, account_id, _fallback_token_path(account_id))
    _keyring_delete(KEYRING_SERVICE, account_id, _fallback_creds_path(account_id))
    token_path(account_id).unlink(missing_ok=True)


def rename_account(account_id: str, new_name: str) -> None:
    accounts = list_accounts()
    for a in accounts:
        if a["id"] == account_id:
            a["name"] = new_name
    _save_index(accounts)


# ── Drive service builders ────────────────────────────────────────────────────

class _TimeoutSession(_requests.Session):
    def request(self, *args, **kwargs):
        kwargs.setdefault("timeout", _HTTP_TIMEOUT)
        return super().request(*args, **kwargs)


def _refresh_creds(creds: Credentials, account_id: str) -> None:
    """Refresh expired credentials and persist the updated token."""
    if not creds.valid and creds.expired and creds.refresh_token:
        creds.refresh(Request(session=_TimeoutSession()))
        _save_token(account_id, creds)


def get_service(account_id: str):
    """Return an authenticated Drive service for a saved account."""
    creds = _load_token(account_id)
    if creds is None:
        raise RuntimeError(f"No saved token for account {account_id}")
    _refresh_creds(creds, account_id)
    return _build_service(creds)


def build_thread_service(account_id: str):
    """Return a NEW Drive service for a saved account (own requests session).

    Each download worker thread MUST call this — AuthorizedSession is not safe
    to share across threads.
    """
    creds = _load_token(account_id)
    if creds is None:
        raise RuntimeError(f"No saved token for account {account_id}")
    _refresh_creds(creds, account_id)
    return _build_service(creds)


def get_credentials(account_id: str) -> Credentials | None:
    """Return live (refreshed) Credentials for raw requests/AuthorizedSession use."""
    creds = _load_token(account_id)
    if creds is None:
        return None
    _refresh_creds(creds, account_id)
    return creds
