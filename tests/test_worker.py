"""Integration tests for DownloadWorker orchestration (mocked transport, no Qt).

Exercises success, pause (StopRequested), verification failure, and the
quota-exceeded → files.copy fallback path.
"""

import os
import queue
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import drive as drivelib  # noqa: E402
import main  # noqa: E402
from state import (  # noqa: E402
    STATUS_COMPLETED, STATUS_FAILED, STATUS_PAUSED, DownloadEntry, StateManager,
)


@pytest.fixture
def sm(tmp_path):
    return StateManager(path=tmp_path / "state.json")


def _entry(tmp_path, size=12):
    dest = tmp_path / "dst"
    dest.mkdir(exist_ok=True)
    return DownloadEntry.new(
        drive_file_id="FILE1", file_name="a.bin", file_size=size,
        local_path=str(dest / "a.bin"), account_id="acct1",
        group_id="G", group_name="a.bin", job_id="JOB")


def _drain(pq):
    out = []
    while True:
        try:
            out.append(pq.get_nowait())
        except queue.Empty:
            break
    return out


def _kinds(events):
    return [e[0] for e in events]


def test_worker_success(tmp_path, sm, monkeypatch):
    entry = _entry(tmp_path, size=6)
    sm.add(entry)
    pq = queue.Queue()

    monkeypatch.setattr(main.drivelib, "build_authed_session",
                        lambda aid: object())

    def fake_stream(session, fid, partial, file_size, **kw):
        with open(partial, "wb") as f:
            f.write(b"abcdef")
        if kw.get("progress_cb"):
            kw["progress_cb"](6)
        return 6

    monkeypatch.setattr(main.drivelib, "stream_download", fake_stream)

    w = main.DownloadWorker(entry, sm, pq, threading.Event(),
                            drivelib.TokenBucket(0), quota_fallback=True,
                            quota_cleanup=True, verify=True)
    w.run()

    events = _drain(pq)
    assert "done" in _kinds(events)
    got = sm.get(entry.id)
    assert got.status == STATUS_COMPLETED
    # .part was renamed to the final path.
    assert os.path.exists(entry.local_path)
    assert not os.path.exists(entry.partial_path())
    assert open(entry.local_path, "rb").read() == b"abcdef"


def test_worker_pause_persists_bytes(tmp_path, sm, monkeypatch):
    entry = _entry(tmp_path, size=100)
    sm.add(entry)
    pq = queue.Queue()
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: object())

    def fake_stream(session, fid, partial, file_size, **kw):
        # Simulate writing 40 bytes then a pause.
        with open(partial, "wb") as f:
            f.write(b"x" * 40)
        raise drivelib.StopRequested()

    monkeypatch.setattr(main.drivelib, "stream_download", fake_stream)

    w = main.DownloadWorker(entry, sm, pq, threading.Event(),
                            drivelib.TokenBucket(0), quota_fallback=True,
                            quota_cleanup=True, verify=True)
    w.run()

    events = _drain(pq)
    assert "cancelled" in _kinds(events)
    got = sm.get(entry.id)
    assert got.status == STATUS_PAUSED
    assert got.bytes_downloaded == 40
    # Partial file is preserved for resume.
    assert os.path.exists(entry.partial_path())


def test_worker_verify_failure(tmp_path, sm, monkeypatch):
    entry = _entry(tmp_path, size=6)
    entry.md5_checksum = "deadbeef"  # wrong on purpose
    sm.add(entry)
    pq = queue.Queue()
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: object())

    def fake_stream(session, fid, partial, file_size, **kw):
        with open(partial, "wb") as f:
            f.write(b"abcdef")
        return 6

    monkeypatch.setattr(main.drivelib, "stream_download", fake_stream)

    w = main.DownloadWorker(entry, sm, pq, threading.Event(),
                            drivelib.TokenBucket(0), quota_fallback=True,
                            quota_cleanup=True, verify=True)
    w.run()

    events = _drain(pq)
    assert "verifying" in _kinds(events)
    assert "error" in _kinds(events)
    got = sm.get(entry.id)
    assert got.status == STATUS_FAILED
    assert "Verification failed" in got.error
    # Corrupt partial is removed.
    assert not os.path.exists(entry.partial_path())
    assert not os.path.exists(entry.local_path)


