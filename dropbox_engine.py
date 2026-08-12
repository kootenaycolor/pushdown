"""Dropbox download engine for Pushdown.

Uses the Dropbox SDK for folder listing and raw requests for streaming
downloads (the SDK doesn't support Range headers natively).

Entry points used by workers in main.py:
  list_shared_folder(access_token, shared_link_url) -> list[FileEntry]
  download_file(access_token, shared_link_url, path_in_folder,
                partial_path, file_size, *, progress_cb, stop_event, bucket)
  verify_file(path, expected_size) -> (ok, reason)
  sanitize_filename(name) -> str
"""

import json
import os
import re
import time
from dataclasses import dataclass
from typing import Callable, Optional

import requests

CONTENT_API = "https://content.dropboxapi.com/2"
META_API    = "https://api.dropboxapi.com/2"
CHUNK_SIZE  = 1 << 20  # 1 MiB


# ── Exceptions ────────────────────────────────────────────────────────────────

class DropboxAuthError(Exception):
    """Token expired or revoked — user must reconnect."""

class DropboxRateLimited(Exception):
    """HTTP 429. retry_after attribute holds seconds to wait."""
    def __init__(self, retry_after: int = 60):
        super().__init__(f"Rate limited — retry after {retry_after}s")
        self.retry_after = retry_after

class DropboxTransientError(Exception):
    """5xx or network error — retryable."""

class DropboxDownloadBlocked(Exception):
    """Owner disabled downloads or file is restricted."""


# ── Data ─────────────────────────────────────────────────────────────────────

@dataclass
class FileEntry:
    name: str
    path_lower: str   # e.g. "/subfolder/video.mp4"
    size: int         # bytes (0 if unknown)
    id: str           # Dropbox file ID (not used for download, but useful)


# ── Filename sanitization ─────────────────────────────────────────────────────

def sanitize_filename(name: str) -> str:
    name = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", name).strip()
    return name or "download"


# ── Folder listing ────────────────────────────────────────────────────────────

def list_shared_folder(access_token: str, shared_link_url: str) -> list[FileEntry]:
    """Return all files (recursive) from a shared Dropbox folder."""
    import dropbox
    from dropbox.files import SharedLink

    client = dropbox.Dropbox(oauth2_access_token=access_token)
    link   = SharedLink(url=shared_link_url)

    try:
        result = client.files_list_folder("", recursive=True, shared_link=link)
    except dropbox.exceptions.AuthError:
        raise DropboxAuthError("Dropbox authentication failed. Reconnect the account.")
    except dropbox.exceptions.ApiError as e:
        error_str = str(e)
        if "not_found" in error_str or "invalid_path" in error_str:
            raise DropboxDownloadBlocked(
                "Shared folder not found or access was removed."
            )
        raise DropboxTransientError(f"Dropbox API error listing folder: {e}")

    entries: list[FileEntry] = []
    _collect(result, entries)

    while result.has_more:
        try:
            result = client.files_list_folder_continue(result.cursor)
        except dropbox.exceptions.ApiError:
            break
        _collect(result, entries)

    return entries


def _collect(result, out: list[FileEntry]) -> None:
    import dropbox.files as dbf
    for e in result.entries:
        if isinstance(e, dbf.FileMetadata):
            out.append(FileEntry(
                name=e.name,
                path_lower=e.path_lower or f"/{e.name}",
                size=e.size,
                id=e.id,
            ))


# ── Single-file listing (shared file link) ─────────────────────────────────────

def probe_shared_file(access_token: str, shared_link_url: str) -> FileEntry:
    """Return metadata for a shared Dropbox file link."""
    import dropbox
    client = dropbox.Dropbox(oauth2_access_token=access_token)
    try:
        meta = client.sharing_get_shared_link_metadata(shared_link_url)
        import dropbox.files as dbf
        if isinstance(meta, dbf.FileMetadata):
            return FileEntry(name=meta.name, path_lower="",
                             size=meta.size, id=meta.id)
        # Folder link — shouldn't reach here
        return FileEntry(name=getattr(meta, "name", "download"),
                         path_lower="", size=0, id="")
    except dropbox.exceptions.AuthError:
        raise DropboxAuthError("Dropbox authentication failed. Reconnect the account.")
    except Exception as e:
        raise DropboxTransientError(f"Could not read shared file: {e}")


# ── Streaming download ────────────────────────────────────────────────────────

ProgressCb = Callable[[int], None]


def download_file(
    access_token: str,
    shared_link_url: str,
    path_in_folder: str,        # "" for a direct file link
    partial_path: str,
    file_size: int,
    *,
    progress_cb: Optional[ProgressCb] = None,
    stop_event=None,
    bucket=None,
) -> int:
    """Stream a file to partial_path with Range-based resume.

    Returns total bytes written (including pre-existing bytes from a partial).
    shared_link_url: folder link (or file link if path_in_folder == "")
    path_in_folder:  "/video.mp4" or "/sub/file.txt"; "" for single file links
    """
    existing = os.path.getsize(partial_path) if os.path.exists(partial_path) else 0

    arg: dict = {"url": shared_link_url}
    if path_in_folder:
        arg["path"] = path_in_folder

    headers: dict = {
        "Authorization":   f"Bearer {access_token}",
        "Dropbox-API-Arg": json.dumps(arg),
    }
    if existing:
        headers["Range"] = f"bytes={existing}-"

    resp = requests.post(
        f"{CONTENT_API}/sharing/get_shared_link_file",
        headers=headers,
        stream=True,
        timeout=60,
    )

    if resp.status_code == 401:
        raise DropboxAuthError("Dropbox token expired. Reconnect the account.")
    if resp.status_code == 429:
        retry_after = int(resp.headers.get("Retry-After", 60))
        raise DropboxRateLimited(retry_after)
    if resp.status_code == 416:
        # Already complete — nothing to write
        return existing
    if resp.status_code in (403, 404):
        raise DropboxDownloadBlocked(
            "File not accessible. The link may have been removed or restricted."
        )
    if resp.status_code >= 500:
        raise DropboxTransientError(f"Dropbox server error: HTTP {resp.status_code}")
    if resp.status_code not in (200, 206):
        raise DropboxTransientError(f"Unexpected HTTP {resp.status_code} from Dropbox")

    mode    = "ab" if resp.status_code == 206 else "wb"
    written = existing if resp.status_code == 206 else 0

    os.makedirs(os.path.dirname(partial_path) or ".", exist_ok=True)
    with open(partial_path, mode) as fh:
        for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
            if stop_event and stop_event.is_set():
                from drive import StopRequested
                raise StopRequested()
            if not chunk:
                continue
            if bucket:
                bucket.consume(len(chunk), stop_event=stop_event)
            fh.write(chunk)
            written += len(chunk)
            if progress_cb:
                progress_cb(written)

    return written


# ── Verification ──────────────────────────────────────────────────────────────

def verify_file(path: str, expected_size: int) -> tuple[bool, str]:
    """Size-only check (no MD5 without content hash from API)."""
    if not os.path.exists(path):
        return False, "file not found"
    actual = os.path.getsize(path)
    if expected_size > 0 and actual != expected_size:
        return False, f"size mismatch: expected {expected_size} got {actual}"
    return True, "ok"
