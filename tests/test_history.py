"""Tests for Drive link history (config.py helpers)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config  # noqa: E402


def _entry(file_id: str, name: str = "My File", kind: str = "file",
           rk=None, url="") -> dict:
    return {
        "display_name": name,
        "kind": kind,
        "file_id": file_id,
        "resource_key": rk,
        "url": url,
        "account_id": "acct1",
    }


def _cfg():
    return {"link_history": []}


# ── add_history_entry ─────────────────────────────────────────────────────────

def test_add_entry_appended():
    cfg = _cfg()
    config.add_history_entry(cfg, _entry("F1", "File One"))
    assert len(cfg["link_history"]) == 1
    assert cfg["link_history"][0]["display_name"] == "File One"
    assert cfg["link_history"][0]["file_id"] == "F1"


def test_add_sets_timestamps():
    cfg = _cfg()
    config.add_history_entry(cfg, _entry("F1"))
    h = cfg["link_history"][0]
    assert "added_at" in h
    assert "last_used_at" in h


def test_duplicate_moves_to_top():
    cfg = _cfg()
    config.add_history_entry(cfg, _entry("F1", "First"))
    config.add_history_entry(cfg, _entry("F2", "Second"))
    config.add_history_entry(cfg, _entry("F1", "First"))  # duplicate
    assert len(cfg["link_history"]) == 2
    assert cfg["link_history"][0]["file_id"] == "F1"
    assert cfg["link_history"][1]["file_id"] == "F2"


def test_duplicate_updates_last_used_at():
    cfg = _cfg()
    config.add_history_entry(cfg, _entry("F1"))
    first_ts = cfg["link_history"][0]["last_used_at"]
    import time; time.sleep(0.01)
    config.add_history_entry(cfg, _entry("F1"))
    second_ts = cfg["link_history"][0]["last_used_at"]
    assert second_ts >= first_ts


def test_resource_key_distinguishes_entries():
    cfg = _cfg()
    config.add_history_entry(cfg, _entry("F1", rk="KEY1"))
    config.add_history_entry(cfg, _entry("F1", rk="KEY2"))
    assert len(cfg["link_history"]) == 2


def test_max_25_cap():
    cfg = _cfg()
    for i in range(30):
        config.add_history_entry(cfg, _entry(f"F{i}", f"File {i}"))
    assert len(cfg["link_history"]) == config.MAX_HISTORY
    # Most recent is at front.
    assert cfg["link_history"][0]["file_id"] == "F29"


# ── clear_history ─────────────────────────────────────────────────────────────

def test_clear_history_empties():
    cfg = _cfg()
    config.add_history_entry(cfg, _entry("F1"))
    config.add_history_entry(cfg, _entry("F2"))
    config.clear_history(cfg)
    assert cfg["link_history"] == []


# ── history_entry_url ─────────────────────────────────────────────────────────

def test_url_returned_if_stored():
    e = _entry("F1", url="https://drive.google.com/file/d/F1/view")
    assert config.history_entry_url(e) == "https://drive.google.com/file/d/F1/view"


def test_file_url_generated():
    e = _entry("F1", kind="file")
    url = config.history_entry_url(e)
    assert url == "https://drive.google.com/file/d/F1/view"


def test_folder_url_generated():
    e = _entry("FLD", kind="folder")
    url = config.history_entry_url(e)
    assert url == "https://drive.google.com/drive/folders/FLD"


def test_resource_key_appended_to_url():
    e = _entry("F1", kind="file", rk="MYKEY")
    url = config.history_entry_url(e)
    assert "?resourcekey=MYKEY" in url


def test_folder_resource_key_appended():
    e = _entry("FLD", kind="folder", rk="RKEY")
    url = config.history_entry_url(e)
    assert url == "https://drive.google.com/drive/folders/FLD?resourcekey=RKEY"


# ── config round-trip ─────────────────────────────────────────────────────────

def test_history_persists_across_save_load(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    cfg = config.load()
    config.add_history_entry(cfg, _entry("F1", "My File"))
    config.save(cfg)
    cfg2 = config.load()
    assert len(cfg2["link_history"]) == 1
    assert cfg2["link_history"][0]["file_id"] == "F1"
    assert cfg2["link_history"][0]["display_name"] == "My File"


def test_corrupt_history_replaced_with_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    (tmp_path / "config.json").write_text('{"link_history": "bad"}')
    cfg = config.load()
    assert cfg["link_history"] == []