def test_worker_quota_fallback(tmp_path, sm, monkeypatch):
    entry = _entry(tmp_path, size=6)
    sm.add(entry)
    pq = queue.Queue()
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: object())
    monkeypatch.setattr(main.drive_accounts, "build_thread_service",
                        lambda aid: object())

    calls = {"n": 0}

    def fake_stream(session, fid, partial, file_size, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            # First attempt on the original file → quota locked.
            raise drivelib.QuotaExceeded("locked")
        # Second attempt on the copy → succeeds.
        with open(partial, "wb") as f:
            f.write(b"abcdef")
        return 6

    deleted = {"id": None}
    monkeypatch.setattr(main.drivelib, "stream_download", fake_stream)
    monkeypatch.setattr(main.drivelib, "copy_for_quota",
                        lambda svc, fid, rk, name_hint="": "COPYID")
    monkeypatch.setattr(main.drivelib, "delete_file",
                        lambda svc, fid: deleted.__setitem__("id", fid))

    w = main.DownloadWorker(entry, sm, pq, threading.Event(),
                            drivelib.TokenBucket(0), quota_fallback=True,
                            quota_cleanup=True, verify=False)
    w.run()

    events = _drain(pq)
    assert "quota_fallback" in _kinds(events)
    assert "done" in _kinds(events)
    got = sm.get(entry.id)
    assert got.status == STATUS_COMPLETED
    assert got.used_quota_fallback is True
    # Temporary copy was cleaned up.
    assert deleted["id"] == "COPYID"
    assert calls["n"] == 2


def test_worker_quota_copy_id_cleared_on_success(tmp_path, sm, monkeypatch):
    entry = _entry(tmp_path, size=6)
    sm.add(entry)
    pq = queue.Queue()
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: object())
    monkeypatch.setattr(main.drive_accounts, "build_thread_service",
                        lambda aid: object())
    calls = {"n": 0}

    def fake_stream(session, fid, partial, file_size, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise drivelib.QuotaExceeded("locked")
        with open(partial, "wb") as f:
            f.write(b"abcdef")
        return 6

    monkeypatch.setattr(main.drivelib, "stream_download", fake_stream)
    monkeypatch.setattr(main.drivelib, "copy_for_quota",
                        lambda svc, fid, rk, name_hint="": "COPYID")
    monkeypatch.setattr(main.drivelib, "delete_file", lambda svc, fid: None)
    main.DownloadWorker(entry, sm, pq, threading.Event(), drivelib.TokenBucket(0),
                        quota_fallback=True, quota_cleanup=True, verify=False).run()
    got = sm.get(entry.id)
    assert got.status == STATUS_COMPLETED
    # Copy id persisted mid-flight, then cleared after a clean download.
    assert got.quota_copy_id is None


def test_worker_resumes_existing_quota_copy(tmp_path, sm, monkeypatch):
    entry = _entry(tmp_path, size=6)
    entry.quota_copy_id = "EXISTINGCOPY"  # left by a previous interrupted run
    sm.add(entry)
    pq = queue.Queue()
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: object())
    monkeypatch.setattr(main.drive_accounts, "build_thread_service",
                        lambda aid: object())
    copy_calls = {"n": 0}
    monkeypatch.setattr(main.drivelib, "copy_for_quota",
                        lambda *a, **k: copy_calls.__setitem__("n", copy_calls["n"] + 1))
    deleted = {"id": None}
    monkeypatch.setattr(main.drivelib, "delete_file",
                        lambda svc, fid: deleted.__setitem__("id", fid))
    seen_ids = []

    def fake_stream(session, fid, partial, file_size, **kw):
        seen_ids.append(fid)
        with open(partial, "wb") as f:
            f.write(b"abcdef")
        return 6

    monkeypatch.setattr(main.drivelib, "stream_download", fake_stream)
    main.DownloadWorker(entry, sm, pq, threading.Event(), drivelib.TokenBucket(0),
                        quota_fallback=True, quota_cleanup=True, verify=False).run()
    got = sm.get(entry.id)
    assert got.status == STATUS_COMPLETED
    # Downloaded straight from the existing copy — no new copy was made.
    assert seen_ids == ["EXISTINGCOPY"]
    assert copy_calls["n"] == 0
    assert deleted["id"] == "EXISTINGCOPY"
    assert got.quota_copy_id is None


