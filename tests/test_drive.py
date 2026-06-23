"""Unit tests for drive.py — planner, collision de-dup, resume offset, verify,
token bucket, 403 classification, and the streaming download (mocked transport)."""

import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import drive  # noqa: E402
from drive import (  # noqa: E402
    AbuseAcknowledgeRequired, DownloadDisabled, FileTask, QuotaExceeded,
    StopRequested, TokenBucket, compute_resume_offset, dedupe_local_name,
    plan_folder_tree, sanitize_filename, stream_download, verify_file,
)

FOLDER = drive.FOLDER_MIME


# ── dedupe_local_name ────────────────────────────────────────────────────────

def test_dedupe_unique_passthrough():
    used = set()
    assert dedupe_local_name("a.txt", used) == "a.txt"


def test_dedupe_collision_with_extension():
    used = set()
    assert dedupe_local_name("a.txt", used) == "a.txt"
    assert dedupe_local_name("a.txt", used) == "a (1).txt"
    assert dedupe_local_name("a.txt", used) == "a (2).txt"


def test_dedupe_collision_no_extension():
    used = set()
    assert dedupe_local_name("README", used) == "README"
    assert dedupe_local_name("README", used) == "README (1)"


def test_dedupe_case_insensitive():
    used = set()
    assert dedupe_local_name("Photo.JPG", used) == "Photo.JPG"
    # Different case but same name on macOS/Windows → de-duped.
    assert dedupe_local_name("photo.jpg", used) == "photo (1).jpg"


def test_dedupe_empty_name():
    used = set()
    assert dedupe_local_name("", used) == "untitled"


# ── sanitize_filename ────────────────────────────────────────────────────────

def test_sanitize_slash():
    assert sanitize_filename("a/b.txt") == "a-b.txt"


def test_sanitize_backslash_and_colon():
    assert sanitize_filename("a\\b:c") == "a-b-c"


def test_sanitize_control_chars():
    assert sanitize_filename("a\x00b\x01c") == "a-b-c"


def test_sanitize_dotdot():
    assert sanitize_filename("..") == "untitled"
    assert sanitize_filename(".") == "untitled"


def test_sanitize_trailing_dots_spaces():
    assert sanitize_filename("name.  ") == "name"


def test_sanitize_normal_passthrough():
    assert sanitize_filename("Holiday 2024.mov") == "Holiday 2024.mov"


def test_dedupe_sanitizes():
    used = set()
    assert dedupe_local_name("a/b.txt", used) == "a-b.txt"


def test_plan_sanitizes_unsafe_names():
    root = _mk("root", "Top/Secret", FOLDER)
    tree = {"root": [_mk("f1", "../evil.sh"), _mk("f2", "ok/name.bin")]}
    res = plan_folder_tree(root, lambda fid, rk: tree.get(fid, []))
    # Root folder name sanitized; no path escapes.
    for t in res.file_tasks:
        assert ".." not in t.rel_path.split("/")
        assert t.rel_path.startswith("Top-Secret/")


# ── compute_resume_offset ────────────────────────────────────────────────────

def test_offset_fresh():
    assert compute_resume_offset(0, 1000) == (0, False)


def test_offset_partial():
    assert compute_resume_offset(400, 1000) == (400, False)


def test_offset_complete():
    assert compute_resume_offset(1000, 1000) == (1000, True)


def test_offset_overshoot_treated_complete():
    assert compute_resume_offset(1200, 1000) == (1000, True)


def test_offset_unknown_size():
    assert compute_resume_offset(500, 0) == (500, False)


def test_offset_negative_disk():
    assert compute_resume_offset(-5, 1000) == (0, False)


# ── plan_folder_tree ─────────────────────────────────────────────────────────

def _mk(fid, name, mime="application/octet-stream", size=10, **kw):
    d = {"id": fid, "name": name, "mimeType": mime, "size": str(size)}
    d.update(kw)
    return d


def test_plan_flat_folder():
    root = _mk("root", "MyFolder", FOLDER)
    tree = {
        "root": [_mk("f1", "a.bin", size=100), _mk("f2", "b.bin", size=200)],
    }
    res = plan_folder_tree(root, lambda fid, rk: tree.get(fid, []))
    assert res.n_files == 2
    assert res.total_size == 300
    paths = sorted(t.rel_path for t in res.file_tasks)
    assert paths == ["MyFolder/a.bin", "MyFolder/b.bin"]
    assert "MyFolder" in res.dir_paths


