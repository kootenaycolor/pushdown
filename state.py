"""Download state persistence for Pushdown.

Saved atomically to ~/.pushdown-state.json so downloads survive crashes and full
app restarts. The inverse of Uplift's upload state: instead of a resumable upload
URI + server-confirmed byte count, we persist `bytes_downloaded` per item and the
partial local file (`<name>.part`) is the authoritative resume source.
"""

import json
import os
import threading
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

STATE_PATH = Path.home() / ".pushdown-state.json"

# Statuses a download can be in. Mirrors Uplift's vocabulary.
STATUS_QUEUED = "queued"
STATUS_IN_PROGRESS = "in_progress"
STATUS_PAUSED = "paused"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

# Statuses that count as "still has work to do" / shown in the queue on startup.
PENDING_STATUSES = (STATUS_QUEUED, STATUS_IN_PROGRESS, STATUS_PAUSED)
TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_FAILED, STATUS_SKIPPED)

PARTIAL_SUFFIX = ".part"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class DownloadEntry:
    id: str
    status: str
    drive_file_id: str
    file_name: str
    file_size: int            # bytes, from Drive metadata; 0 if unknown
    local_path: str           # final destination path on disk
    account_id: str
    added_at: str
    bytes_downloaded: int = 0
    resource_key: Optional[str] = None
    mime_type: str = ""
    md5_checksum: Optional[str] = None
    group_id: Optional[str] = None    # root folder id (ties a folder tree together)
    group_name: Optional[str] = None  # display name for the group / single item
    rel_path: str = ""                # path relative to group root (folder trees)
    completed_at: Optional[str] = None
    error: Optional[str] = None
    used_quota_fallback: bool = False
    quota_copy_id: Optional[str] = None  # Drive id of the in-flight quota copy
    is_workspace_export: bool = False  # Google Docs etc. exported, not raw bytes
    export_mime: Optional[str] = None  # target mime for Workspace export
    job_id: str = ""                   # ID of the job/tile that owns this entry
    is_anonymous: bool = False         # downloaded without OAuth (public file)
    service: str = "drive"            # "drive" | "dropbox" | "frame.io"
    remote_url: str = ""              # Dropbox shared link or Frame.io download URL

    @classmethod
    def new(cls, drive_file_id: str, file_name: str, file_size: int,
            local_path: str, account_id: str,
            resource_key: Optional[str] = None,
            mime_type: str = "", md5_checksum: Optional[str] = None,
            group_id: Optional[str] = None, group_name: Optional[str] = None,
            rel_path: str = "", job_id: str = "",
            is_workspace_export: bool = False,
            export_mime: Optional[str] = None,
            is_anonymous: bool = False,
            service: str = "drive",
            remote_url: str = "",
            status: str = STATUS_QUEUED) -> "DownloadEntry":
        return cls(
            id=str(uuid.uuid4()),
            status=status,
            drive_file_id=drive_file_id,
            file_name=file_name,
            file_size=file_size,
            local_path=local_path,
            account_id=account_id,
            added_at=_now(),
            resource_key=resource_key,
            mime_type=mime_type,
            md5_checksum=md5_checksum,
            group_id=group_id,
            group_name=group_name,
            rel_path=rel_path,
            job_id=job_id,
            is_workspace_export=is_workspace_export,
            export_mime=export_mime,
            is_anonymous=is_anonymous,
            service=service,
            remote_url=remote_url,
        )

    def partial_path(self) -> str:
        """Path of the in-progress partial file."""
        return self.local_path + PARTIAL_SUFFIX


class StateManager:
    """Thread-safe persistence of download entries. Mirrors Uplift's StateManager."""

    def __init__(self, path: Optional[Path] = None):
        # Resolve the module-level STATE_PATH at call time (not at import) so
        # tests can monkeypatch state.STATE_PATH for isolation.
        self._path = path if path is not None else STATE_PATH
        self._entries: List[DownloadEntry] = []
        self._lock = threading.Lock()
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            self._entries = []
            return
        try:
            data = json.loads(self._path.read_text())
            self._entries = []
            known = {f for f in DownloadEntry.__dataclass_fields__}
            for d in data.get("downloads", []):
                filtered = {k: v for k, v in d.items() if k in known}
                self._entries.append(DownloadEntry(**filtered))
        except Exception:
            self._entries = []

    def _save(self) -> None:
        # Must be called with self._lock held.
        tmp = self._path.with_suffix(".json.tmp")
        data = {"downloads": [asdict(e) for e in self._entries]}
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, self._path)

    def all(self) -> List[DownloadEntry]:
        with self._lock:
            return list(self._entries)

    def get(self, entry_id: str) -> Optional[DownloadEntry]:
        with self._lock:
            for e in self._entries:
                if e.id == entry_id:
                    return e
        return None

    def add(self, entry: DownloadEntry) -> bool:
        """Add an entry. Returns False (skips) if the same destination path is
        already queued / in progress / paused — prevents two workers racing to
        write the same file."""
        with self._lock:
            for e in self._entries:
                if (e.local_path == entry.local_path
                        and e.status in PENDING_STATUSES):
                    return False
            self._entries.append(entry)
            self._save()
        return True

    def update(self, entry_id: str, **kwargs) -> None:
        with self._lock:
            for e in self._entries:
                if e.id == entry_id:
                    for k, v in kwargs.items():
                        if hasattr(e, k):
                            setattr(e, k, v)
                    break
            self._save()

    def remove(self, entry_id: str) -> None:
        with self._lock:
            self._entries = [e for e in self._entries if e.id != entry_id]
            self._save()

    def get_pending(self) -> List[DownloadEntry]:
        with self._lock:
            return [e for e in self._entries if e.status in PENDING_STATUSES]

    def get_queued(self) -> List[DownloadEntry]:
        with self._lock:
            return [e for e in self._entries if e.status == STATUS_QUEUED]

    def clear_completed(self) -> None:
        with self._lock:
            self._entries = [e for e in self._entries
                             if e.status not in TERMINAL_STATUSES]
            self._save()

    def clear_all_pending(self) -> None:
        """Used when the user declines resume on startup."""
        with self._lock:
            for e in self._entries:
                if e.status in PENDING_STATUSES:
                    e.status = STATUS_FAILED
                    e.error = "Cleared by user"
            self._save()

    def get_group_progress(self, group_id: str):
        """Return (bytes_done, bytes_total, n_complete, n_total) for a group."""
        with self._lock:
            entries = [e for e in self._entries if e.group_id == group_id]
            if not entries:
                return 0, 0, 0, 0
            bytes_done = sum(e.bytes_downloaded for e in entries)
            bytes_total = sum(e.file_size for e in entries)
            n_complete = sum(1 for e in entries if e.status == STATUS_COMPLETED)
            return bytes_done, bytes_total, n_complete, len(entries)
