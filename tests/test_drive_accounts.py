"""Tests for drive_accounts.py credential storage.

All paths are redirected to tmp_path — no real ~/.downpush is ever touched.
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
    # Ensure Keychain is off by default in tests.
    monkeypatch.delenv("DOWNPUSH_USE_KEYCHAIN", raising=False)
    # Clear in-memory token cache between tests.
    with da._token_cache_lock:
        da._token_cache.clear()


def _fake_creds(token_json: str):
    class _Creds:
        def to_json(self):
            return token_json
    return _Creds()


# ── _keychain_enabled ─────────────────────────────────────────────────────────

def test_keychain_disabled_by_default(monkeypatch):
    monkeypatch.delenv("DOWNPUSH_USE_KEYCHAIN", raising=False)
    assert da._keychain_enabled() is False


@pytest.mark.parametrize("val", ["1", "true", "yes", "TRUE", "YES"])
def test_keychain_enabled_by_env(monkeypatch, val):
    monkeypatch.setenv("DOWNPUSH_USE_KEYCHAIN", val)
    assert da._keychain_enabled() is True


# ── _keyring_set: default (no Keychain) ───────────────────────────────────────

def test_keyring_set_default_writes_file_not_keychain(tmp_path, monkeypatch):
    keychain_calls = []
    monkeypatch.setattr(da.keyring, "set_password",
                        lambda *a: keychain_calls.append(a))
    fallback = tmp_path / "fallback" / "acct1" / "token.json"
    da._keyring_set("svc", "acct1", "secret", fallback)
    assert keychain_calls == [], "keyring.set_password must not be called by default"
    assert fallback.exists()
    assert fallback.read_text() == "secret"
    assert oct(fallback.stat().st_mode & 0o777) == oct(0o600)


# ── _keyring_set: opt-in Keychain ─────────────────────────────────────────────

def test_keyring_set_keychain_called_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNPUSH_USE_KEYCHAIN", "1")
    saved = {}
    monkeypatch.setattr(da.keyring, "set_password",
                        lambda svc, key, val: saved.__setitem__((svc, key), val))
    fallback = tmp_path / "never.json"
    da._keyring_set("svc", "k", "secret", fallback)
    assert saved[("svc", "k")] == "secret"
    assert not fallback.exists()


def test_keyring_set_keychain_error_falls_back_to_file(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNPUSH_USE_KEYCHAIN", "1")
    monkeypatch.setattr(da.keyring, "set_password",
                        lambda *a: (_ for _ in ()).throw(OSError("(-25244)")))
    fallback = tmp_path / "fallback" / "acct1" / "token.json"
    da._keyring_set("svc", "acct1", "secret", fallback)
    assert fallback.exists()
    assert fallback.read_text() == "secret"


# ── _keyring_get: default (no Keychain) ───────────────────────────────────────

def test_keyring_get_default_reads_file_not_keychain(tmp_path, monkeypatch):
    keychain_calls = []
    monkeypatch.setattr(da.keyring, "get_password",
                        lambda *a: keychain_calls.append(a) or "SHOULD_NOT_APPEAR")
    fallback = tmp_path / "token.json"
    fallback.write_text("from-file")
    result = da._keyring_get("svc", "k", fallback)
    assert keychain_calls == [], "keyring.get_password must not be called by default"
    assert result == "from-file"


def test_keyring_get_default_returns_none_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(da.keyring, "get_password", lambda *a: "SHOULD_NOT_APPEAR")
    fallback = tmp_path / "nonexistent.json"
    assert da._keyring_get("svc", "k", fallback) is None


# ── _keyring_get: opt-in Keychain ─────────────────────────────────────────────

def test_keyring_get_keychain_returns_value_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNPUSH_USE_KEYCHAIN", "1")
    monkeypatch.setattr(da.keyring, "get_password", lambda svc, key: "from-keychain")
    fallback = tmp_path / "never.json"
    assert da._keyring_get("svc", "k", fallback) == "from-keychain"
    assert not fallback.exists()


def test_keyring_get_keychain_error_reads_file_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNPUSH_USE_KEYCHAIN", "1")
    monkeypatch.setattr(da.keyring, "get_password",
                        lambda *a: (_ for _ in ()).throw(OSError("Keychain error")))
    fallback = tmp_path / "token.json"
    fallback.write_text("from-file-fallback")
    assert da._keyring_get("svc", "k", fallback) == "from-file-fallback"


# ── _keyring_delete ───────────────────────────────────────────────────────────

def test_keyring_delete_default_removes_file_not_keychain(tmp_path, monkeypatch):
    keychain_calls = []
    monkeypatch.setattr(da.keyring, "delete_password",
                        lambda *a: keychain_calls.append(a))
    fallback = tmp_path / "fallback" / "acctX" / "token.json"
    da._atomic_secret_write(fallback, "secret")
    da._keyring_delete("svc", "acctX", fallback)
    assert keychain_calls == []
    assert not fallback.exists()


def test_keyring_delete_keychain_called_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("DOWNPUSH_USE_KEYCHAIN", "1")
    deleted = []
    monkeypatch.setattr(da.keyring, "delete_password",
                        lambda svc, key: deleted.append((svc, key)))
    fallback = tmp_path / "token.json"
    fallback.write_text("x")
    da._keyring_delete("svc", "k", fallback)
    assert ("svc", "k") in deleted
    assert not fallback.exists()


# ── remove_account cleans fallback files ──────────────────────────────────────

def test_remove_account_deletes_fallback_files(tmp_path, monkeypatch):
    monkeypatch.setattr(da.keyring, "set_password", lambda *a, **k: None)
    monkeypatch.setattr(da.keyring, "delete_password", lambda *a: None)

    token_fb = da._fallback_token_path("acctX")
    creds_fb = da._fallback_creds_path("acctX")
    da._atomic_secret_write(token_fb, '{"token": "t"}')
    da._atomic_secret_write(creds_fb, '{"installed": {}}')

    da._ensure()
    da._save_index([{"id": "acctX", "name": "Test", "email": "t@t.com"}])
    da.remove_account("acctX")

    assert not token_fb.exists()
    assert not creds_fb.exists()


# ── _save_token uses file by default ──────────────────────────────────────────

def test_save_token_writes_fallback_file_by_default(tmp_path, monkeypatch):
    keychain_calls = []
    monkeypatch.setattr(da.keyring, "set_password",
                        lambda *a: keychain_calls.append(a))
    token_data = json.dumps({"token": "abc", "refresh_token": "r",
                              "client_id": "c", "client_secret": "s",
                              "token_uri": "u", "scopes": []})
    da._save_token("acct1", _fake_creds(token_data))

    assert keychain_calls == []
    fallback = da._fallback_token_path("acct1")
    assert fallback.exists()
    assert fallback.read_text() == token_data
    assert oct(fallback.stat().st_mode & 0o777) == oct(0o600)