def test_plan_nested_structure():
    root = _mk("root", "Top", FOLDER)
    tree = {
        "root": [_mk("sub", "Sub", FOLDER), _mk("f1", "top.bin", size=5)],
        "sub": [_mk("f2", "deep.bin", size=7)],
    }
    res = plan_folder_tree(root, lambda fid, rk: tree.get(fid, []))
    paths = sorted(t.rel_path for t in res.file_tasks)
    assert paths == ["Top/Sub/deep.bin", "Top/top.bin"]
    assert "Top/Sub" in res.dir_paths
    assert res.total_size == 12


def test_plan_collision_within_folder():
    root = _mk("root", "Dupes", FOLDER)
    tree = {"root": [_mk("f1", "x.txt"), _mk("f2", "x.txt")]}
    res = plan_folder_tree(root, lambda fid, rk: tree.get(fid, []))
    names = sorted(t.name for t in res.file_tasks)
    assert names == ["x (1).txt", "x.txt"]


def test_plan_skips_download_disabled():
    root = _mk("root", "F", FOLDER)
    blocked = _mk("f1", "secret.bin")
    blocked["capabilities"] = {"canDownload": False}
    tree = {"root": [blocked, _mk("f2", "ok.bin")]}
    res = plan_folder_tree(root, lambda fid, rk: tree.get(fid, []))
    assert res.n_files == 1
    assert res.file_tasks[0].name == "ok.bin"
    assert any("download disabled" in reason for _, reason in res.skipped)


def test_plan_skips_trashed():
    root = _mk("root", "F", FOLDER)
    trashed = _mk("f1", "old.bin", trashed=True)
    tree = {"root": [trashed, _mk("f2", "new.bin")]}
    res = plan_folder_tree(root, lambda fid, rk: tree.get(fid, []))
    assert res.n_files == 1


def test_plan_workspace_export():
    root = _mk("root", "Docs", FOLDER)
    doc = _mk("d1", "Report", "application/vnd.google-apps.document", size=0)
    tree = {"root": [doc]}
    res = plan_folder_tree(root, lambda fid, rk: tree.get(fid, []),
                           workspace_export=True)
    assert res.n_files == 1
    t = res.file_tasks[0]
    assert t.is_workspace_export is True
    assert t.name == "Report.docx"
    assert t.export_mime.endswith("wordprocessingml.document")


def test_plan_workspace_export_disabled():
    root = _mk("root", "Docs", FOLDER)
    doc = _mk("d1", "Report", "application/vnd.google-apps.document")
    res = plan_folder_tree(root, lambda fid, rk: {"root": [doc]}.get(fid, []),
                           workspace_export=False)
    assert res.n_files == 0
    assert any("export off" in reason for _, reason in res.skipped)


def test_plan_skips_shortcut_without_resolver():
    root = _mk("root", "F", FOLDER)
    sc = _mk("s1", "link", drive.SHORTCUT_MIME, shortcutDetails={"targetId": "t1"})
    res = plan_folder_tree(root, lambda fid, rk: {"root": [sc]}.get(fid, []))
    assert res.n_files == 0
    assert any("shortcut" in reason for _, reason in res.skipped)


def test_plan_resolves_shortcut_to_file():
    root = _mk("root", "F", FOLDER)
    sc = _mk("s1", "MyLink", drive.SHORTCUT_MIME,
             shortcutDetails={"targetId": "t1", "targetMimeType": "image/png"})
    target = _mk("t1", "real.png", "image/png", size=500)
    res = plan_folder_tree(root, lambda fid, rk: {"root": [sc]}.get(fid, []),
                           get_meta=lambda fid, rk: target)
    assert res.n_files == 1
    t = res.file_tasks[0]
    assert t.file_id == "t1"          # downloads the target's content
    assert t.name == "MyLink"         # under the shortcut's name
    assert t.size == 500


def test_plan_resolves_shortcut_to_folder():
    root = _mk("root", "F", FOLDER)
    sc = _mk("s1", "LinkedDir", drive.SHORTCUT_MIME,
             shortcutDetails={"targetId": "tfolder"})
    target_folder = _mk("tfolder", "Real", FOLDER)
    children = {"root": [sc], "tfolder": [_mk("f1", "inside.bin", size=20)]}
    res = plan_folder_tree(
        root, lambda fid, rk: children.get(fid, []),
        get_meta=lambda fid, rk: target_folder)
    assert res.n_files == 1
    assert res.file_tasks[0].rel_path == "F/LinkedDir/inside.bin"


