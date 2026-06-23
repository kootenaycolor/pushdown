"""Google Drive download engine for Pushdown.

The inverse of Uplift's drive.py. Where Uplift builds resumable *upload* sessions
and drives them with request.next_chunk(), Pushdown:

  - reads metadata (capabilities.canDownload, size, md5, resourceKey),
  - streams files.get(alt=media) in chunks with a requests AuthorizedSession,
  - resumes interrupted files with an HTTP Range header against the partial file,
  - recreates folder trees on disk (no zip step, ever),
  - falls back to files.copy when a public file hits downloadQuotaExceeded.

Networking goes through google.auth's AuthorizedSession (requests/urllib3/ssl),
matching Uplift's _RequestsHttp transport and avoiding httplib2's OpenSSL crash on
macOS 26.
"""

import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import unquote as _url_unquote

import requests as _requests
from google.auth.transport.requests import AuthorizedSession

import drive_accounts
from links import resource_key_header

# ── Constants ──────────────────────────────────────────────────────────────────
DRIVE_API = "https://www.googleapis.com/drive/v3"
MEDIA_URL = DRIVE_API + "/files/{file_id}"

FOLDER_MIME = "application/vnd.google-apps.folder"
SHORTCUT_MIME = "application/vnd.google-apps.shortcut"
WORKSPACE_PREFIX = "application/vnd.google-apps."

# 1 MB read chunks: responsive progress, stop-checks, and bandwidth throttling.
CHUNK_SIZE = 1 * 1024 * 1024
_HTTP_TIMEOUT = (30, 300)  # (connect, read) seconds for streaming

# Anonymous (no-OAuth) download endpoint — the usercontent host is more reliable
# than the older drive.google.com/uc endpoint for public files.
ANON_DOWNLOAD_URL = "https://drive.usercontent.google.com/download"

MAX_RETRIES = 5
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}

# Metadata fields requested for every item.
META_FIELDS = ("id,name,mimeType,size,md5Checksum,capabilities(canDownload),"
               "resourceKey,trashed,shortcutDetails")
LIST_FIELDS = ("nextPageToken,files(id,name,mimeType,size,md5Checksum,"
               "capabilities(canDownload),resourceKey,trashed,shortcutDetails)")
PAGE_SIZE = 1000

# Google Workspace export targets: mimeType -> (export_mime, extension).
WORKSPACE_EXPORT_FORMATS: dict[str, tuple[str, str]] = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".docx"),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx"),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx"),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
    "application/vnd.google-apps.script": ("application/vnd.google-apps.script+json",
                                           ".json"),
}


# ── Exceptions ──────────────────────────────────────────────────────────────────

class StopRequested(Exception):
    """Raised from inside the download loop when the stop event is set, so a
    mid-chunk pause/cancel returns immediately."""


class QuotaExceeded(Exception):
    """files.get(alt=media) returned 403 downloadQuotaExceeded — the owner's
    per-file download cap. Triggers the files.copy fallback."""


class DownloadDisabled(Exception):
    """The item cannot be downloaded (capabilities.canDownload is false)."""


class AbuseAcknowledgeRequired(Exception):
    """The file is abuse-flagged; the request must be retried with
    acknowledgeAbuse=true. Handled internally by stream_download."""


class TransientHTTPError(Exception):
    """A retryable HTTP status (429 / 5xx) from the media endpoint. The worker
    retries these with exponential backoff."""

    def __init__(self, status: int, message: str = ""):
        super().__init__(message or f"HTTP {status}")
        self.status = status


class AnonDownloadBlocked(Exception):
    """File is not publicly shared or Google blocked the anonymous download.
    Not retryable — the user must connect a Google account."""


# ── Service builders (delegate to the account manager) ──────────────────────────

def build_thread_service(account_id: str):
    return drive_accounts.build_thread_service(account_id)


def build_authed_session(account_id: str) -> AuthorizedSession:
    """A fresh requests AuthorizedSession for one worker thread. Each thread MUST
    build its own — AuthorizedSession is not safe to share across threads."""
    creds = drive_accounts.get_credentials(account_id)
    if creds is None:
        raise RuntimeError(f"No saved credentials for account {account_id}")
    return AuthorizedSession(creds)


# ── Metadata ────────────────────────────────────────────────────────────────────

