"""Persistent configuration for Pushdown.

Saved to ~/.pushdown-config.json so the last-used destination folder, active
account, and behavioural toggles persist across launches.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

CONFIG_PATH = Path.home() / ".pushdown-config.json"

# Bounds for the concurrency cap exposed in Settings.
MIN_CONCURRENT = 1
MAX_CONCURRENT = 8
DEFAULT_CONCURRENT = 3

# 0 means unlimited bandwidth. Otherwise bytes/sec.
BANDWIDTH_UNLIMITED = 0

# Max number of history entries kept.
MAX_HISTORY = 25

DEFAULTS = {
    "active_drive_account_id": "",
    # Where downloads land. Defaults to ~/Downloads/Pushdown.
    "destination_dir": str(Path.home() / "Downloads" / "Pushdown"),
    "last_browse_dir": str(Path.home() / "Downloads"),
    # Quota-exceeded fallback (files.copy into my Drive, then download the copy).
    "quota_fallback_enabled": True,
    # Delete the temporary Drive copy after a quota-fallback download.
    "quota_fallback_cleanup": True,
    # Parallel multi-file downloads, capped.
    "max_concurrent": DEFAULT_CONCURRENT,
    # Bytes/sec cap across the app; 0 = unlimited.
    "bandwidth_limit": BANDWIDTH_UNLIMITED,
    # Verify size (and md5 when Drive provides it) after each file.
    "verify_checksums": True,
    # Desktop notification when a download / group finishes.
    "notify_on_complete": True,
    # Default export format for Google Workspace docs (Docs/Sheets/Slides).
    "workspace_export_enabled": True,
    # Recent Drive links/items. Each entry: {display_name, kind, file_id,
    # resource_key, url, account_id, added_at, last_used_at}.
    "link_history": [],
    # When True, single public files can be downloaded without a connected account.
    "anonymous_mode_enabled": False,
    # Active account IDs for non-Drive services.
    "active_dropbox_account_id": "",
    "active_frameio_account_id": "",
}


def load() -> dict:
    """Load config from disk, merging with defaults for any missing keys."""
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text())
            cfg.update({k: v for k, v in saved.items() if k in DEFAULTS})
        except (json.JSONDecodeError, OSError):
            pass
    # Clamp concurrency into the allowed range.
    try:
        cfg["max_concurrent"] = max(MIN_CONCURRENT,
                                    min(MAX_CONCURRENT, int(cfg["max_concurrent"])))
    except (TypeError, ValueError):
        cfg["max_concurrent"] = DEFAULT_CONCURRENT
    if not isinstance(cfg.get("link_history"), list):
        cfg["link_history"] = []
    return cfg


def save(cfg: dict) -> None:
    """Persist config to disk (only known keys)."""
    data = {k: cfg[k] for k in DEFAULTS if k in cfg}
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(CONFIG_PATH)


# ── Link history helpers ──────────────────────────────────────────────────────

def _history_key(entry: dict) -> str:
    return f"{entry['file_id']}:{entry.get('resource_key') or ''}"


def add_history_entry(cfg: dict, entry: dict) -> None:
    """Upsert entry into link_history (by file_id+resource_key). Moves to top."""
    now = datetime.now(timezone.utc).isoformat()
    history: list = cfg.get("link_history") or []
    key = _history_key(entry)
    history = [h for h in history if _history_key(h) != key]
    entry = dict(entry)
    entry["last_used_at"] = now
    entry.setdefault("added_at", now)
    history.insert(0, entry)
    cfg["link_history"] = history[:MAX_HISTORY]


def clear_history(cfg: dict) -> None:
    cfg["link_history"] = []


def history_entry_url(entry: dict) -> str:
    """Return a resolvable Drive URL for a history entry."""
    if entry.get("url"):
        return entry["url"]
    fid = entry["file_id"]
    rk = entry.get("resource_key")
    if entry.get("kind") == "folder":
        base = f"https://drive.google.com/drive/folders/{fid}"
    else:
        base = f"https://drive.google.com/file/d/{fid}/view"
    if rk:
        base += f"?resourcekey={rk}"
    return base