def test_plan_shortcut_target_unreadable():
    root = _mk("root", "F", FOLDER)
    sc = _mk("s1", "BadLink", drive.SHORTCUT_MIME,
             shortcutDetails={"targetId": "gone"})

    def boom(fid, rk):
        raise RuntimeError("404")

    res = plan_folder_tree(root, lambda fid, rk: {"root": [sc]}.get(fid, []),
                           get_meta=boom)
    assert res.n_files == 0
    assert any("unreadable" in reason for _, reason in res.skipped)


def test_plan_passes_resource_key_to_lister():
    root = {"id": "root", "name": "F", "mimeType": FOLDER, "resourceKey": "RK0"}
    seen = {}

    def lister(fid, rk):
        seen[fid] = rk
        return []

    plan_folder_tree(root, lister)
    assert seen["root"] == "RK0"


def test_plan_handles_cycle():
    # A folder that lists itself must not loop forever.
    root = _mk("root", "F", FOLDER)
    tree = {"root": [_mk("root", "F", FOLDER)]}
    res = plan_folder_tree(root, lambda fid, rk: tree.get(fid, []))
    assert res.n_files == 0  # terminates


# ── TokenBucket ──────────────────────────────────────────────────────────────

def test_token_bucket_unlimited_is_noop():
    tb = TokenBucket(0)
    tb.consume(10_000_000)  # returns immediately


def test_token_bucket_limits_rate():
    import time
    tb = TokenBucket(1000)  # 1000 bytes/sec
    tb.consume(1000)  # drains initial bucket
    start = time.monotonic()
    tb.consume(500)   # must wait ~0.5s
    elapsed = time.monotonic() - start
    assert elapsed >= 0.3


def test_token_bucket_stop_event():
    tb = TokenBucket(1)  # extremely slow
    tb.consume(1)
    ev = threading.Event()
    ev.set()
    with pytest.raises(StopRequested):
        tb.consume(1000, stop_event=ev)


# ── verify_file ──────────────────────────────────────────────────────────────

def test_verify_ok(tmp_path):
    p = tmp_path / "f.bin"
    p.write_bytes(b"hello")
    import hashlib
    md5 = hashlib.md5(b"hello").hexdigest()
    ok, reason = verify_file(str(p), expected_size=5, expected_md5=md5)
    assert ok is True
    assert reason == ""


def test_verify_size_mismatch(tmp_path):
    p = tmp_path / "f.bin"
    p.write_bytes(b"hello")
    ok, reason = verify_file(str(p), expected_size=99)
    assert ok is False
    assert "size mismatch" in reason


def test_verify_md5_mismatch(tmp_path):
    p = tmp_path / "f.bin"
    p.write_bytes(b"hello")
    ok, reason = verify_file(str(p), expected_md5="deadbeef")
    assert ok is False
    assert "md5 mismatch" in reason


def test_verify_missing(tmp_path):
    ok, reason = verify_file(str(tmp_path / "nope.bin"), expected_size=1)
    assert ok is False
    assert "missing" in reason


# ── 403 classification ───────────────────────────────────────────────────────

class _FakeResp:
    def __init__(self, status, json_data=None, text="", content_chunks=None,
                 headers=None):
        self.status_code = status
        self._json = json_data
        self.text = text
        self._chunks = content_chunks or []
        self.headers = headers or {}
        self.closed = False

    def json(self):
        if self._json is None:
            raise ValueError("no json")
        return self._json

    def iter_content(self, chunk_size=1):
        for c in self._chunks:
            yield c

    def close(self):
        self.closed = True


def test_classify_quota():
    r = _FakeResp(403, {"error": {"errors": [{"reason": "downloadQuotaExceeded"}],
                                  "message": "quota"}})
    assert isinstance(drive._classify_403(r), QuotaExceeded)


def test_classify_abuse():
    r = _FakeResp(403, {"error": {"errors": [{"reason": "cannotDownloadAbusiveFile"}],
                                  "message": "abuse"}})
    assert isinstance(drive._classify_403(r), AbuseAcknowledgeRequired)


def test_classify_disabled():
    r = _FakeResp(403, {"error": {"errors": [{"reason": "cannotDownloadFile"}],
                                  "message": "no"}})
    assert isinstance(drive._classify_403(r), DownloadDisabled)


# ── stream_download with a fake session ──────────────────────────────────────