def get_metadata(service, file_id: str, resource_key: Optional[str] = None) -> dict:
    """Fetch metadata for one item. Sends the resource-key header when present."""
    req = service.files().get(
        fileId=file_id, fields=META_FIELDS, supportsAllDrives=True)
    headers = resource_key_header(file_id, resource_key)
    if headers:
        req.headers.update(headers)
    return req.execute()


def is_folder(meta: dict) -> bool:
    return meta.get("mimeType") == FOLDER_MIME


def is_shortcut(meta: dict) -> bool:
    return meta.get("mimeType") == SHORTCUT_MIME


def is_workspace_doc(meta: dict) -> bool:
    mime = meta.get("mimeType", "")
    return mime.startswith(WORKSPACE_PREFIX) and mime != FOLDER_MIME \
        and mime != SHORTCUT_MIME


def can_download(meta: dict) -> bool:
    caps = meta.get("capabilities") or {}
    # canDownload defaults to True when the field is absent (older items).
    return caps.get("canDownload", True)


def meta_size(meta: dict) -> int:
    try:
        return int(meta.get("size", 0) or 0)
    except (TypeError, ValueError):
        return 0


# ── Folder listing ──────────────────────────────────────────────────────────────

def list_folder_children(service, folder_id: str,
                         resource_key: Optional[str] = None) -> list[dict]:
    """List immediate, non-trashed children of a folder. Pages fully and supports
    Shared Drives. Sends the resource-key header when present."""
    children: list[dict] = []
    page_token = None
    headers = resource_key_header(folder_id, resource_key)
    while True:
        req = service.files().list(
            q=f"'{folder_id}' in parents and trashed=false",
            fields=LIST_FIELDS,
            pageSize=PAGE_SIZE,
            pageToken=page_token,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
            spaces="drive",
        )
        if headers:
            req.headers.update(headers)
        resp = req.execute()
        children.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return children


# ── Filename collision de-duplication ──────────────────────────────────────────

# Characters that are illegal or dangerous in a single path component.
_ILLEGAL_FS_CHARS = set('/\\\x00:')
_RESERVED_NAMES = {".", ".."}


def sanitize_filename(name: str) -> str:
    """Make a Drive name safe to use as a single local path component.

    Drive lets a file be named "a/b.txt", "..", or contain control characters;
    used verbatim those would escape the destination directory or create
    unexpected nesting. Replace path separators / control chars with '-', strip
    trailing dots and spaces (Windows-hostile), and map reserved names.
    """
    if not name:
        return "untitled"
    cleaned = "".join(
        "-" if (ch in _ILLEGAL_FS_CHARS or ord(ch) < 32) else ch
        for ch in name
    )
    cleaned = cleaned.rstrip(" .")
    if not cleaned or cleaned in _RESERVED_NAMES:
        return "untitled"
    return cleaned


def dedupe_local_name(name: str, used: set[str]) -> str:
    """Drive allows two files with the same name in one folder; the local FS does
    not. Sanitize, then append ' (1)', ' (2)', … before the extension until unique.

    `used` holds lowercased names already taken in the target directory; the
    chosen name is added to it. Matching is case-insensitive (macOS/Windows safe).
    """
    name = sanitize_filename(name)
    if name.lower() not in used:
        used.add(name.lower())
        return name
    stem, dot, ext = name.partition(".")
    if dot:
        base, suffix = stem, "." + ext
    else:
        base, suffix = name, ""
    i = 1
    while True:
        candidate = f"{base} ({i}){suffix}"
        if candidate.lower() not in used:
            used.add(candidate.lower())
            return candidate
        i += 1


def _export_target(meta: dict) -> Optional[tuple[str, str]]:
    """Return (export_mime, extension) for a Workspace doc, or None if unsupported."""
    return WORKSPACE_EXPORT_FORMATS.get(meta.get("mimeType", ""))


# ── Folder-tree planner ─────────────────────────────────────────────────────────

@dataclass
class FileTask:
    file_id: str
    name: str               # de-duplicated local file name (with extension)
    size: int
    mime_type: str
    rel_path: str           # POSIX-style path relative to the tree root
    md5_checksum: Optional[str] = None
    resource_key: Optional[str] = None
    is_workspace_export: bool = False
    export_mime: Optional[str] = None