def test_worker_quota_fallback_disabled_errors(tmp_path, sm, monkeypatch):
    entry = _entry(tmp_path, size=6)
    sm.add(entry)
    pq = queue.Queue()
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: object())

    def fake_stream(session, fid, partial, file_size, **kw):
        raise drivelib.QuotaExceeded("locked")

    monkeypatch.setattr(main.drivelib, "stream_download", fake_stream)

    w = main.DownloadWorker(entry, sm, pq, threading.Event(),
                            drivelib.TokenBucket(0), quota_fallback=False,
                            quota_cleanup=True, verify=False)
    w.run()

    events = _drain(pq)
    assert "error" in _kinds(events)
    assert sm.get(entry.id).status == STATUS_FAILED


def test_worker_collision_renames_final(tmp_path, sm, monkeypatch):
    entry = _entry(tmp_path, size=6)
    original_path = entry.local_path
    # A file already exists at the destination → completed download must not
    # clobber it; it lands as "a (1).bin".
    with open(original_path, "wb") as f:
        f.write(b"OLDDAT")
    sm.add(entry)
    pq = queue.Queue()
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: object())

    def fake_stream(session, fid, partial, file_size, **kw):
        with open(partial, "wb") as f:
            f.write(b"abcdef")
        return 6

    monkeypatch.setattr(main.drivelib, "stream_download", fake_stream)
    w = main.DownloadWorker(entry, sm, pq, threading.Event(),
                            drivelib.TokenBucket(0), quota_fallback=True,
                            quota_cleanup=True, verify=False)
    w.run()

    got = sm.get(entry.id)
    assert got.status == STATUS_COMPLETED
    assert got.local_path.endswith("a (1).bin")
    assert open(original_path, "rb").read() == b"OLDDAT"  # original untouched
    assert open(got.local_path, "rb").read() == b"abcdef"  # new copy alongside


# ── End-to-end resume across a simulated app restart (real stream_download) ──────

class _RangeResp:
    def __init__(self, status, chunks, on_first=None):
        self.status_code = status
        self._chunks = chunks
        self._on_first = on_first
        self.headers = {}
        self.text = ""

    def iter_content(self, chunk_size=1):
        for i, c in enumerate(self._chunks):
            yield c
            if i == 0 and self._on_first:
                self._on_first()

    def json(self):
        raise ValueError("no json")

    def close(self):
        pass


class _RangeSession:
    """Serves the full payload, honoring Range like real Drive media does."""

    def __init__(self, payload: bytes, interrupt_event=None):
        self._payload = payload
        self._interrupt = interrupt_event
        self.range_seen = []

    def get(self, url, params=None, headers=None, stream=False, timeout=None):
        rng = (headers or {}).get("Range")
        self.range_seen.append(rng)
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            return _RangeResp(206, [self._payload[start:start + 3],
                                    self._payload[start + 3:]])
        # First (fresh) request: hand back one chunk, then trip the interrupt
        # so the worker pauses with a partial file on disk.
        return _RangeResp(200, [self._payload[:3], self._payload[3:]],
                          on_first=(self._interrupt.set if self._interrupt else None))


def test_resume_end_to_end(tmp_path, sm, monkeypatch):
    payload = b"ABCDEFGHIJKL"  # 12 bytes
    entry = _entry(tmp_path, size=len(payload))
    sm.add(entry)

    # ── Run 1: interrupted after the first 3 bytes ────────────────────────────
    stop1 = threading.Event()
    sess1 = _RangeSession(payload, interrupt_event=stop1)
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: sess1)
    pq1 = queue.Queue()
    main.DownloadWorker(entry, sm, pq1, stop1, drivelib.TokenBucket(0),
                        quota_fallback=False, quota_cleanup=False,
                        verify=True).run()

    got = sm.get(entry.id)
    assert got.status == STATUS_PAUSED
    assert os.path.getsize(entry.partial_path()) == 3  # exact byte boundary
    assert "cancelled" in _kinds(_drain(pq1))

    # ── Run 2: a brand-new worker (simulating an app restart) resumes ─────────
    sess2 = _RangeSession(payload)
    monkeypatch.setattr(main.drivelib, "build_authed_session", lambda aid: sess2)
    pq2 = queue.Queue()
    resumed = sm.get(entry.id)
    resumed.status = "queued"
    main.DownloadWorker(resumed, sm, pq2, threading.Event(),
                        drivelib.TokenBucket(0), quota_fallback=False,
                        quota_cleanup=False, verify=True).run()

    final = sm.get(entry.id)
    assert final.status == STATUS_COMPLETED
    assert open(final.local_path, "rb").read() == payload
    # Run 2 issued a Range request starting exactly where run 1 stopped.
    assert sess2.range_seen[0] == "bytes=3-"