class _FakeSession:
    def __init__(self, responses):
        # responses: list of _FakeResp returned in order per .get call
        self._responses = responses
        self.calls = []

    def get(self, url, params=None, headers=None, stream=False, timeout=None):
        self.calls.append({"url": url, "params": params, "headers": headers})
        return self._responses.pop(0)


def test_stream_fresh_download(tmp_path):
    part = tmp_path / "out.bin.part"
    resp = _FakeResp(200, content_chunks=[b"abc", b"def"])
    sess = _FakeSession([resp])
    seen = []
    n = stream_download(sess, "FID", str(part), file_size=6,
                        progress_cb=seen.append)
    assert n == 6
    assert part.read_bytes() == b"abcdef"
    assert seen[-1] == 6
    assert resp.closed


def test_stream_resume_appends(tmp_path):
    part = tmp_path / "out.bin.part"
    part.write_bytes(b"abc")  # 3 bytes already on disk
    resp = _FakeResp(206, content_chunks=[b"def"])
    sess = _FakeSession([resp])
    n = stream_download(sess, "FID", str(part), file_size=6)
    assert n == 6
    assert part.read_bytes() == b"abcdef"
    # Range header was sent from byte 3.
    assert sess.calls[0]["headers"]["Range"] == "bytes=3-"


def test_stream_already_complete_short_circuits(tmp_path):
    part = tmp_path / "out.bin.part"
    part.write_bytes(b"abcdef")
    sess = _FakeSession([])  # no HTTP call expected
    n = stream_download(sess, "FID", str(part), file_size=6)
    assert n == 6
    assert sess.calls == []


def test_stream_server_ignores_range_restarts(tmp_path):
    part = tmp_path / "out.bin.part"
    part.write_bytes(b"XX")  # stale partial
    # Asked for Range but server returns 200 (full) → must overwrite.
    resp = _FakeResp(200, content_chunks=[b"abcdef"])
    sess = _FakeSession([resp])
    n = stream_download(sess, "FID", str(part), file_size=6)
    assert n == 6
    assert part.read_bytes() == b"abcdef"


def test_stream_416_means_complete(tmp_path):
    part = tmp_path / "out.bin.part"
    part.write_bytes(b"abc")
    resp = _FakeResp(416)
    sess = _FakeSession([resp])
    n = stream_download(sess, "FID", str(part), file_size=6)
    assert n == 3


def test_stream_quota_raises(tmp_path):
    part = tmp_path / "out.bin.part"
    resp = _FakeResp(403, {"error": {"errors": [{"reason": "downloadQuotaExceeded"}]}})
    sess = _FakeSession([resp])
    with pytest.raises(QuotaExceeded):
        stream_download(sess, "FID", str(part), file_size=6)


def test_stream_abuse_retries_with_ack(tmp_path):
    part = tmp_path / "out.bin.part"
    first = _FakeResp(403, {"error": {"errors": [{"reason": "cannotDownloadAbusiveFile"}]}})
    second = _FakeResp(200, content_chunks=[b"abcdef"])
    sess = _FakeSession([first, second])
    n = stream_download(sess, "FID", str(part), file_size=6)
    assert n == 6
    # Second call carried acknowledgeAbuse=true.
    assert sess.calls[1]["params"].get("acknowledgeAbuse") == "true"


def test_stream_stop_event_raises(tmp_path):
    part = tmp_path / "out.bin.part"
    ev = threading.Event()
    ev.set()
    resp = _FakeResp(200, content_chunks=[b"abc", b"def"])
    sess = _FakeSession([resp])
    with pytest.raises(StopRequested):
        stream_download(sess, "FID", str(part), file_size=6, stop_event=ev)


def test_stream_resource_key_header(tmp_path):
    part = tmp_path / "out.bin.part"
    resp = _FakeResp(200, content_chunks=[b"abc"])
    sess = _FakeSession([resp])
    stream_download(sess, "FID", str(part), file_size=3, resource_key="RK")
    assert sess.calls[0]["headers"]["X-Goog-Drive-Resource-Keys"] == "FID/RK"


def test_stream_export_uses_export_endpoint(tmp_path):
    part = tmp_path / "doc.docx.part"
    resp = _FakeResp(200, content_chunks=[b"docdata"])
    sess = _FakeSession([resp])
    n = stream_download(sess, "FID", str(part), file_size=0,
                        export_mime="application/vnd.openxmlformats-officedocument."
                                    "wordprocessingml.document")
    assert n == 7
    assert sess.calls[0]["url"].endswith("/export")
    assert sess.calls[0]["params"]["mimeType"].endswith("wordprocessingml.document")