@dataclass
class PlanResult:
    file_tasks: list[FileTask] = field(default_factory=list)
    dir_paths: list[str] = field(default_factory=list)  # rel dirs to mkdir
    total_size: int = 0
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)

    @property
    def n_files(self) -> int:
        return len(self.file_tasks)


# A callable that lists a folder's children. Injected so the planner is unit
# testable without the network: list_children(folder_id, resource_key) -> [meta].
ListChildren = Callable[[str, Optional[str]], list[dict]]
# Resolves one item's metadata by id. Used to follow shortcuts to their targets.
GetMeta = Callable[[str, Optional[str]], dict]

MAX_TREE_DEPTH = 50  # guard against pathological/cyclic shortcut trees


def plan_folder_tree(root_meta: dict, list_children: ListChildren,
                     workspace_export: bool = True,
                     get_meta: Optional[GetMeta] = None) -> PlanResult:
    """Walk a Drive folder tree breadth-first into a flat download plan.

    Recreates structure via rel_path (no zip). De-duplicates names per directory,
    skips items with canDownload=false, and maps Workspace docs to export targets.
    Shortcuts are resolved to their targets when `get_meta` is supplied (else
    skipped) — a shortcut-to-folder recurses, a shortcut-to-file is downloaded
    under the shortcut's own name.
    """
    result = PlanResult()
    root_name = sanitize_filename(root_meta.get("name", "folder"))
    root_rk = root_meta.get("resourceKey")
    result.dir_paths.append(root_name)

    # Queue of (folder_id, folder_rel_path, folder_resource_key, depth).
    stack: list[tuple[str, str, Optional[str], int]] = [
        (root_meta["id"], root_name, root_rk, 0)]
    visited: set[str] = set()

    def add_file(content: dict, name: str, rel_dir: str, used: set[str]) -> None:
        """Append a file task from `content` metadata, named `name`."""
        if not can_download(content):
            result.skipped.append((f"{rel_dir}/{name}", "download disabled by owner"))
            return
        is_ws = is_workspace_doc(content)
        export_mime = None
        if is_ws:
            if not workspace_export:
                result.skipped.append(
                    (f"{rel_dir}/{name}", "Google Workspace doc (export off)"))
                return
            target = _export_target(content)
            if not target:
                result.skipped.append(
                    (f"{rel_dir}/{name}",
                     f"unsupported Workspace type {content.get('mimeType', '')}"))
                return
            export_mime, ext = target
            if not name.lower().endswith(ext):
                name = name + ext
        local = dedupe_local_name(name, used)
        size = meta_size(content)
        result.total_size += size
        result.file_tasks.append(FileTask(
            file_id=content["id"], name=local, size=size,
            mime_type=content.get("mimeType", ""),
            rel_path=f"{rel_dir}/{local}",
            md5_checksum=content.get("md5Checksum"),
            resource_key=content.get("resourceKey"),
            is_workspace_export=is_ws, export_mime=export_mime,
        ))

    while stack:
        folder_id, rel_dir, rk, depth = stack.pop()
        if folder_id in visited:
            continue
        visited.add(folder_id)
        if depth >= MAX_TREE_DEPTH:
            result.skipped.append((rel_dir, "max folder depth exceeded"))
            continue

        children = list_children(folder_id, rk)
        used_names: set[str] = set()
        for child in children:
            if child.get("trashed"):
                continue
            name = child.get("name", "untitled")
            mime = child.get("mimeType", "")

            if mime == FOLDER_MIME:
                local = dedupe_local_name(name, used_names)
                child_rel = f"{rel_dir}/{local}"
                result.dir_paths.append(child_rel)
                stack.append((child["id"], child_rel,
                              child.get("resourceKey"), depth + 1))
                continue

            if mime == SHORTCUT_MIME:
                target_id = (child.get("shortcutDetails") or {}).get("targetId")
                if not get_meta or not target_id:
                    result.skipped.append((f"{rel_dir}/{name}", "shortcut (skipped)"))
                    continue
                try:
                    target = get_meta(target_id, None)
                except Exception:
                    result.skipped.append(
                        (f"{rel_dir}/{name}", "shortcut target unreadable"))
                    continue
                if target.get("trashed"):
                    continue
                if is_folder(target):
                    local = dedupe_local_name(name, used_names)
                    child_rel = f"{rel_dir}/{local}"
                    result.dir_paths.append(child_rel)
                    stack.append((target["id"], child_rel,
                                  target.get("resourceKey"), depth + 1))
                else:
                    add_file(target, name, rel_dir, used_names)
                continue

            add_file(child, name, rel_dir, used_names)

    return result


