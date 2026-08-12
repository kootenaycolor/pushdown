"""Frame.io public review link download engine for Pushdown.

No authentication required for public share links. Uses the Frame.io v2
presentation API to enumerate assets, then streams each download_url directly.

Entry points:
  resolve_review_link(url_or_token) -> Presentation
  download_asset(download_url, partial_path, file_size, *, ...) -> int
  verify_file(path, expected_size) -> (ok, reason)
  sanitize_filename(name) -> str
"""

import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import requests

FRAMEIO_API_V2 = "https://api.frame.io/v2"
CHUNK_SIZE     = 1 << 20   # 1 MiB

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# ── Exceptions ────────────────────────────────────────────────────────────────

class FrameioLinkExpired(Exception):
    """Review link no longer exists or has expired."""

class FrameioDownloadDisabled(Exception):
    """Creator disabled downloads on this review link."""

class FrameioTransientError(Exception):
    """Network or 5xx error — retryable."""

class FrameioDownloadUrlExpired(Exception):
    """The per-asset download_url has expired (time-limited). Re-resolve needed."""


# ── Data ─────────────────────────────────────────────────────────────────────

@dataclass
class Asset:
    name: str
    size: int
    download_url: str
    asset_id: str
    rel_path: str = ""   # relative path within the project/folder tree


@dataclass
class Presentation:
    name: str
    presentation_token: str
    assets: list[Asset] = field(default_factory=list)


# ── Filename sanitization ─────────────────────────────────────────────────────

def sanitize_filename(name: str) -> str:
    name = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", name).strip()
    return name or "download"


# ── Token / URL parsing ───────────────────────────────────────────────────────

def _extract_token(url_or_token: str) -> tuple[str, str]:
    """Return (presentation_token, resolved_url).

    For f.io short links, follows the redirect first.
    For app.frame.io/reviews/... extracts token from path.
    For a bare token, returns as-is.
    """
    if not url_or_token.startswith("http"):
        # Bare token passed directly
        return url_or_token, ""

    # f.io short links — follow redirect
    if "f.io" in url_or_token:
        try:
            head = requests.head(url_or_token, allow_redirects=True, timeout=15,
                                 headers={"User-Agent": USER_AGENT})
            final_url = head.url
        except Exception as e:
            raise FrameioTransientError(f"Could not follow Frame.io short link: {e}")
        token = _token_from_url(final_url)
        return token, final_url

    token = _token_from_url(url_or_token)
    return token, url_or_token


def _token_from_url(url: str) -> str:
    # app.frame.io/reviews/UUID/TOKEN  or  /reviews/TOKEN
    m = re.search(r"/reviews/(?:[^/]+/)?([A-Za-z0-9_-]{8,})", url)
    if m:
        return m.group(1)
    # on.frame.io/p/TOKEN
    m = re.search(r"/p/([A-Za-z0-9_-]{8,})", url)
    if m:
        return m.group(1)
    # Last resort: longest alphanumeric segment
    segs = [s for s in url.split("/") if len(s) >= 8 and re.fullmatch(r"[A-Za-z0-9_-]+", s)]
    return segs[-1] if segs else url


# ── Presentation API ──────────────────────────────────────────────────────────

def resolve_review_link(url_or_token: str) -> Presentation:
    """Fetch presentation metadata and return all downloadable assets."""
    token, _ = _extract_token(url_or_token)

    resp = requests.get(
        f"{FRAMEIO_API_V2}/presentations/{token}",
        headers={"User-Agent": USER_AGENT},
        timeout=20,
    )

    if resp.status_code == 404:
        raise FrameioLinkExpired(
            "This Frame.io review link no longer exists or has expired."
        )
    if resp.status_code in (401, 403):
        raise FrameioDownloadDisabled(
            "This review link requires a Frame.io account or downloads are disabled."
        )
    if resp.status_code >= 500:
        raise FrameioTransientError(f"Frame.io server error: HTTP {resp.status_code}")
    if not resp.ok:
        raise FrameioTransientError(f"Frame.io returned HTTP {resp.status_code}")

    data = resp.json()
    return _parse_presentation(data, token)


def _parse_presentation(data: dict, token: str) -> Presentation:
    name = data.get("name") or data.get("title") or "Frame.io Download"

    assets: list[Asset] = []
    # v2 presentation response has an "assets" key with list of items
    raw_assets = data.get("assets") or data.get("items") or []

    for item in raw_assets:
        _collect_assets(item, assets, prefix="")

    return Presentation(name=name, presentation_token=token, assets=assets)


def _collect_assets(item: dict, out: list[Asset], prefix: str) -> None:
    """Recursively collect downloadable assets, preserving folder structure."""
    item_type = item.get("type") or item.get("item_type") or ""
    name = sanitize_filename(item.get("name") or item.get("label") or "asset")

    if item_type in ("file", "asset", "") and item.get("download_url"):
        size = item.get("filesize") or item.get("file_size") or 0
        try:
            size = int(size)
        except (TypeError, ValueError):
            size = 0
        out.append(Asset(
            name=name,
            size=size,
            download_url=item["download_url"],
            asset_id=item.get("id") or "",
            rel_path=os.path.join(prefix, name) if prefix else name,
        ))
    elif item_type in ("folder", "version_stack"):
        sub_prefix = os.path.join(prefix, name) if prefix else name
        for child in item.get("children") or item.get("assets") or []:
            _collect_assets(child, out, sub_prefix)
    elif item_type == "bundle":
        for child in item.get("assets") or item.get("children") or []:
            _collect_assets(child, out, prefix)


# ── Streaming download ────────────────────────────────────────────────────────

ProgressCb = Callable[[int], None]


def download_asset(
    download_url: str,
    partial_path: str,
    file_size: int,
    *,
    progress_cb: Optional[ProgressCb] = None,
    stop_event=None,
    bucket=None,
) -> int:
    """Stream an asset download_url to partial_path with Range resume.

    Frame.io download URLs are time-limited (typically ~1 hour). If the URL
    has expired, raises FrameioDownloadUrlExpired so the caller can re-resolve.
    """
    existing = os.path.getsize(partial_path) if os.path.exists(partial_path) else 0

    headers: dict = {"User-Agent": USER_AGENT}
    if existing:
        headers["Range"] = f"bytes={existing}-"

    resp = requests.get(
        download_url, headers=headers, stream=True, timeout=60,
        allow_redirects=True,
    )

    if resp.status_code in (401, 403):
        raise FrameioDownloadUrlExpired(
            "Frame.io download URL has expired. Re-resolving…"
        )
    if resp.status_code == 404:
        raise FrameioLinkExpired("Asset no longer exists on Frame.io.")
    if resp.status_code == 416:
        return existing   # already complete
    if resp.status_code >= 500:
        raise FrameioTransientError(f"Frame.io server error: HTTP {resp.status_code}")
    if resp.status_code not in (200, 206):
        raise FrameioTransientError(f"Unexpected HTTP {resp.status_code}")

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
    if not os.path.exists(path):
        return False, "file not found"
    actual = os.path.getsize(path)
    if expected_size > 0 and actual != expected_size:
        return False, f"size mismatch: expected {expected_size} got {actual}"
    return True, "ok"
