"""Tests for drive_accounts.py Keychain fallback logic.

No real ~/.downpush path is ever touched — all paths are redirected to tmp_path
via monkeypatching of the module-level constants.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402
import drive_accounts as da  # noqa: E402


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """Redirect every path constant and the in-memory cache to tmp_path."""
    monkeypatch.setattr(da, "ACCOUNTS_DIR", tmp_path / "accounts-dir")
    monkeypatch.setattr(da, "INDEX_PATH", tmp_path / "accounts-dir" / "index.json")
    monkeypatch.setattr(da, "DISK_CACHE_PATH", tmp_path / "accounts-dir" / ".token_cache.json")
    monkeypatch.setattr(da, "FALLBACK_DIR", tmp_path / "fallback")
    # Clear in-memory token cache between tests.
    with da._token_cache_lock:
        da._token_cache.clear()


def _fake_creds(token_json: str):
    """Minimal fake Credentials object whose to_json() returns token_json."""
    class _Creds:
        def to_json(self):
            return token_json
    return _Creds()


# ── _keyring_set ──────────────────────────────────────────────────────────────

def test_keyring_set_success(tmp_path, monkeypatch):
    saved = {}
    monkeypatch.setattr(da.keyring, "set_password",
                        lambda svc, key, val: saved.__setitem__((svc, key), val))
    fallback = tmp_path / "fallback" / "token.json"
    da._keyring_set("svc", "k", "secret", fallback)
    assert saved[("svc", "k")] == "secret"
    assert not fallback.exists()


def test_keyring_set_falls_back_to_file_on_error(tmp_path, monkeypatch):
    def _fail(*a, **k):
        raise OSError("(-25244, 'Unknown Error')")
    monkeypatch.setattr(da.keyring, "set_password", _fail)
    fallback = tmp_path / "fallback" / "acct1" / "token.json"
    da._keyring_set("svc", "acct1", "secret", fallback)
    assert fallback.exists()
    assert fallback.read_text() == "secret"
    assert oct(fallback.stat().st_mode & 0o777) == oct(0o600)


# ── _keyring_get ──────────────────────────────────────────────────────────────

def test_keyring_get_returns_keychain_value(tmp_path, monkeypatch):
    monkeypatch.setattr(da.keyring, "get_password", lambda svc, key: "from-keychain")
    fallback = tmp_path / "never.json"
    result = da._keyring_get("svc", "k", fallback)
    assert result == "from-keychain"
    assert not fallback.exists()


def test_keyring_get_falls_back_to_file_on_error(tmp_path, monkeypatch):
    def _fail(*a, **k):
        raise OSError("Keychain error")
    monkeypatch.setattr(da.keyring, "get_password", _fail)
    fallback = tmp_path / "token.json"
    fallback.write_text("from-file")
    result = da._keyring_get("svc", "k", fallback)
    assert result == "from-file"


def test_keyring_get_falls_back_to_file_when_keychain_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(da.keyring, "get_password", lambda svc, key: None)
    fallback = tmp_path / "token.json"
    fallback.write_text("from-file-fallback")
    result = da._keyring_get("svc", "k", fallback)
    assert result == "from-file-fallback"


def test_keyring_get_returns_none_when_both_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(da.keyring, "get_password", lambda svc, key: None)
    fallback = tmp_path / "nonexistent.json"
    assert da._keyring_get("svc", "k", fallback) is None


# ── _save_token / _load_token via Keychain fallback ───────────────────────────

def test_save_token_uses_fallback_when_keychain_fails(tmp_path, monkeypatch):
    def _fail(*a, **k):
        raise OSError("(-25244, 'Unknown Error')")
    monkeypatch.setattr(da.keyring, "set_password", _fail)
    monkeypatch.setattr(da.keyring, "get_password", lambda *a: None)

    token_data = json.dumps({"token": "abc", "refresh_token": "r", "client_id": "c",
                              "client_secret": "s", "token_uri": "u", "scopes": []})
    da._save_token("acct1", _fake_creds(token_data))

    fallback = da._fallback_token_path("acct1")
    assert fallback.exists()
    assert fallback.read_text() == token_data
    assert oct(fallback.stat().st_mode & 0o777) == oct(0o600)


def test_load_token_reads_fallback_file(tmp_path, monkeypatch):
    """_load_token reads from fallback file when Keychain is empty."""
    monkeypatch.setattr(da.keyring, "get_password", lambda *a: None)
    monkeypatch.setattr(da.keyring, "set_password", lambda *a, **k: None)

    token_data = {"token": "t", "refresh_token": "r", "client_id": "c",
                  "client_secret": "s", "token_uri": "https://oauth2.googleapis.com/token",
                  "scopes": ["https://www.googleapis.com/auth/drive"]}
    fallback = da._fallback_token_path("acct2")
    da._atomic_secret_write(fallback, json.dumps(token_data))

    from google.oauth2.credentials import Credentials
    monkeypatch.setattr(Credentials, "from_authorized_user_info",
                        lambda info, scopes: info)  # return raw dict for assertion

    result = da._load_token("acct2")
    assert result is not None


# ── remove_account cleans fallback files ──────────────────────────────────────

def test_remove_account_deletes_fallback_files(tmp_path, monkeypatch):
    deleted_keys = []
    monkeypatch.setattr(da.keyring, "delete_password",
                        lambda svc, key: deleted_keys.append((svc, key)))
    monkeypatch.setattr(da.keyring, "set_password", lambda *a, **k: None)

    # Write fallback files for account "acctX".
    token_fb = da._fallback_token_path("acctX")
    creds_fb = da._fallback_creds_path("acctX")
    da._atomic_secret_write(token_fb, '{"token": "t"}')
    da._atomic_secret_write(creds_fb, '{"installed": {}}')
    assert token_fb.exists()
    assert creds_fb.exists()

    # Stub the index so remove_account doesn't crash.
    da._ensure()
    da._save_index([{"id": "acctX", "name": "Test", "email": "t@t.com"}])

    da.remove_account("acctX")

    assert not token_fb.exists()
    assert not creds_fb.exists()