# ── Resume-offset reconciliation ────────────────────────────────────────────────

def compute_resume_offset(disk_size: int, file_size: int) -> tuple[int, bool]:
    """Decide where to resume from. The partial file on disk is authoritative.

    Returns (offset, already_complete).
      - already_complete: known size and the partial already has every byte.
      - offset: byte position to send in `Range: bytes=<offset>-`.
    """
    if disk_size < 0:
        disk_size = 0
    if file_size > 0:
        if disk_size >= file_size:
            return file_size, True
        return disk_size, False
    # Unknown size (Workspace export / sizeless item): just resume from disk size.
    return disk_size, False


# ── Bandwidth throttle ──────────────────────────────────────────────────────────

class TokenBucket:
    """Thread-safe token bucket for global bandwidth limiting across workers.

    rate_bytes_per_sec <= 0 means unlimited (consume is a no-op). One instance is
    shared by all download workers so the cap is app-wide.
    """

    def __init__(self, rate_bytes_per_sec: int = 0):
        import threading
        self._rate = max(0, int(rate_bytes_per_sec))
        self._tokens = float(self._rate)
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def set_rate(self, rate_bytes_per_sec: int) -> None:
        with self._lock:
            self._rate = max(0, int(rate_bytes_per_sec))
            self._tokens = min(self._tokens, float(self._rate))
            self._last = time.monotonic()

    def consume(self, n: int, stop_event=None) -> None:
        if self._rate <= 0:
            return
        while True:
            if stop_event is not None and stop_event.is_set():
                raise StopRequested()
            with self._lock:
                now = time.monotonic()
                self._tokens = min(float(self._rate),
                                   self._tokens + (now - self._last) * self._rate)
                self._last = now
                if self._tokens >= n:
                    self._tokens -= n
                    return
                deficit = n - self._tokens
            time.sleep(min(deficit / self._rate, 0.2))


# ── 403 error classification ─────────────────────────────────────────────────────

def _classify_403(resp: "_requests.Response") -> Exception:
    """Map a 403 from alt=media to a specific exception."""
    reason = ""
    message = ""
    try:
        data = resp.json()
        errors = (data.get("error") or {}).get("errors") or []
        if errors:
            reason = errors[0].get("reason", "")
        message = (data.get("error") or {}).get("message", "")
    except Exception:
        message = resp.text[:200] if resp.text else ""

    low = (reason + " " + message).lower()
    if "downloadquotaexceeded" in low or "can't view or download" in low \
            or "cannot be downloaded at this time" in low:
        return QuotaExceeded(message or "Download quota exceeded")
    if "abus" in low or "acknowledgeabuse" in low or "cannotdownloadabusivefile" in low:
        return AbuseAcknowledgeRequired(message or "Abuse acknowledgement required")
    if "cannotdownloadfile" in low or "insufficientfilepermissions" in low:
        return DownloadDisabled(message or "Download not permitted")
    return _requests.HTTPError(f"403: {reason or message or 'forbidden'}",
                               response=resp)


# ── Streaming download (the next_chunk-equivalent loop) ─────────────────────────

ProgressCb = Callable[[int], None]


