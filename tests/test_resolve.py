"""Tests for ResolveWorker (link/folder → DownloadEntry list) and App queueing."""

import os
import queue
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

import drive as drivelib  # noqa: E402
import main  # noqa: E402

FOLDER = drivelib.FOLDER_MIME


def _meta(fid, name, mime="application/octet-stream", size=10, **kw):
    d = {"id": fid, "name": name, "mimeType": mime, "size": str(size)}
    d.update(kw)
    return d


def _drain(pq):
    out = []
    while True:
        try:
            out.append(pq.get_nowait())
        except queue.Empty:
            break
    return out


def test_resolve_single_file(tmp_path, monkeypatch):
    monkeypatch.setattr(main.drive_accounts, "build_thread_service",
                        lambda aid: object())
    monkeypatch.setattr(main.drivelib, "get_metadata",
                        lambda svc, fid, rk: _meta("F1", "movie.mov", size=500))
    pq = queue.Queue()
    w = main.ResolveWorker("TOK", "F1", None, "file", "acct", str(tmp_path),
                           True, False, pq)
    w.run()
    events = {e[0]: e for e in _drain(pq)}
    assert "resolve_done" in events
    payload = events["resolve_done"][2]
    assert payload["kind"] == "file"
    assert payload["n_files"] == 1
    e = payload["entries"][0]
    assert e.file_name == "movie.mov"
    assert e.local_path == str(tmp_path / "movie.mov")
    assert e.file_size == 500


def test_resolve_file_download_disabled(tmp_path, monkeypatch):
    meta = _meta("F1", "locked.bin")
    meta["capabilities"] = {"canDownload": False}
    monkeypatch.setattr(main.drive_accounts, "build_thread_service",
                        lambda aid: object())
    monkeypatch.setattr(main.drivelib, "get_metadata", lambda svc, fid, rk: meta)
    pq = queue.Queue()
    main.ResolveWorker("TOK", "F1", None, "file", "acct", str(tmp_path),
                       True, False, pq).run()
    kinds = [e[0] for e in _drain(pq)]
    assert "resolve_error" in kinds


def test_resolve_trashed(tmp_path, monkeypatch):
    meta = _meta("F1", "old.bin", trashed=True)
    monkeypatch.setattr(main.drive_accounts, "build_thread_service",
                        lambda aid: object())
    monkeypatch.setattr(main.drivelib, "get_metadata", lambda svc, fid, rk: meta)
    pq = queue.Queue()
    main.ResolveWorker("TOK", "F1", None, "file", "acct", str(tmp_path),
                       True, False, pq).run()
    kinds = [e[0] for e in _drain(pq)]
    assert "resolve_error" in kinds


def test_resolve_pasted_shortcut_to_file(tmp_path, monkeypatch):
    shortcut = _meta("SC", "LinkName", drivelib.SHORTCUT_MIME,
                     shortcutDetails={"targetId": "TARGET"})
    target = _meta("TARGET", "actual.mov", size=999)
    metas = {"SC": shortcut, "TARGET": target}
    monkeypatch.setattr(main.drive_accounts, "build_thread_service",
                        lambda aid: object())
    monkeypatch.setattr(main.drivelib, "get_metadata",
                        lambda svc, fid, rk: metas[fid])
    pq = queue.Queue()
    main.ResolveWorker("TOK", "SC", None, "unknown", "acct", str(tmp_path),
                       True, False, pq).run()
    events = {e[0]: e for e in _drain(pq)}
    assert "resolve_done" in events
    payload = events["resolve_done"][2]
    assert payload["n_files"] == 1
    e = payload["entries"][0]
    assert e.drive_file_id == "TARGET"
    assert e.file_size == 999


def test_resolve_folder_tree(tmp_path, monkeypatch):
    root = _meta("ROOT", "Album", FOLDER)
    tree = {
        "ROOT": [_meta("SUB", "2024", FOLDER), _meta("f1", "cover.jpg", size=100)],
        "SUB": [_meta("f2", "jan.jpg", size=200), _meta("f3", "feb.jpg", size=300)],
    }
    monkeypatch.setattr(main.drive_accounts, "build_thread_service",
                        lambda aid: object())
    monkeypatch.setattr(main.drivelib, "get_metadata", lambda svc, fid, rk: root)
    monkeypatch.setattr(main.drivelib, "list_folder_children",
                        lambda svc, fid, rk: tree.get(fid, []))
    pq = queue.Queue()
    main.ResolveWorker("TOK", "ROOT", None, "folder", "acct", str(tmp_path),
                       True, False, pq).run()
    events = {e[0]: e for e in _drain(pq)}
    payload = events["resolve_done"][2]
    assert payload["kind"] == "folder"
    assert payload["n_files"] == 3
    assert payload["total_size"] == 600
    locals_ = sorted(e.local_path for e in payload["entries"])
    assert str(tmp_path / "Album" / "cover.jpg") in locals_
    assert str(tmp_path / "Album" / "2024" / "jan.jpg") in locals_
    assert str(tmp_path / "Album" / "2024" / "feb.jpg") in locals_


