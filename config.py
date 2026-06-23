"""Persistent configuration for Downpush.

Saved to ~/.downpush-config.json so the last-used destination folder, active
account, and behavioural toggles persist across launches.
"""

import json
from pathlib import Path

CONFIG_PATH = Path.home() / ".downpush-config.json"

# Bounds for the concurrency cap exposed in Settings.
MIN_CONCURRENT = 1
MAX_CONCURRENT = 8
DEFAULT_CONCURRENT = 3

# 0 means unlimited bandwidth. Otherwise bytes/sec.
BANDWIDTH_UNLIMITED = 0

DEFAULTS = {
    "active_drive_account_id": "",
    # Where downloads land. Defaults to ~/Downloads/Downpush.
    "destination_dir": str(Path.home() / "Downloads" / "Downpush"),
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
    return cfg


def save(cfg: dict) -> None:
    """Persist config to disk (only known keys)."""
    data = {k: cfg[k] for k in DEFAULTS if k in cfg}
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(CONFIG_PATH)
