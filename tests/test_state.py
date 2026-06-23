"""Unit tests for state.py — DownloadEntry + StateManager persistence."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from state import (  # noqa: E402
    STATUS_COMPLETED, STATUS_FAILED, STATUS_IN_PROGRESS,
    STATUS_PAUSED, STATUS_QUEUED,
    DownloadEntry, StateManager,
)


def _entry(name="a.bin", path="/dst/a.bin", size=100, fid="FILE1", **kw):
    return DownloadEntry.new(
        drive_file_id=fid, file_name=name, file_size=size,
        local_path=path, account_id="acct1", **kw)


@pytest.fixture
def sm(tmp_path):
    return StateManager(path=tmp_path / "state.json")


def test_new_defaults():
    e = _entry()
    assert e.status == STATUS_QUEUED
    assert e.bytes_downloaded == 0
    assert e.used_quota_fallback is False
    assert e.id  # uuid assigned
    assert e.added_at


def test_partial_path():
    e = _entry(path="/dst/movie.mov")
    assert e.partial_path() == "/dst/movie.mov.part"


def test_add_and_get(sm):
    e = _entry()
    assert sm.add(e) is True
    got = sm.get(e.id)
    assert got is not None
    assert got.drive_file_id == "FILE1"


def test_add_dedupes_same_path_while_active(sm):
    e1 = _entry(path="/dst/dup.bin")
    e2 = _entry(path="/dst/dup.bin")
    assert sm.add(e1) is True
    assert sm.add(e2) is False  # same destination, still queued
    assert len(sm.all()) == 1


def test_add_allowed_after_terminal(sm):
    e1 = _entry(path="/dst/dup.bin")
    sm.add(e1)
    sm.update(e1.id, status=STATUS_COMPLETED)
    e2 = _entry(path="/dst/dup.bin")
    assert sm.add(e2) is True  # previous one done → re-download allowed


def test_update(sm):
    e = _entry()
    sm.add(e)
    sm.update(e.id, status=STATUS_IN_PROGRESS, bytes_downloaded=50)
    got = sm.get(e.id)
    assert got.status == STATUS_IN_PROGRESS
    assert got.bytes_downloaded == 50


def test_update_ignores_unknown_field(sm):
    e = _entry()
    sm.add(e)
    sm.update(e.id, nonsense=123)
    assert not hasattr(sm.get(e.id), "nonsense")


def test_remove(sm):
    e = _entry()
    sm.add(e)
    sm.remove(e.id)
    assert sm.get(e.id) is None


def test_get_pending_and_queued(sm):
    a = _entry(name="a", path="/dst/a")
    b = _entry(name="b", path="/dst/b")
    c = _entry(name="c", path="/dst/c")
    sm.add(a); sm.add(b); sm.add(c)
    sm.update(a.id, status=STATUS_IN_PROGRESS)
    sm.update(b.id, status=STATUS_PAUSED)
    sm.update(c.id, status=STATUS_COMPLETED)
    pending_ids = {e.id for e in sm.get_pending()}
    assert pending_ids == {a.id, b.id}
    queued_ids = {e.id for e in sm.get_queued()}
    assert queued_ids == set()  # none left queued


def test_clear_completed(sm):
    a = _entry(name="a", path="/dst/a")
    b = _entry(name="b", path="/dst/b")
    sm.add(a); sm.add(b)
    sm.update(a.id, status=STATUS_COMPLETED)
    sm.update(b.id, status=STATUS_FAILED)
    sm.clear_completed()
    assert sm.all() == []


def test_clear_all_pending_marks_failed(sm):
    a = _entry()
    sm.add(a)
    sm.update(a.id, status=STATUS_IN_PROGRESS)
    sm.clear_all_pending()
    got = sm.get(a.id)
    assert got.status == STATUS_FAILED
    assert got.error == "Cleared by user"


def test_persistence_round_trip(tmp_path):
    p = tmp_path / "state.json"
    sm1 = StateManager(path=p)
    e = _entry(path="/dst/persist.bin", size=999)
    sm1.add(e)
    sm1.update(e.id, bytes_downloaded=123, status=STATUS_PAUSED,
               used_quota_fallback=True)
    # Fresh manager reads the same file.
    sm2 = StateManager(path=p)
    got = sm2.get(e.id)
    assert got is not None
    assert got.bytes_downloaded == 123
    assert got.status == STATUS_PAUSED
    assert got.used_quota_fallback is True
    assert got.file_size == 999


def test_load_tolerates_unknown_fields(tmp_path):
    p = tmp_path / "state.json"
    p.write_text('{"downloads": [{"id": "x", "status": "queued", '
                 '"drive_file_id": "F", "file_name": "n", "file_size": 1, '
                 '"local_path": "/p", "account_id": "a", "added_at": "t", '
                 '"future_field": "ignored"}]}')
    sm = StateManager(path=p)
    got = sm.get("x")
    assert got is not None
    assert got.file_name == "n"
    assert not hasattr(got, "future_field")


def test_load_corrupt_file_is_empty(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("not json {{{")
    sm = StateManager(path=p)
    assert sm.all() == []


def test_group_progress(sm):
    g = "GROUP1"
    a = _entry(name="a", path="/dst/a", size=100, group_id=g)
    b = _entry(name="b", path="/dst/b", size=200, group_id=g)
    sm.add(a); sm.add(b)
    sm.update(a.id, bytes_downloaded=100, status=STATUS_COMPLETED)
    sm.update(b.id, bytes_downloaded=50)
    done, total, n_done, n_total = sm.get_group_progress(g)
    assert done == 150
    assert total == 300
    assert n_done == 1
    assert n_total == 2


def test_group_progress_empty(sm):
    assert sm.get_group_progress("missing") == (0, 0, 0, 0)
