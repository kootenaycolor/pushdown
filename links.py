"""Parse Google Drive IDs and resource keys from pasted links.

Supports every link shape Drive hands out:
  - https://drive.google.com/file/d/<ID>/view?usp=sharing
  - https://drive.google.com/drive/folders/<ID>
  - https://drive.google.com/drive/u/0/folders/<ID>
  - https://drive.google.com/open?id=<ID>
  - https://drive.google.com/uc?id=<ID>&export=download
  - https://docs.google.com/{document,spreadsheets,presentation}/d/<ID>/edit
  - a bare ID pasted on its own

Also captures ?resourcekey=<KEY> (and the rarer #resourcekey=<KEY>), which must be
forwarded as the X-Goog-Drive-Resource-Keys header or link-shared items 404.
"""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse, urlencode

# Drive IDs are URL-safe base64-ish: letters, digits, '-' and '_'.
# Real IDs are ~25-44 chars; require >= MIN_ID_LEN to avoid matching path words
# like "view", "edit", "folders".
MIN_ID_LEN = 10
_ID_CHARS = r"[A-Za-z0-9_-]"

KIND_FILE = "file"
KIND_FOLDER = "folder"
KIND_UNKNOWN = "unknown"

SERVICE_DRIVE   = "drive"
SERVICE_DROPBOX = "dropbox"
SERVICE_FRAMEIO = "frame.io"

_DROPBOX_STRIP_PARAMS = {"st", "e", "dl"}


@dataclass
class ParsedResource:
    """Service-agnostic parsed link.

    file_id semantics per service:
      drive   — Drive file/folder ID (unchanged from ParsedLink.file_id)
      dropbox — cleaned shared-link URL (rlkey kept; st/e/dl stripped)
      frame.io — presentation token, or full URL for f.io short links
    """
    service: str
    file_id: str
    resource_key: str | None = None
    kind: str = KIND_UNKNOWN


def detect_service(url: str) -> str:
    """Identify which service a URL belongs to from its hostname."""
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return SERVICE_DRIVE
    if "dropbox.com" in host or "dropboxusercontent.com" in host:
        return SERVICE_DROPBOX
    if host in ("f.io",) or "frame.io" in host or "framereview.io" in host:
        return SERVICE_FRAMEIO
    return SERVICE_DRIVE


def _parse_dropbox(url: str) -> ParsedResource | None:
    """Parse a Dropbox shared link. file_id is the cleaned link URL."""
    try:
        parsed = urlparse(url)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=True)
        clean = {k: v[0] for k, v in qs.items() if k not in _DROPBOX_STRIP_PARAMS}
        clean_url = parsed._replace(query=urlencode(clean)).geturl()
        # Determine kind from path pattern
        if "/scl/fo/" in path or "/sh/" in path:
            kind = KIND_FOLDER
        elif "/scl/fi/" in path or "/s/" in path or "/l/" in path:
            kind = KIND_FILE
        else:
            kind = KIND_UNKNOWN
        return ParsedResource(service=SERVICE_DROPBOX, file_id=clean_url, kind=kind)
    except Exception:
        return None


def _parse_frameio(url: str) -> ParsedResource | None:
    """Parse a Frame.io review/share link. file_id is the presentation token
    or, for f.io short links, the full URL (resolver follows the redirect)."""
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        path = parsed.path

        # f.io/CODE short links — resolver must follow redirect
        if host == "f.io":
            return ParsedResource(service=SERVICE_FRAMEIO, file_id=url,
                                  kind=KIND_UNKNOWN)

        # app.frame.io/reviews/UUID/TOKEN  or  app.frame.io/reviews/TOKEN
        m = re.search(r"/reviews/(?:[^/]+/)?([A-Za-z0-9_-]{8,})", path)
        if m:
            return ParsedResource(service=SERVICE_FRAMEIO,
                                  file_id=m.group(1), kind=KIND_UNKNOWN)

        # on.frame.io/p/TOKEN
        m = re.search(r"/p/([A-Za-z0-9_-]{8,})", path)
        if m:
            return ParsedResource(service=SERVICE_FRAMEIO,
                                  file_id=m.group(1), kind=KIND_UNKNOWN)

        # Fallback: store full URL for resolver to handle
        return ParsedResource(service=SERVICE_FRAMEIO, file_id=url, kind=KIND_UNKNOWN)
    except Exception:
        return None