def stream_download(session: AuthorizedSession, file_id: str, partial_path: str,
                    file_size: int, *,
                    resource_key: Optional[str] = None,
                    progress_cb: Optional[ProgressCb] = None,
                    stop_event=None,
                    bucket: Optional[TokenBucket] = None,
                    export_mime: Optional[str] = None) -> int:
    """Stream one file to `partial_path`, resuming from its current size.

    Returns the total number of bytes in the completed partial file. Raises
    StopRequested on pause/cancel, QuotaExceeded / DownloadDisabled on 403, and
    requests exceptions on unrecoverable transport errors (callers retry).
    """
    disk_size = os.path.getsize(partial_path) if os.path.exists(partial_path) else 0
    offset, complete = compute_resume_offset(disk_size, file_size)
    if complete:
        if progress_cb:
            progress_cb(offset)
        return offset

    is_export = export_mime is not None
    if is_export:
        url = MEDIA_URL.format(file_id=file_id) + "/export"
        params = {"mimeType": export_mime}
        # Export endpoint does not support Range; always start fresh.
        offset = 0
    else:
        url = MEDIA_URL.format(file_id=file_id)
        params = {"alt": "media", "supportsAllDrives": "true"}

    headers: dict[str, str] = {}
    headers.update(resource_key_header(file_id, resource_key))
    if offset > 0 and not is_export:
        headers["Range"] = f"bytes={offset}-"

    resp = session.get(url, params=params, headers=headers, stream=True,
                       timeout=_HTTP_TIMEOUT)

    # Abuse-flagged file → retry once with acknowledgeAbuse=true.
    if resp.status_code == 403 and not is_export:
        err = _classify_403(resp)
        resp.close()
        if isinstance(err, AbuseAcknowledgeRequired):
            params["acknowledgeAbuse"] = "true"
            resp = session.get(url, params=params, headers=headers, stream=True,
                               timeout=_HTTP_TIMEOUT)
        else:
            raise err

    if resp.status_code == 416:  # Range not satisfiable → already have it all
        resp.close()
        return offset
    if resp.status_code == 403:
        err = _classify_403(resp)
        resp.close()
        raise err
    if resp.status_code not in (200, 206):
        text = resp.text[:200]
        status = resp.status_code
        resp.close()
        if status in RETRY_STATUS_CODES:
            raise TransientHTTPError(status, f"HTTP {status}: {text}")
        raise _requests.HTTPError(f"HTTP {status}: {text}")

    # If we asked for a Range but the server sent the whole thing (200), restart.
    append = (resp.status_code == 206 and offset > 0)
    mode = "r+b" if (append and os.path.exists(partial_path)) else "wb"
    written = offset if append else 0

    with open(partial_path, mode) as f:
        if append:
            f.seek(offset)
        else:
            f.truncate(0)
        try:
            for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                if stop_event is not None and stop_event.is_set():
                    f.flush()
                    os.fsync(f.fileno())
                    raise StopRequested()
                if not chunk:
                    continue
                if bucket is not None:
                    bucket.consume(len(chunk), stop_event=stop_event)
                f.write(chunk)
                written += len(chunk)
                if progress_cb:
                    progress_cb(written)
            f.flush()
            os.fsync(f.fileno())
        finally:
            resp.close()
    return written


# ── Quota fallback (files.copy → download copy → optional delete) ───────────────

def copy_for_quota(service, file_id: str,
                   resource_key: Optional[str] = None,
                   name_hint: str = "") -> str:
    """Copy a quota-locked file into the user's own Drive. Returns the copy's id.

    The copy is freshly owned by the user and does not inherit the original's
    per-file download quota lock, so it can be downloaded normally.
    """
    body = {}
    if name_hint:
        body["name"] = f"pushdown-copy-{name_hint}"
    req = service.files().copy(
        fileId=file_id, body=body, fields="id",
        supportsAllDrives=True)
    headers = resource_key_header(file_id, resource_key)
    if headers:
        req.headers.update(headers)
    return req.execute()["id"]


def delete_file(service, file_id: str) -> None:
    """Delete a file (used to clean up a temporary quota-fallback copy)."""
    service.files().delete(fileId=file_id, supportsAllDrives=True).execute()


# ── Verification ─────────────────────────────────────────────────────────────────

def md5_of_file(path: str, chunk_size: int = CHUNK_SIZE) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(chunk_size), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_file(path: str, expected_size: int = 0,
                expected_md5: Optional[str] = None) -> tuple[bool, str]:
    """Verify a downloaded file by size and (when available) md5.

    Returns (ok, reason). reason is "" on success.
    """
    if not os.path.exists(path):
        return False, "file missing"
    actual_size = os.path.getsize(path)
    if expected_size > 0 and actual_size != expected_size:
        return False, f"size mismatch: {actual_size} != {expected_size}"
    if expected_md5:
        actual_md5 = md5_of_file(path)
        if actual_md5 != expected_md5:
            return False, f"md5 mismatch: {actual_md5} != {expected_md5}"
    return True, ""