# ── App queueing (offscreen Qt, deterministic — no worker threads started) ──────

@pytest.fixture
def app(tmp_path, monkeypatch):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PyQt6.QtWidgets import QApplication
    qapp = QApplication.instance() or QApplication([])
    # Isolate state + config to tmp.
    import config
    import state
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(main, "LOG_PATH", tmp_path / "log.txt")
    a = main.App()
    a._cfg["destination_dir"] = str(tmp_path / "dl")
    yield a, qapp
    a._poll_timer.stop()
    a.close()
    qapp.processEvents()


def test_app_queue_payload_creates_tile(app, tmp_path, monkeypatch):
    a, qapp = app
    started = []
    monkeypatch.setattr(a, "_start_next_downloads", lambda: started.append(True))
    entry = main.DownloadEntry.new(
        drive_file_id="F1", file_name="x.bin", file_size=10,
        local_path=str(tmp_path / "dl" / "x.bin"), account_id="acct",
        group_id="G", group_name="x.bin", job_id="JOB1")
    payload = {"kind": "file", "group_name": "x.bin", "entries": [entry],
              "total_size": 10, "skipped": [], "n_files": 1, "job_id": "JOB1",
              "preview": False}
    a._handle_resolve_done(payload)
    assert "JOB1" in a._tiles
    tile = a._tiles["JOB1"]
    assert tile.get_file_row(entry.id) is not None
    assert a._state.get(entry.id) is not None
    assert started  # dispatch was triggered


def test_app_folder_recreates_empty_dirs(app, tmp_path, monkeypatch):
    a, qapp = app
    monkeypatch.setattr(a, "_start_next_downloads", lambda: None)
    dest = str(tmp_path / "dl")
    entry = main.DownloadEntry.new(
        drive_file_id="F1", file_name="cover.jpg", file_size=10,
        local_path=os.path.join(dest, "Album", "cover.jpg"), account_id="acct",
        group_id="G", group_name="Album", rel_path="Album/cover.jpg", job_id="JOB3")
    payload = {"kind": "folder", "group_name": "Album", "entries": [entry],
              "total_size": 10, "skipped": [], "n_files": 1, "job_id": "JOB3",
              "preview": False, "destination": dest,
              "dir_paths": ["Album", "Album/empty_sub", "Album/2024"]}
    a._handle_resolve_done(payload)
    # Even the folder with no downloadable files is recreated on disk.
    assert os.path.isdir(os.path.join(dest, "Album", "empty_sub"))
    assert os.path.isdir(os.path.join(dest, "Album", "2024"))


def test_app_disk_space_ok_proceeds(app, tmp_path, monkeypatch):
    a, qapp = app
    monkeypatch.setattr(a, "_start_next_downloads", lambda: None)
    # Plenty of free space → no dialog, proceeds.
    payload = {"kind": "file", "group_name": "x", "entries": [], "total_size": 5,
              "skipped": [], "n_files": 0, "job_id": "JOBX", "preview": False,
              "destination": str(tmp_path), "dir_paths": []}
    # n_files 0 short-circuits before disk check; assert _check_disk_space alone.
    assert a._check_disk_space({"total_size": 5, "destination": str(tmp_path)})


def test_app_clear_completed_removes_empty_tile(app, tmp_path, monkeypatch):
    a, qapp = app
    monkeypatch.setattr(a, "_start_next_downloads", lambda: None)
    entry = main.DownloadEntry.new(
        drive_file_id="F1", file_name="x.bin", file_size=10,
        local_path=str(tmp_path / "dl" / "x.bin"), account_id="acct",
        group_id="G", group_name="x.bin", job_id="JOB2")
    a._handle_resolve_done({"kind": "file", "group_name": "x.bin",
                            "entries": [entry], "total_size": 10, "skipped": [],
                            "n_files": 1, "job_id": "JOB2", "preview": False})
    # Simulate the file finishing (state + the row's visual status).
    a._state.update(entry.id, status=main.STATUS_COMPLETED)
    a._call_file_row(entry.id, "set_done", entry.local_path)
    a._clear_completed()
    assert "JOB2" not in a._tiles