def parse_resource(text: str) -> ParsedResource | None:
    """Top-level parser: detects service and delegates. Returns None if unrecognised."""
    if not text:
        return None
    raw = text.strip().strip("<>\"'")
    if not raw:
        return None

    service = detect_service(raw)

    if service == SERVICE_DROPBOX:
        return _parse_dropbox(raw)

    if service == SERVICE_FRAMEIO:
        return _parse_frameio(raw)

    # Drive — delegate to existing parser, wrap result
    link = parse_drive_link(raw)
    if link is None:
        return None
    return ParsedResource(service=SERVICE_DRIVE, file_id=link.file_id,
                          resource_key=link.resource_key, kind=link.kind)

# Ordered (regex, kind) path patterns. First match wins.
_PATH_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(rf"/folders/({_ID_CHARS}{{{MIN_ID_LEN},}})"), KIND_FOLDER),
    (re.compile(rf"/file/d/({_ID_CHARS}{{{MIN_ID_LEN},}})"), KIND_FILE),
    # Google Workspace docs (document/spreadsheets/presentation/forms/drawings)
    (re.compile(rf"/(?:document|spreadsheets|presentation|forms|drawings)/d/"
                rf"({_ID_CHARS}{{{MIN_ID_LEN},}})"), KIND_FILE),
    # Generic /d/<ID> fallback
    (re.compile(rf"/d/({_ID_CHARS}{{{MIN_ID_LEN},}})"), KIND_FILE),
]

_BARE_ID = re.compile(rf"^{_ID_CHARS}{{{MIN_ID_LEN},}}$")


@dataclass
class ParsedLink:
    """A parsed Drive reference.

    `kind` is only a hint from the URL shape ("folder" for /folders/ links).
    The authoritative type comes from the item's mimeType once metadata loads.
    """
    file_id: str
    resource_key: str | None = None
    kind: str = KIND_UNKNOWN


def _find_resource_key(parsed_url, raw: str) -> str | None:
    """Pull resourcekey from the query string or fragment, if present."""
    for source in (parsed_url.query, parsed_url.fragment):
        if not source:
            continue
        qs = parse_qs(source)
        for key in ("resourcekey", "resourceKey"):
            if key in qs and qs[key]:
                return unquote(qs[key][0])
    return None


def parse_drive_link(text: str) -> ParsedLink | None:
    """Parse a pasted Drive URL or bare ID. Returns None if no ID is found."""
    if not text:
        return None
    raw = text.strip()
    # Strip common surrounding punctuation (e.g. angle brackets from emails).
    raw = raw.strip("<>\"'")
    if not raw:
        return None

    # Bare ID pasted on its own line.
    if _BARE_ID.match(raw):
        return ParsedLink(file_id=raw, kind=KIND_UNKNOWN)

    parsed = urlparse(raw)
    path = unquote(parsed.path or "")
    resource_key = _find_resource_key(parsed, raw)

    # 1. Path-based shapes (/folders/, /file/d/, docs /d/).
    for pattern, kind in _PATH_PATTERNS:
        m = pattern.search(path)
        if m:
            return ParsedLink(file_id=m.group(1), resource_key=resource_key, kind=kind)

    # 2. ?id=<ID> (open?id=, uc?id=).
    qs = parse_qs(parsed.query)
    if "id" in qs and qs["id"]:
        candidate = unquote(qs["id"][0])
        if re.fullmatch(rf"{_ID_CHARS}{{{MIN_ID_LEN},}}", candidate):
            return ParsedLink(file_id=candidate, resource_key=resource_key,
                              kind=KIND_UNKNOWN)

    # 3. Last resort: any ID-looking token in the whole string.
    m = re.search(rf"{_ID_CHARS}{{{MIN_ID_LEN},}}", raw)
    if m:
        token = m.group(0)
        # Avoid matching the host (e.g. "drive.google.com" has no long token,
        # but guard against accidental matches on scheme/host segments).
        if token not in (parsed.netloc, parsed.scheme):
            return ParsedLink(file_id=token, resource_key=resource_key,
                              kind=KIND_UNKNOWN)

    return None


def extract_id(text: str) -> str | None:
    """Convenience: return just the file/folder ID, or None."""
    parsed = parse_drive_link(text)
    return parsed.file_id if parsed else None


def resource_key_header(file_id: str, resource_key: str | None) -> dict[str, str]:
    """Build the X-Goog-Drive-Resource-Keys header value for one item.

    Format is "<fileId>/<resourceKey>". Returns {} when there is no key.
    """
    if not resource_key:
        return {}
    return {"X-Goog-Drive-Resource-Keys": f"{file_id}/{resource_key}"}