# ── Anonymous (public-file) download ─────────────────────────────────────────────

def parse_content_disposition(header: str) -> Optional[str]:
    """Extract filename from a Content-Disposition header value.

    Handles RFC 5987 extended parameters (filename*=charset'lang'encoded) and
    plain quoted/unquoted filename= values. Returns None when no name is found.
    """
    if not header:
        return None
    # RFC 5987 extended value: filename*=charset'language'percent-encoded-name
    m = re.search(r"filename\*\s*=\s*(?:[^']*'[^']*')?(.*)", header, re.IGNORECASE)
    if m:
        name = _url_unquote(m.group(1).strip().strip('"'))
        if name:
            return name
    # Plain quoted: filename="some name.pdf"
    m = re.search(r'filename\s*=\s*"([^"]+)"', header, re.IGNORECASE)
    if m:
        return m.group(1)
    # Plain unquoted: filename=some_name.pdf
    m = re.search(r'filename\s*=\s*([^\s;]+)', header, re.IGNORECASE)
    if m:
        name = m.group(1).strip().strip('"')
        return name if name else None
    return None


def download_anonymous(file_id: str, partial_path: str,
                       resource_key: Optional[str] = None,
                       progress_cb: Optional[ProgressCb] = None,
                       stop_event=None,
                       bucket: Optional[TokenBucket] = None) -> int:
    """Download a public Google Drive file without OAuth credentials.

    Uses the usercontent host with confirm=t (same approach as gdown). Streams
    in chunks, honours Range-based resume, respects the global bandwidth bucket.

    Returns total bytes written to partial_path. Raises:
      AnonDownloadBlocked — file not public or Google blocked the request (not retryable)
      TransientHTTPError  — 429/5xx (retryable by the caller)
      StopRequested       — stop_event was set mid-download
      requests.HTTPError  — other unrecoverable HTTP error
    """
    disk_size = os.path.getsize(partial_path) if os.path.exists(partial_path) else 0

    params: dict = {"id": file_id, "export": "download", "confirm": "t"}
    req_headers: dict[str, str] = {}
    if resource_key:
        params["resourcekey"] = resource_key
        req_headers["X-Goog-Drive-Resource-Keys"] = f"{file_id}/{resource_key}"
    if disk_size > 0:
        req_headers["Range"] = f"bytes={disk_size}-"

    session = _requests.Session()
    resp = session.get(ANON_DOWNLOAD_URL, params=params, headers=req_headers,
                       stream=True, timeout=_HTTP_TIMEOUT)

    # Hard failures: not public / blocked
    if resp.status_code == 403:
        resp.close()
        raise AnonDownloadBlocked(f"HTTP 403 — file not publicly shared or blocked")

    ct = resp.headers.get("Content-Type", "")
    if "text/html" in ct:
        resp.close()
        raise AnonDownloadBlocked(
            "Google returned an HTML page instead of file bytes — "
            "the file is not publicly shared or requires sign-in")

    # Already complete (Range not satisfiable → server has nothing beyond disk_size)
    if resp.status_code == 416:
        resp.close()
        return disk_size

    if resp.status_code not in (200, 206):
        text = resp.text[:200]
        status = resp.status_code
        resp.close()
        if status in RETRY_STATUS_CODES:
            raise TransientHTTPError(status, f"HTTP {status}: {text}")
        raise _requests.HTTPError(f"HTTP {status}: {text}")

    # 200 when we sent Range → server ignored it; restart cleanly from 0.
    # 206 → genuine resume; append from disk_size.
    append = (resp.status_code == 206 and disk_size > 0)
    mode = "r+b" if (append and os.path.exists(partial_path)) else "wb"
    written = disk_size if append else 0

    with open(partial_path, mode) as f:
        if append:
            f.seek(disk_size)
        else:
            f.truncate(0)
        try:
            for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                if stop_event is not None and stop_event.is_set():
                    f.flush()
                    os.fsync(f.fileno())
                    raise StopRequested()
                if not chunk:
                    continue
                if bucket is not None:
                    bucket.consume(len(chunk), stop_event=stop_event)
                f.write(chunk)
                written += len(chunk)
                if progress_cb:
                    progress_cb(written)
            f.flush()
            os.fsync(f.fileno())
        finally:
            resp.close()
    return written
