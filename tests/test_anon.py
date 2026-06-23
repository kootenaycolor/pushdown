"""Tests for anonymous download mode (no OAuth / no real network calls).

All network I/O is mocked. No real ~/.pushdown or ~/.drive-accounts paths are
touched — config paths are redirected to tmp_path via monkeypatch.
"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import drive as drivelib
from links import parse_drive_link, KIND_FOLDER


# ── Response factory ──────────────────────────────────────────────────────────────

def _mock_resp(status=200,
               content_type="application/octet-stream",
               content_disposition="",
               content_length=None,
               body=b"hello world"):
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {
        "Content-Type": content_type,
        "Content-Disposition": content_disposition,
    }
    if content_length is not None:
        resp.headers["Content-Length"] = str(content_length)
    resp.iter_content = lambda chunk_size: iter([body] if body else [])
    resp.text = body.decode("utf-8", errors="replace") if body else ""
    return resp


# ── URL construction ──────────────────────────────────────────────────────────────

def test_anon_url_uses_usercontent_host_with_confirm_t(tmp_path):
    """download_anonymous must GET the usercontent host with confirm=t."""
    captured = {}

    def fake_get(url, **kwargs):
        captured["url"] = url
        captured["params"] = kwargs.get("params", {})
        return _mock_resp(body=b"data", content_length=4)

    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get = fake_get
        cls.return_value = s
        drivelib.download_anonymous("FILEID123", str(tmp_path / "f.part"))

    assert captured["url"] == drivelib.ANON_DOWNLOAD_URL
    assert captured["params"]["confirm"] == "t"
    assert captured["params"]["id"] == "FILEID123"
    assert captured["params"]["export"] == "download"


def test_anon_url_includes_resourcekey_in_params_and_header(tmp_path):
    """resourcekey must appear in both query params and X-Goog-Drive-Resource-Keys."""
    captured = {}

    def fake_get(url, **kwargs):
        captured["params"] = kwargs.get("params", {})
        captured["headers"] = kwargs.get("headers", {})
        return _mock_resp(body=b"x", content_length=1)

    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get = fake_get
        cls.return_value = s
        drivelib.download_anonymous("MYID", str(tmp_path / "f.part"),
                                    resource_key="rk42")

    assert captured["params"].get("resourcekey") == "rk42"
    rk_header = captured["headers"].get("X-Goog-Drive-Resource-Keys", "")
    assert "MYID/rk42" in rk_header


# ── text/html and 403 responses are blocked ────────────────────────────────────────

def test_html_response_raises_anon_blocked(tmp_path):
    """text/html Content-Type means an error page; must raise AnonDownloadBlocked."""
    resp = _mock_resp(status=200, content_type="text/html; charset=utf-8",
                      body=b"<html>Sign in to Google</html>")

    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get.return_value = resp
        cls.return_value = s
        with pytest.raises(drivelib.AnonDownloadBlocked):
            drivelib.download_anonymous("FILEID", str(tmp_path / "f.part"))

    assert not (tmp_path / "f.part").exists(), "must not create partial on failure"


def test_403_raises_anon_blocked(tmp_path):
    """HTTP 403 must raise AnonDownloadBlocked."""
    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get.return_value = _mock_resp(status=403)
        cls.return_value = s
        with pytest.raises(drivelib.AnonDownloadBlocked):
            drivelib.download_anonymous("FILEID", str(tmp_path / "f.part"))


# ── Content-Disposition filename parsing ──────────────────────────────────────────

@pytest.mark.parametrize("header,expected", [
    ('attachment; filename="my_file.pdf"', "my_file.pdf"),
    ("attachment; filename=plain.txt", "plain.txt"),
    ("attachment; filename*=UTF-8''my%20file.pdf", "my file.pdf"),
    ("attachment; filename*=''encoded%20name.zip", "encoded name.zip"),
    ("", None),
    ("attachment; no-filename-here", None),
])
def test_parse_content_disposition(header, expected):
    assert drivelib.parse_content_disposition(header) == expected


def test_fallback_name_used_when_content_disposition_absent(tmp_path):
    """No Content-Disposition → download still succeeds; caller uses fallback name."""
    body = b"file content here"
    resp = _mock_resp(body=body, content_length=len(body), content_disposition="")

    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get.return_value = resp
        cls.return_value = s
        partial = str(tmp_path / "fallback.part")
        written = drivelib.download_anonymous("FILEID", partial)

    assert written == len(body)
    assert Path(partial).read_bytes() == body


# ── Folder link rejected before any network call ──────────────────────────────────

def test_folder_link_parses_as_kind_folder():
    """parse_drive_link must identify folder URLs so the UI can reject them early."""
    url = "https://drive.google.com/drive/folders/1abc2defGHIJKLMNopqrstuvwx"
    parsed = parse_drive_link(url)
    assert parsed is not None
    assert parsed.kind == KIND_FOLDER


def test_file_link_does_not_parse_as_folder():
    url = "https://drive.google.com/file/d/1abc2defGHIJKLMNopqrstuvwx/view"
    parsed = parse_drive_link(url)
    assert parsed is not None
    assert parsed.kind != KIND_FOLDER


# ── 200 on Range request → clean restart; 206 → append ───────────────────────────

def test_200_on_range_restarts_from_zero(tmp_path):
    """Server returning 200 when we sent Range must overwrite, not append."""
    partial = tmp_path / "file.part"
    partial.write_bytes(b"stale partial data")  # 18 bytes pre-existing

    full_body = b"complete fresh content"
    resp = _mock_resp(status=200, body=full_body, content_length=len(full_body))

    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get.return_value = resp
        cls.return_value = s
        written = drivelib.download_anonymous("ID", str(partial))

    assert written == len(full_body)
    assert partial.read_bytes() == full_body, "stale bytes must be overwritten"


def test_206_on_range_appends_to_partial(tmp_path):
    """Server returning 206 → genuine resume; bytes are appended."""
    partial = tmp_path / "file.part"
    partial.write_bytes(b"already")   # 7 bytes

    tail = b" downloaded"
    resp = _mock_resp(status=206, body=tail, content_length=len(tail))

    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get.return_value = resp
        cls.return_value = s
        written = drivelib.download_anonymous("ID", str(partial))

    assert written == len(b"already") + len(tail)
    assert partial.read_bytes() == b"already downloaded"


# ── Bandwidth limiting ────────────────────────────────────────────────────────────

def test_bandwidth_bucket_consume_called_per_chunk(tmp_path):
    """TokenBucket.consume must be called for every chunk received."""
    body = b"A" * 3000
    resp = _mock_resp(body=body, content_length=len(body))

    consumed = []
    bucket = MagicMock()
    bucket.consume = lambda n, stop_event=None: consumed.append(n)

    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get.return_value = resp
        cls.return_value = s
        drivelib.download_anonymous("ID", str(tmp_path / "f.part"), bucket=bucket)

    assert consumed, "bucket.consume must be called at least once"
    assert sum(consumed) == len(body)


# ── Chunked streaming (never loads full body into memory) ─────────────────────────

def test_uses_iter_content_not_content_attr(tmp_path):
    """download_anonymous must stream via iter_content, never .content."""
    chunks = [b"chunk1", b"chunk2", b"chunk3"]
    iter_calls = []

    def fake_iter(chunk_size):
        iter_calls.append(chunk_size)
        return iter(chunks)

    resp = _mock_resp(body=b"".join(chunks))
    resp.iter_content = fake_iter

    with patch("requests.Session") as cls:
        s = MagicMock()
        s.get.return_value = resp
        cls.return_value = s
        partial = str(tmp_path / "f.part")
        written = drivelib.download_anonymous("ID", partial)

    assert iter_calls, "iter_content must be called"
    assert written == sum(len(c) for c in chunks)
    assert Path(partial).read_bytes() == b"".join(chunks)


# ── Config: anonymous_mode_enabled ────────────────────────────────────────────────

def test_anonymous_mode_default_is_false():
    assert config.DEFAULTS.get("anonymous_mode_enabled") is False


def test_anonymous_mode_persists_through_save_load(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "cfg.json")

    cfg = config.load()
    assert cfg["anonymous_mode_enabled"] is False

    cfg["anonymous_mode_enabled"] = True
    config.save(cfg)

    reloaded = config.load()
    assert reloaded["anonymous_mode_enabled"] is True


def test_anonymous_mode_false_persists(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "cfg.json")
    cfg = config.load()
    cfg["anonymous_mode_enabled"] = False
    config.save(cfg)
    assert config.load()["anonymous_mode_enabled"] is False
