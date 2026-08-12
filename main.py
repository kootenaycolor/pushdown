#!/usr/bin/env python3
"""Pushdown — download files and folder trees from Google Drive to local disk.

The inverse of Uplift. Mirrors its PyQt6 design system, worker/queue threading,
and persistent transfer-state machine — pointed the other direction.
"""

import json
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
import uuid
from collections import deque, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests as _requests
from PyQt6.QtCore import (
    Qt, QTimer, pyqtSignal, QPointF,
)
from PyQt6.QtGui import (
    QColor, QFont, QFontDatabase, QPainter, QPen, QBrush, QLinearGradient,
    QFontMetrics, QCursor,
)
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QFrame, QLabel, QPushButton,
    QHBoxLayout, QVBoxLayout, QScrollArea, QSizePolicy, QDialog, QLineEdit,
    QComboBox, QFileDialog, QMessageBox, QSpinBox, QTreeWidget, QTreeWidgetItem,
)

from googleapiclient.errors import HttpError

import config
import drive as drivelib
import drive_accounts
import dropbox_accounts
import dropbox_engine
import frameio_engine
import notify
from drive import StopRequested, AnonDownloadBlocked
from dropbox_engine import (DropboxAuthError, DropboxRateLimited,
                             DropboxTransientError, DropboxDownloadBlocked)
from frameio_engine import (FrameioLinkExpired, FrameioDownloadDisabled,
                             FrameioTransientError, FrameioDownloadUrlExpired)
from links import (parse_drive_link, parse_resource, KIND_FOLDER,
                   SERVICE_DRIVE, SERVICE_DROPBOX, SERVICE_FRAMEIO)

# Transient HTTP statuses worth retrying during resolve (metadata/list calls).
_RESOLVE_RETRY_STATUS = {429, 500, 502, 503, 504}
_RESOLVE_MAX_ATTEMPTS = 4


def _with_retry(fn, *args, **kwargs):
    """Call fn with exponential backoff on transient API / network errors.

    Used for resolve-phase metadata and folder-listing calls so a single 5xx or
    network blip does not abort scanning a whole folder tree.
    """
    import random
    attempt = 0
    while True:
        try:
            return fn(*args, **kwargs)
        except HttpError as e:
            status = getattr(getattr(e, "resp", None), "status", None)
            attempt += 1
            if status not in _RESOLVE_RETRY_STATUS or attempt >= _RESOLVE_MAX_ATTEMPTS:
                raise
        except (_requests.exceptions.RequestException, ConnectionError,
                TimeoutError, socket.timeout, socket.error):
            attempt += 1
            if attempt >= _RESOLVE_MAX_ATTEMPTS:
                raise
        time.sleep(min(2 ** (attempt - 1), 8) + random.uniform(0, 0.5))
from state import (
    STATUS_COMPLETED, STATUS_FAILED, STATUS_IN_PROGRESS, STATUS_PAUSED,
    STATUS_QUEUED, DownloadEntry, StateManager,
)

# ── Design tokens (shared with Uplift) ──────────────────────────────────────────
BG         = "#F1F0F0"
SURFACE    = "#FFFFFF"
SURFACE2   = "#F7F7F7"
INK        = "#000000"
GRAPHITE   = "#404040"
STONE      = "#6B6B6B"
MIST       = "#D9D9D9"
TEAL       = "#0089a6"
TEAL_DEEP  = "#04657e"
TEAL_MID   = "#3d9eb6"
TEAL_SOFT  = "#77b2c6"
TEAL_PALE  = "#cfe1e7"
TEAL_WASH      = "#eaf2f5"
TEAL_WASH_DARK = "#1c3238"
SIDEBAR_BG = "#eae9e9"
GREEN      = "#197a26"
RED        = "#cc2222"
YELLOW     = "#9b6e00"

GREEN_DARK  = "#30D158"
RED_DARK    = "#FF453A"
YELLOW_DARK = "#FF9F0A"

SURFACE_HOVER         = "#F0F0F0"
SURFACE_HOVER_DARK    = "#3A3A3C"
SURFACE_PRESSED       = "#E5E5E5"
SURFACE_PRESSED_DARK  = "#323234"

INK_DISABLED      = "#B0B0B0"
INK_DISABLED_DARK = "#6B6B6B"

FOCUS_RING = "#3d9eb6"

TOGGLE_ON        = "#3d9eb6"
TOGGLE_OFF       = "#D9D9D9"
TOGGLE_OFF_DARK  = "#48484A"
TOGGLE_KNOB      = "#FFFFFF"

SP_PANEL_H  = 20
SP_PANEL_V  = 10
SP_QUEUE_H  = 20
SP_TILE_GAP = 10
SP_ROW_GAP  = 4

BG_DARK       = "#1C1C1E"
SURFACE_DARK  = "#2C2C2E"
SURFACE2_DARK = "#3A3A3C"
INK_DARK      = "#FFFFFF"
STONE_DARK    = "#98989D"
MIST_DARK     = "#48484A"
GRAPHITE_DARK = "#C0C0C0"

# Semi-transparent glass variants (light mode)
BG_GLASS       = "rgba(241, 240, 240, 0.60)"
SURFACE_GLASS  = "rgba(255, 255, 255, 0.55)"
SURFACE2_GLASS = "rgba(247, 247, 247, 0.58)"

# Dark mode glass variants
BG_GLASS_DARK       = "rgba(28, 28, 30, 0.60)"
SURFACE_GLASS_DARK  = "rgba(44, 44, 46, 0.55)"
SURFACE2_GLASS_DARK = "rgba(58, 58, 60, 0.58)"

_IS_DARK: bool = False
# Set True after per-widget glass is applied; panels switch to transparent bg
GLASS_PANELS_ACTIVE: bool = False


def _th_bg()           -> str: return BG_DARK        if _IS_DARK else BG
def _th_surface()      -> str: return SURFACE_DARK   if _IS_DARK else SURFACE
def _th_surface2()     -> str: return SURFACE2_DARK  if _IS_DARK else SURFACE2
def _th_ink()          -> str: return INK_DARK       if _IS_DARK else INK
def _th_stone()        -> str: return STONE_DARK     if _IS_DARK else STONE
def _th_mist()         -> str: return MIST_DARK      if _IS_DARK else MIST
def _th_graphite()     -> str: return GRAPHITE_DARK  if _IS_DARK else GRAPHITE
def _th_toggle_on()    -> str: return TOGGLE_ON
def _th_toggle_off()   -> str: return TOGGLE_OFF_DARK if _IS_DARK else TOGGLE_OFF
def _th_toggle_knob()  -> str: return TOGGLE_KNOB
def _th_green()        -> str: return GREEN_DARK      if _IS_DARK else GREEN
def _th_red()          -> str: return RED_DARK        if _IS_DARK else RED
def _th_yellow()       -> str: return YELLOW_DARK     if _IS_DARK else YELLOW
def _th_surface_hover() -> str: return SURFACE_HOVER_DARK if _IS_DARK else SURFACE_HOVER
def _th_surface_pressed() -> str: return SURFACE_PRESSED_DARK if _IS_DARK else SURFACE_PRESSED
def _th_ink_disabled() -> str: return INK_DISABLED_DARK if _IS_DARK else INK_DISABLED
def _th_teal_link()    -> str: return TEAL_MID        if _IS_DARK else TEAL_DEEP
def _th_teal_wash()      -> str: return TEAL_WASH_DARK      if _IS_DARK else TEAL_WASH
def _th_bg_glass()       -> str: return BG_GLASS_DARK       if _IS_DARK else BG_GLASS
def _th_surface_glass()  -> str: return SURFACE_GLASS_DARK  if _IS_DARK else SURFACE_GLASS
def _th_surface2_glass() -> str: return SURFACE2_GLASS_DARK if _IS_DARK else SURFACE2_GLASS


def _load_theme_overrides() -> None:
    """Load color/glass overrides: ~/.uplift-theme.json first, then ~/.pushdown-theme.json."""
    data: dict = {}
    for fname in (".uplift-theme.json", ".pushdown-theme.json"):
        p = Path.home() / fname
        if p.exists():
            try:
                data.update(json.loads(p.read_text()))
            except Exception:
                pass
    if not data:
        return
    g = globals()

    def _rgba(hex_c: str, alpha: float) -> str:
        c = QColor(hex_c)
        return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.2f})"

    for key in ("BG", "SURFACE", "SURFACE2", "INK", "STONE", "MIST", "GRAPHITE",
                "BG_DARK", "SURFACE_DARK", "SURFACE2_DARK", "INK_DARK",
                "STONE_DARK", "MIST_DARK", "GRAPHITE_DARK",
                "TEAL", "TEAL_DEEP", "TEAL_MID", "TEAL_SOFT", "TEAL_PALE", "TEAL_WASH",
                "GREEN", "RED", "YELLOW",
                "GREEN_DARK", "RED_DARK", "YELLOW_DARK",
                "SURFACE_HOVER", "SURFACE_HOVER_DARK",
                "SURFACE_PRESSED", "SURFACE_PRESSED_DARK",
                "INK_DISABLED", "INK_DISABLED_DARK", "FOCUS_RING",
                "TOGGLE_ON", "TOGGLE_OFF", "TOGGLE_OFF_DARK", "TOGGLE_KNOB"):
        if key in data:
            g[key] = data[key]

    al = float(data.get("GLASS_ALPHA_LIGHT", 0.60))
    ad = float(data.get("GLASS_ALPHA_DARK",  0.60))
    g["BG_GLASS"]            = _rgba(g["BG"],           al)
    g["SURFACE_GLASS"]       = _rgba(g["SURFACE"],      al)
    g["SURFACE2_GLASS"]      = _rgba(g["SURFACE2"],     al)
    g["BG_GLASS_DARK"]       = _rgba(g["BG_DARK"],      ad)
    g["SURFACE_GLASS_DARK"]  = _rgba(g["SURFACE_DARK"], ad)
    g["SURFACE2_GLASS_DARK"] = _rgba(g["SURFACE2_DARK"],ad)

    for sp_key, default in (("SP_PANEL_H", 20), ("SP_PANEL_V", 10),
                             ("SP_QUEUE_H", 20), ("SP_TILE_GAP", 10), ("SP_ROW_GAP", 4)):
        if sp_key in data:
            g[sp_key] = int(data[sp_key])


_load_theme_overrides()

LOG_PATH = Path.home() / ".pushdown-log.txt"


def _c(hex_str: str) -> QColor:
    return QColor(hex_str)


# ── Fonts ────────────────────────────────────────────────────────────────────
_FONT_DIR = Path(__file__).parent / "fonts"


def _load_fonts():
    for fname in ["ProximaNova-Light.ttf", "ProximaNova-Regular.ttf",
                  "ProximaNova-Semibold.ttf", "Lato-Black.ttf"]:
        p = _FONT_DIR / fname
        if p.exists():
            QFontDatabase.addApplicationFont(str(p))


def _f(family: str, size: int, weight=QFont.Weight.Normal, italic=False) -> QFont:
    fnt = QFont(family, size)
    fnt.setWeight(weight)
    fnt.setItalic(italic)
    return fnt


def F_BODY(size=13):  return _f("Proxima Nova", size)
def F_SEMIBOLD(size): return _f("Proxima Nova", size, QFont.Weight.DemiBold)
def F_LABEL(size=10): return _f("Proxima Nova", size, QFont.Weight.Bold)
def F_MONO(size=11):  return _f("SF Mono", size)
def F_WORDMARK():     return _f("Lato", 15, QFont.Weight.Black)


# ── Stylesheet ─────────────────────────────────────────────────────────────────
def _build_app_qss() -> str:
    bg = _th_bg(); surface = _th_surface(); s2 = _th_surface2()
    ink = _th_ink(); stone = _th_stone(); mist = _th_mist(); graphite = _th_graphite()
    s_hover = _th_surface_hover(); s_pressed = _th_surface_pressed()
    ink_dis = _th_ink_disabled(); teal_link = _th_teal_link(); teal_wash = _th_teal_wash()
    return f"""
QWidget {{
    font-family: "Proxima Nova", "Trebuchet MS", Arial, sans-serif;
    font-size: 13px; color: {ink}; background-color: transparent;
}}
QMainWindow {{ background-color: {bg}; color: {ink}; }}
QMainWindow > QWidget {{ background-color: transparent; color: {ink}; }}
QDialog, QDialog > QWidget {{ background-color: {surface}; color: {ink}; }}

QScrollArea, QScrollArea > QWidget > QWidget {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 6px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {mist}; border-radius: 3px; min-height: 20px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}
QScrollBar:horizontal {{ background: transparent; height: 6px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: {mist}; border-radius: 3px; min-width: 20px; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: none; }}

QLabel {{ color: {ink}; background: transparent; }}

QPushButton {{
    background: {s2}; color: {ink}; border: 1px solid {TEAL_PALE};
    border-radius: 4px; padding: 5px 12px; font-size: 12px;
}}
QPushButton:hover    {{ background: {s_hover};   border-color: {TEAL_MID}; }}
QPushButton:pressed  {{ background: {s_pressed}; border-color: {TEAL}; }}
QPushButton:disabled {{ color: {ink_dis}; background: {s2}; border-color: {mist}; }}

QPushButton#primary {{
    background: {TEAL}; color: white; border: none; border-radius: 4px;
    padding: 6px 14px; font-weight: 600; font-size: 12px;
}}
QPushButton#primary:hover    {{ background: {TEAL_DEEP}; color: white; }}
QPushButton#primary:pressed  {{ background: {TEAL_DEEP}; color: white; }}
QPushButton#primary:disabled {{ background: {TEAL_SOFT}; color: {stone}; }}

QPushButton#ghost {{
    background: transparent; color: {ink}; border: 1px solid {TEAL_PALE};
    border-radius: 4px; padding: 5px 12px; font-size: 12px;
}}
QPushButton#ghost:hover  {{ background: {teal_wash}; border-color: {TEAL_MID}; }}
QPushButton#ghost:pressed {{ background: {TEAL_PALE}; border-color: {TEAL}; }}

QPushButton#icon-btn {{
    background: transparent; color: {graphite}; border: none;
    border-radius: 11px; padding: 0px;
}}
QPushButton#icon-btn:hover   {{ background: {teal_wash}; color: {TEAL_DEEP}; }}
QPushButton#icon-btn:pressed {{ background: {TEAL_PALE}; color: {TEAL}; }}

QPushButton#link {{
    background: transparent; color: {teal_link}; border: none; padding: 0;
    font-size: 11px; text-decoration: underline;
}}
QPushButton#link:hover {{ color: {TEAL}; }}

QLineEdit {{
    background: {surface}; color: {ink}; border: 1px solid {TEAL_PALE};
    border-radius: 4px; padding: 4px 8px; font-size: 13px;
    selection-background-color: {TEAL_PALE}; selection-color: {ink};
}}
QLineEdit:focus {{ border: 2px solid {TEAL_MID}; }}
QLineEdit:disabled {{ color: {stone}; background: {s2}; border-color: {mist}; }}

QSpinBox {{
    background: {surface}; color: {ink}; border: 1px solid {TEAL_PALE};
    border-radius: 4px; padding: 2px 6px;
}}
QSpinBox:focus {{ border: 2px solid {TEAL_MID}; }}

QComboBox {{
    background: {surface}; color: {ink}; border: 1px solid {TEAL_PALE};
    border-radius: 4px; padding: 4px 8px; min-height: 26px;
}}
QComboBox:focus {{ border: 2px solid {TEAL_MID}; }}
QComboBox:disabled {{ color: {stone}; background: {s2}; border-color: {mist}; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox QAbstractItemView {{
    background: {surface}; color: {ink}; border: 1px solid {TEAL_PALE};
    border-radius: 4px; selection-background-color: {teal_wash};
    selection-color: {ink}; outline: none; padding: 2px;
}}

QCheckBox {{ color: {ink}; spacing: 6px; }}

QTreeWidget {{
    background: {s2}; color: {ink}; border: 1px solid {TEAL_PALE};
    border-radius: 4px; outline: none;
}}
QTreeWidget::item {{ color: {ink}; padding: 3px 4px; min-height: 22px; }}
QTreeWidget::item:hover    {{ background: {teal_wash}; }}
QTreeWidget::item:selected {{ background: {TEAL}; color: white; }}

QMenu {{ background: {surface}; color: {ink}; border: 1px solid {mist};
    border-radius: 4px; padding: 4px 0; }}
QMenu::item {{ color: {ink}; padding: 6px 20px 6px 12px; font-size: 13px; }}
QMenu::item:selected  {{ background: {teal_wash}; }}

QMessageBox {{ background: {surface}; color: {ink}; }}
QMessageBox QLabel {{ color: {ink}; background: transparent; }}
QMessageBox QPushButton {{ min-width: 72px; min-height: 28px; }}

QToolTip {{ background: {surface}; color: {ink}; border: 1px solid {mist};
    border-radius: 4px; padding: 4px 8px; font-size: 11px; }}
"""


# ── Helpers ────────────────────────────────────────────────────────────────────
def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def _fmt_duration(secs: float) -> str:
    secs = max(0, int(secs))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60}s"
    h = secs // 3600
    m = (secs % 3600) // 60
    return f"{h}h {m}m"


def _reveal_in_finder(path: str) -> None:
    try:
        subprocess.run(["open", "-R", path], check=False)
    except Exception:
        pass


def _open_path(path: str) -> None:
    try:
        subprocess.run(["open", path], check=False)
    except Exception:
        pass


def unique_disk_path(directory: str, name: str) -> str:
    """Return a path in `directory` for `name` that does not collide with an
    already-completed file on disk. A leftover .part is left alone so a stale
    partial can resume. Mirrors the planner's in-batch de-dup, for disk."""
    final = os.path.join(directory, name)
    if not os.path.exists(final):
        return final
    stem, dot, ext = name.partition(".")
    base, suffix = (stem, "." + ext) if dot else (name, "")
    i = 1
    while True:
        cand = os.path.join(directory, f"{base} ({i}){suffix}")
        if not os.path.exists(cand):
            return cand
        i += 1


# ── DownloadWorker (mirror of Uplift's UploadWorker, inverted) ──────────────────

class DownloadWorker:
    MAX_RETRIES = 5
    _STATE_SAVE_INTERVAL = 2.0  # seconds between bytes_downloaded persists

    def __init__(self, entry: DownloadEntry, state: StateManager,
                 pq: queue.Queue, stop_event: threading.Event,
                 bucket: drivelib.TokenBucket,
                 quota_fallback: bool, quota_cleanup: bool,
                 verify: bool):
        self._entry = entry
        self._state = state
        self._pq = pq
        self._stop = stop_event
        self._bucket = bucket
        self._quota_fallback = quota_fallback
        self._quota_cleanup = quota_cleanup
        self._verify = verify
        self._last_save = 0.0

    def _countdown_retry(self, entry_id: str, retry_count: int) -> bool:
        import random
        wait = int(min(2 ** (retry_count - 1), 16) + random.uniform(0, 1.5))
        wait = max(1, wait)
        for remaining in range(wait, 0, -1):
            if self._stop.is_set():
                return False
            self._pq.put(("status", entry_id,
                          f"Network error — retrying in {remaining}s  "
                          f"(attempt {retry_count}/{self.MAX_RETRIES})"))
            time.sleep(1)
        return not self._stop.is_set()

    def _progress_cb(self, written: int) -> None:
        self._pq.put(("progress", self._entry.id, written))
        now = time.monotonic()
        if now - self._last_save >= self._STATE_SAVE_INTERVAL:
            self._last_save = now
            self._state.update(self._entry.id, bytes_downloaded=written)

    def run(self):
        entry = self._entry
        entry_id = entry.id
        partial = entry.partial_path()
        try:
            self._pq.put(("status", entry_id, "Connecting…"))
            if not entry.account_id:
                raise RuntimeError("No account selected — connect a Google "
                                   "Drive account in Accounts.")
            session = drivelib.build_authed_session(entry.account_id)

            if self._stop.is_set():
                self._pq.put(("cancelled", entry_id, None))
                return

            os.makedirs(os.path.dirname(entry.local_path) or ".", exist_ok=True)
            self._state.update(entry_id, status=STATUS_IN_PROGRESS)
            self._pq.put(("status", entry_id, "Downloading…"))

            written = self._download_with_retries(session, entry, partial)
            if written is None:   # paused/cancelled — message already sent
                return

            # ── Verify ──────────────────────────────────────────────────────
            if self._verify and not entry.is_workspace_export:
                self._pq.put(("verifying", entry_id, None))
                ok, reason = drivelib.verify_file(
                    partial, entry.file_size, entry.md5_checksum)
                if not ok:
                    try:
                        os.remove(partial)
                    except OSError:
                        pass
                    self._state.update(entry_id, status=STATUS_FAILED,
                                       error=f"Verification failed: {reason}",
                                       bytes_downloaded=0)
                    self._pq.put(("error", entry_id, f"Verification failed: {reason}"))
                    return

            # ── Atomic move .part -> final ──────────────────────────────────
            final = entry.local_path
            if os.path.exists(final):
                final = unique_disk_path(os.path.dirname(final),
                                         os.path.basename(final))
            os.replace(partial, final)
            final_size = os.path.getsize(final)
            self._state.update(entry_id, status=STATUS_COMPLETED,
                               local_path=final, bytes_downloaded=final_size,
                               completed_at=datetime.now(timezone.utc).isoformat())
            self._pq.put(("done", entry_id, final))

        except StopRequested:
            disk = os.path.getsize(partial) if os.path.exists(partial) else 0
            self._state.update(entry_id, status=STATUS_PAUSED,
                               bytes_downloaded=disk)
            self._pq.put(("cancelled", entry_id, None))
        except drivelib.DownloadDisabled as e:
            self._state.update(entry_id, status=STATUS_FAILED, error=str(e))
            self._pq.put(("error", entry_id, f"Download disabled: {e}"))
        except OSError as e:
            msg = self._friendly_oserror(e)
            disk = os.path.getsize(partial) if os.path.exists(partial) else 0
            self._state.update(entry_id, status=STATUS_FAILED, error=msg,
                               bytes_downloaded=disk)
            self._pq.put(("error", entry_id, msg))
        except Exception as e:
            self._state.update(entry_id, status=STATUS_FAILED, error=str(e))
            self._pq.put(("error", entry_id, str(e)))

    def _download_with_retries(self, session, entry, partial):
        """Drive stream_download with retry/backoff and quota fallback.

        Returns total bytes written, or None if paused/cancelled. If a previous
        run left a quota copy (`entry.quota_copy_id`), it is reused so the copy
        download resumes via Range instead of re-copying from scratch."""
        retry_count = 0
        download_id = entry.drive_file_id
        download_rk = entry.resource_key
        used_copy_id = None
        # Resume a copy made on an earlier run (quota-locked originals can't be
        # resumed directly, but the copy can).
        if entry.quota_copy_id:
            used_copy_id = entry.quota_copy_id
            download_id = used_copy_id
            download_rk = None
            self._pq.put(("status", entry.id, "Resuming copy…"))
        while True:
            try:
                written = drivelib.stream_download(
                    session, download_id, partial, entry.file_size,
                    resource_key=download_rk, progress_cb=self._progress_cb,
                    stop_event=self._stop, bucket=self._bucket,
                    export_mime=entry.export_mime)
                if used_copy_id and self._quota_cleanup:
                    self._cleanup_copy(entry.account_id, used_copy_id)
                    self._state.update(entry.id, quota_copy_id=None)
                return written
            except StopRequested:
                disk = os.path.getsize(partial) if os.path.exists(partial) else 0
                self._state.update(entry.id, status=STATUS_PAUSED,
                                   bytes_downloaded=disk)
                self._pq.put(("cancelled", entry.id, None))
                return None
            except drivelib.QuotaExceeded:
                if not self._quota_fallback:
                    raise RuntimeError(
                        "Download quota exceeded for this file. Enable the "
                        "quota fallback to copy it into your Drive first.")
                self._pq.put(("quota_fallback", entry.id, None))
                self._pq.put(("status", entry.id,
                              "Quota exceeded — copying to your Drive…"))
                service = drive_accounts.build_thread_service(entry.account_id)
                used_copy_id = drivelib.copy_for_quota(
                    service, entry.drive_file_id, entry.resource_key,
                    name_hint=entry.file_name)
                # Persist the copy id so a later resume reuses it.
                self._state.update(entry.id, used_quota_fallback=True,
                                   quota_copy_id=used_copy_id)
                if os.path.exists(partial):  # copy is a different object
                    try:
                        os.remove(partial)
                    except OSError:
                        pass
                download_id = used_copy_id
                download_rk = None
                self._pq.put(("status", entry.id, "Downloading copy…"))
            except (drivelib.DownloadDisabled, _requests.HTTPError):
                # A stored copy that no longer exists (deleted out from under us):
                # discard it and re-copy from the original.
                if used_copy_id and download_id == used_copy_id \
                        and entry.quota_copy_id and self._quota_fallback:
                    self._state.update(entry.id, quota_copy_id=None)
                    if os.path.exists(partial):
                        try:
                            os.remove(partial)
                        except OSError:
                            pass
                    used_copy_id = None
                    download_id = entry.drive_file_id
                    download_rk = entry.resource_key
                    entry.quota_copy_id = None
                    self._pq.put(("status", entry.id, "Copy missing — retrying…"))
                    continue
                raise
            except (_requests.exceptions.RequestException, drivelib.TransientHTTPError,
                    ConnectionError, TimeoutError, socket.timeout, socket.error) as e:
                retry_count += 1
                if retry_count > self.MAX_RETRIES:
                    raise RuntimeError(f"Network error after "
                                       f"{self.MAX_RETRIES} retries: {e}")
                self._pq.put(("retrying", entry.id, retry_count))
                if not self._countdown_retry(entry.id, retry_count):
                    disk = os.path.getsize(partial) if os.path.exists(partial) else 0
                    self._state.update(entry.id, status=STATUS_PAUSED,
                                       bytes_downloaded=disk)
                    self._pq.put(("cancelled", entry.id, None))
                    return None

    def _cleanup_copy(self, account_id: str, copy_id: str) -> None:
        try:
            service = drive_accounts.build_thread_service(account_id)
            drivelib.delete_file(service, copy_id)
        except Exception:
            pass

    @staticmethod
    def _friendly_oserror(e: OSError) -> str:
        import errno
        if e.errno == errno.ENOSPC:
            return "Disk full — free up space and retry."
        if e.errno in (errno.EACCES, errno.EPERM):
            return f"Permission denied: {e.filename or ''}"
        return str(e)


# ── ResolveWorker — metadata fetch + folder planning (off the UI thread) ────────

class ResolveWorker:
    """Resolves a pasted link / picked item into a list of DownloadEntry objects.

    Pushes ("resolve_status"|"resolve_done"|"resolve_error", token, payload).
    """

    def __init__(self, token: str, file_id: str, resource_key, kind_hint: str,
                 account_id: str, destination_dir: str, workspace_export: bool,
                 preview: bool, pq: queue.Queue, url: str = ""):
        self._token = token
        self._file_id = file_id
        self._rk = resource_key
        self._kind_hint = kind_hint
        self._account_id = account_id
        self._dest = destination_dir
        self._workspace_export = workspace_export
        self._preview = preview
        self._pq = pq
        self._url = url

    def run(self):
        tok = self._token
        try:
            self._pq.put(("resolve_status", tok, "Reading link…"))
            service = drive_accounts.build_thread_service(self._account_id)
            meta = _with_retry(drivelib.get_metadata, service, self._file_id, self._rk)
            if meta.get("trashed"):
                self._pq.put(("resolve_error", tok,
                              f"'{meta.get('name', 'item')}' is in the trash."))
                return

            # Follow a pasted shortcut to its target.
            if drivelib.is_shortcut(meta):
                target_id = (meta.get("shortcutDetails") or {}).get("targetId")
                if not target_id:
                    self._pq.put(("resolve_error", tok,
                                  "This shortcut has no resolvable target."))
                    return
                meta = _with_retry(drivelib.get_metadata, service, target_id, None)
                if meta.get("trashed"):
                    self._pq.put(("resolve_error", tok,
                                  "The shortcut's target is in the trash."))
                    return

            group_id = meta["id"]
            if drivelib.is_folder(meta):
                payload = self._resolve_folder(service, meta, group_id)
            else:
                payload = self._resolve_file(meta, group_id)
            if payload is None:
                return
            payload["preview"] = self._preview
            self._pq.put(("resolve_done", tok, payload))
        except drivelib.DownloadDisabled as e:
            self._pq.put(("resolve_error", tok, f"Download disabled: {e}"))
        except Exception as e:
            self._pq.put(("resolve_error", tok, str(e)))

    def _resolve_file(self, meta: dict, group_id: str):
        if not drivelib.can_download(meta):
            self._pq.put(("resolve_error", self._token,
                          f"'{meta.get('name')}' cannot be downloaded "
                          "(the owner disabled downloads)."))
            return None
        name = drivelib.sanitize_filename(meta.get("name", "download"))
        export_mime = None
        is_ws = drivelib.is_workspace_doc(meta)
        if is_ws:
            target = drivelib.WORKSPACE_EXPORT_FORMATS.get(meta.get("mimeType", ""))
            if not target:
                self._pq.put(("resolve_error", self._token,
                              f"'{meta.get('name')}' is a Google Workspace file "
                              "with no supported export format."))
                return None
            export_mime, ext = target
            if not name.lower().endswith(ext):
                name = name + ext
        os.makedirs(self._dest, exist_ok=True)
        local = unique_disk_path(self._dest, name)
        entry = DownloadEntry.new(
            drive_file_id=meta["id"], file_name=os.path.basename(local),
            file_size=drivelib.meta_size(meta), local_path=local,
            account_id=self._account_id, resource_key=self._rk,
            mime_type=meta.get("mimeType", ""),
            md5_checksum=meta.get("md5Checksum"),
            group_id=group_id, group_name=os.path.basename(local),
            job_id=self._token, is_workspace_export=is_ws, export_mime=export_mime)
        return {
            "kind": "file", "group_name": os.path.basename(local),
            "entries": [entry], "total_size": entry.file_size,
            "skipped": [], "n_files": 1, "job_id": self._token,
            "destination": self._dest, "dir_paths": [],
            "file_id": meta["id"], "resource_key": self._rk, "url": self._url,
            "account_id": self._account_id,
        }

    def _resolve_folder(self, service, meta: dict, group_id: str):
        self._pq.put(("resolve_status", self._token, "Scanning folder tree…"))

        def lister(fid, rk):
            return _with_retry(drivelib.list_folder_children, service, fid, rk)

        def meta_resolver(fid, rk):
            return _with_retry(drivelib.get_metadata, service, fid, rk)

        plan = drivelib.plan_folder_tree(
            meta, lister, workspace_export=self._workspace_export,
            get_meta=meta_resolver)
        root_name = meta.get("name", "folder")
        entries = []
        for t in plan.file_tasks:
            local = os.path.join(self._dest, t.rel_path)
            entry = DownloadEntry.new(
                drive_file_id=t.file_id, file_name=t.name, file_size=t.size,
                local_path=local, account_id=self._account_id,
                resource_key=t.resource_key, mime_type=t.mime_type,
                md5_checksum=t.md5_checksum, group_id=group_id,
                group_name=root_name, rel_path=t.rel_path, job_id=self._token,
                is_workspace_export=t.is_workspace_export, export_mime=t.export_mime)
            entries.append(entry)
        return {
            "kind": "folder", "group_name": root_name, "entries": entries,
            "total_size": plan.total_size, "skipped": plan.skipped,
            "n_files": plan.n_files, "job_id": self._token,
            "dir_paths": plan.dir_paths, "destination": self._dest,
            "file_id": meta["id"], "resource_key": self._rk, "url": self._url,
            "account_id": self._account_id,
        }


# ── AnonResolveWorker — header probe for public files (no OAuth) ─────────────────

class AnonResolveWorker:
    """Resolves a public Drive link for anonymous download.

    Sends a GET with stream=True, reads only the response headers (then closes
    without reading the body) to determine the filename and size. The actual
    download is a fresh request from AnonDownloadWorker.
    """

    def __init__(self, token: str, file_id: str, resource_key,
                 destination: str, pq: queue.Queue, url: str = ""):
        self._token = token
        self._file_id = file_id
        self._rk = resource_key
        self._dest = destination
        self._pq = pq
        self._url = url

    def run(self):
        tok = self._token
        try:
            self._pq.put(("resolve_status", tok, "Checking public link…"))

            params: dict = {"id": self._file_id, "export": "download", "confirm": "t"}
            headers: dict[str, str] = {}
            if self._rk:
                params["resourcekey"] = self._rk
                headers["X-Goog-Drive-Resource-Keys"] = f"{self._file_id}/{self._rk}"

            session = _requests.Session()
            resp = session.get(drivelib.ANON_DOWNLOAD_URL, params=params,
                               headers=headers, stream=True, timeout=(30, 60))
            resp.close()

            if resp.status_code == 403:
                self._pq.put(("resolve_error", tok,
                    "This file is not publicly shared, or anonymous download was "
                    "blocked by Google. Connect a Google account to download it."))
                return

            ct = resp.headers.get("Content-Type", "")
            if "text/html" in ct:
                self._pq.put(("resolve_error", tok,
                    "This file is not publicly shared, or anonymous download was "
                    "blocked by Google. Connect a Google account to download it."))
                return

            if resp.status_code not in (200, 206):
                self._pq.put(("resolve_error", tok,
                    f"Server returned HTTP {resp.status_code}."))
                return

            # Derive filename from Content-Disposition; fall back to <id>.download
            cd = resp.headers.get("Content-Disposition", "")
            raw_name = drivelib.parse_content_disposition(cd)
            if not raw_name:
                raw_name = f"{self._file_id}.download"
            filename = drivelib.sanitize_filename(raw_name)

            try:
                file_size = int(resp.headers.get("Content-Length", 0) or 0)
            except (TypeError, ValueError):
                file_size = 0

            os.makedirs(self._dest, exist_ok=True)
            local = unique_disk_path(self._dest, filename)
            entry = DownloadEntry.new(
                drive_file_id=self._file_id,
                file_name=os.path.basename(local),
                file_size=file_size,
                local_path=local,
                account_id="",
                resource_key=self._rk,
                group_id=self._file_id,
                group_name=os.path.basename(local),
                job_id=tok,
                is_anonymous=True,
            )
            payload = {
                "kind": "file",
                "group_name": entry.file_name,
                "entries": [entry],
                "total_size": file_size,
                "skipped": [],
                "n_files": 1,
                "job_id": tok,
                "destination": self._dest,
                "dir_paths": [],
                "file_id": self._file_id,
                "resource_key": self._rk,
                "url": self._url,
                "account_id": "",
                "is_anonymous": True,
            }
            self._pq.put(("resolve_done", tok, payload))

        except Exception as e:
            self._pq.put(("resolve_error", tok, str(e)))


# ── AnonDownloadWorker — streams a public file without OAuth ──────────────────────

class AnonDownloadWorker:
    """Downloads a public Google Drive file anonymously.

    Reuses the same streaming / resume / bandwidth / verify primitives as
    DownloadWorker. Skips quota-fallback and Workspace export (neither is
    possible without an API session). Best-effort: if Google blocks the
    download, fails with a clear actionable message.
    """
    MAX_RETRIES = 3
    _STATE_SAVE_INTERVAL = 2.0

    def __init__(self, entry: DownloadEntry, state: StateManager,
                 pq: queue.Queue, stop_event: threading.Event,
                 bucket: drivelib.TokenBucket, verify: bool):
        self._entry = entry
        self._state = state
        self._pq = pq
        self._stop = stop_event
        self._bucket = bucket
        self._verify = verify
        self._last_save = 0.0

    def _progress_cb(self, written: int) -> None:
        self._pq.put(("progress", self._entry.id, written))
        now = time.monotonic()
        if now - self._last_save >= self._STATE_SAVE_INTERVAL:
            self._last_save = now
            self._state.update(self._entry.id, bytes_downloaded=written)

    def run(self):
        entry = self._entry
        entry_id = entry.id
        partial = entry.partial_path()
        try:
            self._pq.put(("status", entry_id, "Connecting…"))
            os.makedirs(os.path.dirname(entry.local_path) or ".", exist_ok=True)
            self._state.update(entry_id, status=STATUS_IN_PROGRESS)
            self._pq.put(("status", entry_id, "Downloading…"))

            written = self._download_with_retries(entry, partial)
            if written is None:
                return

            # Verify by size; md5 is unavailable without the Drive API
            if self._verify and entry.file_size > 0:
                self._pq.put(("verifying", entry_id, None))
                ok, reason = drivelib.verify_file(partial, entry.file_size)
                if not ok:
                    try:
                        os.remove(partial)
                    except OSError:
                        pass
                    self._state.update(entry_id, status=STATUS_FAILED,
                                       error=f"Verification failed: {reason}",
                                       bytes_downloaded=0)
                    self._pq.put(("error", entry_id, f"Verification failed: {reason}"))
                    return

            final = entry.local_path
            if os.path.exists(final):
                final = unique_disk_path(os.path.dirname(final),
                                         os.path.basename(final))
            os.replace(partial, final)
            final_size = os.path.getsize(final)
            self._state.update(entry_id, status=STATUS_COMPLETED,
                               local_path=final, bytes_downloaded=final_size,
                               completed_at=datetime.now(timezone.utc).isoformat())
            self._pq.put(("done", entry_id, final))

        except StopRequested:
            disk = os.path.getsize(partial) if os.path.exists(partial) else 0
            self._state.update(entry_id, status=STATUS_PAUSED, bytes_downloaded=disk)
            self._pq.put(("cancelled", entry_id, None))

        except AnonDownloadBlocked:
            msg = ("This file is not publicly shared, or anonymous download was "
                   "blocked by Google. Connect a Google account to download it.")
            self._state.update(entry_id, status=STATUS_FAILED, error=msg)
            self._pq.put(("error", entry_id, msg))

        except OSError as e:
            msg = DownloadWorker._friendly_oserror(e)
            disk = os.path.getsize(partial) if os.path.exists(partial) else 0
            self._state.update(entry_id, status=STATUS_FAILED, error=msg,
                               bytes_downloaded=disk)
            self._pq.put(("error", entry_id, msg))

        except Exception as e:
            self._state.update(entry_id, status=STATUS_FAILED, error=str(e))
            self._pq.put(("error", entry_id, str(e)))

    def _download_with_retries(self, entry, partial):
        retry_count = 0
        while True:
            try:
                return drivelib.download_anonymous(
                    entry.drive_file_id, partial,
                    resource_key=entry.resource_key,
                    progress_cb=self._progress_cb,
                    stop_event=self._stop,
                    bucket=self._bucket)
            except StopRequested:
                disk = os.path.getsize(partial) if os.path.exists(partial) else 0
                self._state.update(entry.id, status=STATUS_PAUSED,
                                   bytes_downloaded=disk)
                self._pq.put(("cancelled", entry.id, None))
                return None
            except AnonDownloadBlocked:
                raise
            except (_requests.exceptions.RequestException, drivelib.TransientHTTPError,
                    ConnectionError, TimeoutError, socket.timeout, socket.error) as e:
                retry_count += 1
                if retry_count > self.MAX_RETRIES:
                    raise RuntimeError(
                        f"Network error after {self.MAX_RETRIES} retries: {e}")
                self._pq.put(("retrying", entry.id, retry_count))
                wait = max(1, 2 ** (retry_count - 1))
                for remaining in range(wait, 0, -1):
                    if self._stop.is_set():
                        disk = os.path.getsize(partial) if os.path.exists(partial) else 0
                        self._state.update(entry.id, status=STATUS_PAUSED,
                                           bytes_downloaded=disk)
                        self._pq.put(("cancelled", entry.id, None))
                        return None
                    self._pq.put(("status", entry.id,
                                  f"Network error — retrying in {remaining}s  "
                                  f"(attempt {retry_count}/{self.MAX_RETRIES})"))
                    time.sleep(1)


# ── DropboxResolveWorker ──────────────────────────────────────────────────────

class DropboxResolveWorker:
    """Resolve a Dropbox shared link: list files and create DownloadEntry objects."""

    def __init__(self, token: str, shared_link_url: str, account_id: str,
                 destination: str, pq: queue.Queue, url: str = ""):
        self._token    = token
        self._link     = shared_link_url
        self._acct     = account_id
        self._dest     = destination
        self._pq       = pq
        self._url      = url

    def run(self):
        tok = self._token
        try:
            self._pq.put(("resolve_status", tok, "Reading Dropbox link…"))

            access = dropbox_accounts.get_access_token(self._acct)
            if not access:
                self._pq.put(("resolve_error", tok,
                    "Dropbox token missing. Reconnect the account in Accounts."))
                return

            from links import KIND_FOLDER as _KF
            # Detect folder vs file from URL pattern
            is_folder = ("/scl/fo/" in self._link or "/sh/" in self._link)

            if is_folder:
                self._pq.put(("resolve_status", tok, "Listing Dropbox folder…"))
                file_entries = dropbox_engine.list_shared_folder(access, self._link)
            else:
                probe = dropbox_engine.probe_shared_file(access, self._link)
                file_entries = [probe]

            if not file_entries:
                self._pq.put(("resolve_error", tok, "No files found in this Dropbox link."))
                return

            job_id    = tok
            group_id  = tok
            # Use last path segment of the link as group name, or single filename
            import re as _re
            if is_folder:
                m = _re.search(r"/([^/?]+)(?:\?|$)", self._link)
                group_name = m.group(1) if m else "Dropbox folder"
            else:
                group_name = dropbox_engine.sanitize_filename(file_entries[0].name)

            os.makedirs(self._dest, exist_ok=True)
            entries = []
            dir_paths = set()
            for fe in file_entries:
                # rel_path is like "/subfolder/file.mp4" — strip leading slash
                rel = fe.path_lower.lstrip("/") if fe.path_lower else fe.name
                parts = rel.split("/")
                safe_parts = [dropbox_engine.sanitize_filename(p) for p in parts]
                safe_rel = os.path.join(*safe_parts) if len(safe_parts) > 1 else safe_parts[0]

                local = os.path.join(self._dest, safe_rel)
                # Track sub-directories to mkdir
                if len(safe_parts) > 1:
                    dir_paths.add(os.path.dirname(local))

                entry = DownloadEntry.new(
                    drive_file_id=fe.path_lower,   # file path within folder
                    file_name=safe_parts[-1],
                    file_size=fe.size,
                    local_path=local,
                    account_id=self._acct,
                    group_id=group_id,
                    group_name=group_name,
                    rel_path=safe_rel,
                    job_id=job_id,
                    service=SERVICE_DROPBOX,
                    remote_url=self._link,
                )
                entries.append(entry)

            total_size = sum(fe.size for fe in file_entries)
            payload = {
                "kind": "folder" if is_folder else "file",
                "group_name": group_name,
                "entries": entries,
                "total_size": total_size,
                "skipped": [],
                "n_files": len(entries),
                "job_id": job_id,
                "destination": self._dest,
                "dir_paths": list(dir_paths),
                "file_id": self._link,
                "resource_key": None,
                "url": self._url,
                "account_id": self._acct,
                "service": SERVICE_DROPBOX,
            }
            self._pq.put(("resolve_done", tok, payload))

        except DropboxAuthError as e:
            self._pq.put(("resolve_error", tok, str(e)))
        except DropboxDownloadBlocked as e:
            self._pq.put(("resolve_error", tok, str(e)))
        except Exception as e:
            self._pq.put(("resolve_error", tok, str(e)))


# ── DropboxDownloadWorker ─────────────────────────────────────────────────────

class DropboxDownloadWorker:
    MAX_RETRIES        = 5
    _STATE_SAVE_INTERVAL = 2.0

    def __init__(self, entry: DownloadEntry, state: StateManager,
                 pq: queue.Queue, stop_event: threading.Event,
                 bucket: drivelib.TokenBucket, verify: bool):
        self._entry  = entry
        self._state  = state
        self._pq     = pq
        self._stop   = stop_event
        self._bucket = bucket
        self._verify = verify
        self._last_save = 0.0

    def _progress_cb(self, written: int) -> None:
        self._pq.put(("progress", self._entry.id, written))
        now = time.monotonic()
        if now - self._last_save >= self._STATE_SAVE_INTERVAL:
            self._last_save = now
            self._state.update(self._entry.id, bytes_downloaded=written)

    def run(self):
        entry    = self._entry
        entry_id = entry.id
        partial  = entry.partial_path()
        try:
            self._pq.put(("status", entry_id, "Connecting…"))
            os.makedirs(os.path.dirname(entry.local_path) or ".", exist_ok=True)
            self._state.update(entry_id, status=STATUS_IN_PROGRESS)

            access = dropbox_accounts.get_access_token(entry.account_id)
            if not access:
                raise DropboxAuthError(
                    "Dropbox token missing. Reconnect the account in Accounts.")

            self._pq.put(("status", entry_id, "Downloading…"))
            written = self._download_with_retries(entry, partial, access)
            if written is None:
                return

            if self._verify and entry.file_size > 0:
                self._pq.put(("verifying", entry_id, None))
                ok, reason = dropbox_engine.verify_file(partial, entry.file_size)
                if not ok:
                    try:
                        os.remove(partial)
                    except OSError:
                        pass
                    self._state.update(entry_id, status=STATUS_FAILED,
                                       error=f"Verification failed: {reason}",
                                       bytes_downloaded=0)
                    self._pq.put(("error", entry_id, f"Verification failed: {reason}"))
                    return

            final = entry.local_path
            if os.path.exists(final):
                final = unique_disk_path(os.path.dirname(final),
                                          os.path.basename(final))
            os.replace(partial, final)
            final_size = os.path.getsize(final)
            self._state.update(entry_id, status=STATUS_COMPLETED,
                               local_path=final, bytes_downloaded=final_size,
                               completed_at=datetime.now(timezone.utc).isoformat())
            self._pq.put(("done", entry_id, final))

        except StopRequested:
            disk = os.path.getsize(partial) if os.path.exists(partial) else 0
            self._state.update(entry_id, status=STATUS_PAUSED, bytes_downloaded=disk)
            self._pq.put(("cancelled", entry_id, None))
        except DropboxAuthError as e:
            self._state.update(entry_id, status=STATUS_FAILED, error=str(e))
            self._pq.put(("error", entry_id, str(e)))
        except DropboxDownloadBlocked as e:
            self._state.update(entry_id, status=STATUS_FAILED, error=str(e))
            self._pq.put(("error", entry_id, str(e)))
        except OSError as e:
            msg = DownloadWorker._friendly_oserror(e)
            disk = os.path.getsize(partial) if os.path.exists(partial) else 0
            self._state.update(entry_id, status=STATUS_FAILED, error=msg,
                               bytes_downloaded=disk)
            self._pq.put(("error", entry_id, msg))
        except Exception as e:
            self._state.update(entry_id, status=STATUS_FAILED, error=str(e))
            self._pq.put(("error", entry_id, str(e)))

    def _download_with_retries(self, entry, partial, access):
        retry_count = 0
        while True:
            try:
                return dropbox_engine.download_file(
                    access,
                    entry.remote_url,      # shared link (folder or file)
                    entry.drive_file_id,   # file path within folder (or "")
                    partial,
                    entry.file_size,
                    progress_cb=self._progress_cb,
                    stop_event=self._stop,
                    bucket=self._bucket,
                )
            except StopRequested:
                raise
            except DropboxAuthError:
                raise
            except DropboxDownloadBlocked:
                raise
            except DropboxRateLimited as e:
                retry_count += 1
                if retry_count > self.MAX_RETRIES:
                    raise RuntimeError(
                        f"Dropbox rate limit hit {self.MAX_RETRIES} times. Give it a few minutes.")
                wait = min(e.retry_after, 60)
                self._pq.put(("status", entry.id,
                               f"Rate limited — waiting {wait}s…"))
                for remaining in range(wait, 0, -1):
                    if self._stop.is_set():
                        raise StopRequested()
                    time.sleep(1)
            except (DropboxTransientError, _requests.exceptions.RequestException,
                    ConnectionError, TimeoutError) as e:
                retry_count += 1
                if retry_count > self.MAX_RETRIES:
                    raise RuntimeError(
                        f"Network error after {self.MAX_RETRIES} retries: {e}")
                self._pq.put(("retrying", entry.id, retry_count))
                wait = max(1, 2 ** (retry_count - 1))
                for remaining in range(wait, 0, -1):
                    if self._stop.is_set():
                        raise StopRequested()
                    self._pq.put(("status", entry.id,
                                   f"Network error — retrying in {remaining}s "
                                   f"(attempt {retry_count}/{self.MAX_RETRIES})"))
                    time.sleep(1)


# ── FrameioResolveWorker ──────────────────────────────────────────────────────

class FrameioResolveWorker:
    """Resolve a Frame.io public review link into downloadable assets."""

    def __init__(self, token: str, file_id: str, destination: str,
                 pq: queue.Queue, url: str = ""):
        self._token = token
        self._fid   = file_id    # presentation token or f.io URL
        self._dest  = destination
        self._pq    = pq
        self._url   = url

    def run(self):
        tok = self._token
        try:
            self._pq.put(("resolve_status", tok, "Reading Frame.io link…"))
            presentation = frameio_engine.resolve_review_link(self._fid)

            if not presentation.assets:
                self._pq.put(("resolve_error", tok,
                    "No downloadable assets found in this Frame.io review link.\n"
                    "The creator may have disabled downloads."))
                return

            group_name = frameio_engine.sanitize_filename(presentation.name)
            job_id     = tok
            os.makedirs(self._dest, exist_ok=True)

            entries = []
            dir_paths = set()
            for asset in presentation.assets:
                safe_rel = asset.rel_path or asset.name
                local = os.path.join(self._dest, safe_rel)
                if os.path.dirname(safe_rel):
                    dir_paths.add(os.path.dirname(local))

                entry = DownloadEntry.new(
                    drive_file_id=asset.asset_id,
                    file_name=asset.name,
                    file_size=asset.size,
                    local_path=local,
                    account_id="",
                    group_id=tok,
                    group_name=group_name,
                    rel_path=safe_rel,
                    job_id=job_id,
                    service=SERVICE_FRAMEIO,
                    remote_url=asset.download_url,
                )
                entries.append(entry)

            total_size = sum(a.size for a in presentation.assets)
            payload = {
                "kind": "folder" if len(entries) > 1 else "file",
                "group_name": group_name,
                "entries": entries,
                "total_size": total_size,
                "skipped": [],
                "n_files": len(entries),
                "job_id": job_id,
                "destination": self._dest,
                "dir_paths": list(dir_paths),
                "file_id": self._fid,
                "resource_key": None,
                "url": self._url,
                "account_id": "",
                "service": SERVICE_FRAMEIO,
            }
            self._pq.put(("resolve_done", tok, payload))

        except FrameioLinkExpired as e:
            self._pq.put(("resolve_error", tok, str(e)))
        except FrameioDownloadDisabled as e:
            self._pq.put(("resolve_error", tok, str(e)))
        except Exception as e:
            self._pq.put(("resolve_error", tok, str(e)))


# ── FrameioDownloadWorker ─────────────────────────────────────────────────────

class FrameioDownloadWorker:
    MAX_RETRIES        = 4
    _STATE_SAVE_INTERVAL = 2.0

    def __init__(self, entry: DownloadEntry, state: StateManager,
                 pq: queue.Queue, stop_event: threading.Event,
                 bucket: drivelib.TokenBucket, verify: bool):
        self._entry  = entry
        self._state  = state
        self._pq     = pq
        self._stop   = stop_event
        self._bucket = bucket
        self._verify = verify
        self._last_save = 0.0

    def _progress_cb(self, written: int) -> None:
        self._pq.put(("progress", self._entry.id, written))
        now = time.monotonic()
        if now - self._last_save >= self._STATE_SAVE_INTERVAL:
            self._last_save = now
            self._state.update(self._entry.id, bytes_downloaded=written)

    def run(self):
        entry    = self._entry
        entry_id = entry.id
        partial  = entry.partial_path()
        try:
            self._pq.put(("status", entry_id, "Connecting…"))
            os.makedirs(os.path.dirname(entry.local_path) or ".", exist_ok=True)
            self._state.update(entry_id, status=STATUS_IN_PROGRESS)
            self._pq.put(("status", entry_id, "Downloading…"))

            written = self._download_with_retries(entry, partial)
            if written is None:
                return

            if self._verify and entry.file_size > 0:
                self._pq.put(("verifying", entry_id, None))
                ok, reason = frameio_engine.verify_file(partial, entry.file_size)
                if not ok:
                    try:
                        os.remove(partial)
                    except OSError:
                        pass
                    self._state.update(entry_id, status=STATUS_FAILED,
                                       error=f"Verification failed: {reason}",
                                       bytes_downloaded=0)
                    self._pq.put(("error", entry_id, f"Verification failed: {reason}"))
                    return

            final = entry.local_path
            if os.path.exists(final):
                final = unique_disk_path(os.path.dirname(final),
                                          os.path.basename(final))
            os.replace(partial, final)
            final_size = os.path.getsize(final)
            self._state.update(entry_id, status=STATUS_COMPLETED,
                               local_path=final, bytes_downloaded=final_size,
                               completed_at=datetime.now(timezone.utc).isoformat())
            self._pq.put(("done", entry_id, final))

        except StopRequested:
            disk = os.path.getsize(partial) if os.path.exists(partial) else 0
            self._state.update(entry_id, status=STATUS_PAUSED, bytes_downloaded=disk)
            self._pq.put(("cancelled", entry_id, None))
        except (FrameioLinkExpired, FrameioDownloadDisabled) as e:
            self._state.update(entry_id, status=STATUS_FAILED, error=str(e))
            self._pq.put(("error", entry_id, str(e)))
        except OSError as e:
            msg = DownloadWorker._friendly_oserror(e)
            disk = os.path.getsize(partial) if os.path.exists(partial) else 0
            self._state.update(entry_id, status=STATUS_FAILED, error=msg,
                               bytes_downloaded=disk)
            self._pq.put(("error", entry_id, msg))
        except Exception as e:
            self._state.update(entry_id, status=STATUS_FAILED, error=str(e))
            self._pq.put(("error", entry_id, str(e)))

    def _download_with_retries(self, entry, partial):
        download_url = entry.remote_url
        retry_count  = 0
        while True:
            try:
                return frameio_engine.download_asset(
                    download_url, partial, entry.file_size,
                    progress_cb=self._progress_cb,
                    stop_event=self._stop,
                    bucket=self._bucket,
                )
            except StopRequested:
                raise
            except FrameioDownloadUrlExpired:
                # Re-resolve the presentation to get fresh URLs
                if retry_count > 0:
                    raise RuntimeError(
                        "Frame.io download URL expired and re-resolve also failed.")
                retry_count += 1
                self._pq.put(("status", entry.id, "Refreshing Frame.io link…"))
                try:
                    presentation = frameio_engine.resolve_review_link(entry.drive_file_id)
                    for asset in presentation.assets:
                        if asset.asset_id == entry.drive_file_id or asset.name == entry.file_name:
                            download_url = asset.download_url
                            self._state.update(entry.id, remote_url=download_url)
                            break
                except Exception as re_err:
                    raise RuntimeError(
                        f"Could not refresh Frame.io download URL: {re_err}")
                self._pq.put(("status", entry.id, "Resuming…"))
            except (FrameioTransientError, _requests.exceptions.RequestException,
                    ConnectionError, TimeoutError) as e:
                retry_count += 1
                if retry_count > self.MAX_RETRIES:
                    raise RuntimeError(
                        f"Network error after {self.MAX_RETRIES} retries: {e}")
                self._pq.put(("retrying", entry.id, retry_count))
                wait = max(1, 2 ** (retry_count - 1))
                for remaining in range(wait, 0, -1):
                    if self._stop.is_set():
                        raise StopRequested()
                    self._pq.put(("status", entry.id,
                                   f"Network error — retrying in {remaining}s "
                                   f"(attempt {retry_count}/{self.MAX_RETRIES})"))
                    time.sleep(1)


# ── Widgets ─────────────────────────────────────────────────────────────────────

class KToggle(QWidget):
    toggled = pyqtSignal(bool)

    def __init__(self, parent=None, on: bool = False):
        super().__init__(parent)
        self._on = on
        self._anim_x = 18.0 if on else 2.0
        self._target_x = self._anim_x
        self.setFixedSize(36, 20)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._timer = QTimer(self)
        self._timer.setInterval(12)
        self._timer.timeout.connect(self._tick)

    def is_on(self) -> bool:
        return self._on

    def _tick(self):
        diff = self._target_x - self._anim_x
        self._anim_x += diff * 0.35
        if abs(diff) < 0.5:
            self._anim_x = self._target_x
            self._timer.stop()
        self.update()

    def set(self, on: bool):
        self._on = on
        self._target_x = 18.0 if on else 2.0
        self._timer.start()

    def mousePressEvent(self, e):
        self._on = not self._on
        self._target_x = 18.0 if self._on else 2.0
        self._timer.start()
        self.toggled.emit(self._on)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pill = _c(_th_toggle_on()) if self._on else _c(_th_toggle_off())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(pill))
        p.drawRoundedRect(0, 2, 36, 16, 8, 8)
        p.setBrush(QBrush(_c(_th_toggle_knob())))
        p.setPen(QPen(QColor(0, 0, 0, 40), 0.5))
        p.drawEllipse(int(self._anim_x), 3, 14, 14)
        p.end()


class ElideLabel(QLabel):
    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self._full = text
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        super().setText(text)

    def setText(self, text: str):
        self._full = text
        self.setToolTip(text)
        self._update_elide()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._update_elide()

    def _update_elide(self):
        elided = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, max(self.width(), 0))
        super().setText(elided)


class PulsingDot(QWidget):
    def __init__(self, size=7, color=TEAL, parent=None):
        super().__init__(parent)
        self._color = _c(color)
        self._alpha = 255
        self._growing = False
        self.setFixedSize(size + 4, size + 4)
        self._size = size
        self._timer = QTimer(self)
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._pulse)
        self._timer.start()

    def set_color(self, color: str):
        self._color = _c(color)
        self.update()

    def _pulse(self):
        step = 8
        if self._growing:
            self._alpha = min(255, self._alpha + step)
            if self._alpha >= 255:
                self._growing = False
        else:
            self._alpha = max(80, self._alpha - step)
            if self._alpha <= 80:
                self._growing = True
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        c = QColor(self._color)
        c.setAlpha(self._alpha)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(c))
        p.drawEllipse(2, 2, self._size, self._size)
        p.end()


class GradientBar(QWidget):
    def __init__(self, pct: float = 0.0, height: int = 4, parent=None):
        super().__init__(parent)
        self._pct = pct
        self.setFixedHeight(height)
        self.setStyleSheet("background: transparent;")

    def set_pct(self, pct: float):
        self._pct = max(0.0, min(1.0, pct))
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(_c(_th_mist())))
        p.drawRoundedRect(0, 0, w, h, h / 2, h / 2)
        fill_w = int(w * self._pct)
        if fill_w > 0:
            grad = QLinearGradient(QPointF(0, 0), QPointF(fill_w, 0))
            grad.setColorAt(0, _c(TEAL))
            grad.setColorAt(1, _c(TEAL_SOFT))
            p.setBrush(QBrush(grad))
            p.drawRoundedRect(0, 0, fill_w, h, h / 2, h / 2)
        p.end()


def HDivider(color=None) -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.HLine)
    line.setFixedHeight(1)
    line.setStyleSheet(f"background: {color or _th_mist()}; border: none;")
    return line


def VDivider(color=None) -> QFrame:
    line = QFrame()
    line.setFrameShape(QFrame.Shape.VLine)
    line.setFixedWidth(1)
    line.setStyleSheet(f"background: {color or _th_mist()}; border: none;")
    return line


class TitleBar(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(48)
        self.setStyleSheet(
            f"background: {_th_bg()}; border-bottom: 1px solid {_th_mist()};")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 0, 20, 0)
        lay.setSpacing(0)

        self._wordmark = wordmark = QLabel("PUSHDOWN")
        wordmark.setFont(F_WORDMARK())
        wordmark.setStyleSheet(f"color: {_th_ink()};")
        lay.addWidget(wordmark)
        lay.addStretch()

        self._dot = PulsingDot(size=7, color=STONE)
        lay.addWidget(self._dot)
        lay.addSpacing(6)
        self._status_lbl = QLabel("Connecting…")
        self._status_lbl.setFont(F_BODY(12))
        self._status_lbl.setStyleSheet(f"color: {_th_graphite()};")
        lay.addWidget(self._status_lbl)
        lay.addSpacing(16)

        lay.addWidget(VDivider(), 0)
        lay.addSpacing(12)
        self._accounts_btn = QPushButton("Accounts")
        self._accounts_btn.setObjectName("link")
        self._accounts_btn.setFont(F_BODY(12))
        self._accounts_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        lay.addWidget(self._accounts_btn)
        lay.addSpacing(12)
        self._settings_btn = QPushButton("Settings")
        self._settings_btn.setObjectName("link")
        self._settings_btn.setFont(F_BODY(12))
        self._settings_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        lay.addWidget(self._settings_btn)

    def update_status(self, text: str, color: str = None, dot_color: str = None):
        self._status_lbl.setText(text)
        self._status_lbl.setStyleSheet(f"color: {color or _th_graphite()};")
        if dot_color:
            self._dot.set_color(dot_color)

    def refresh_theme(self):
        self.setStyleSheet(
            f"background: {_th_bg()}; border-bottom: 1px solid {_th_mist()};")
        self._wordmark.setStyleSheet(f"color: {_th_ink()};")


# ── FileRow (download) ──────────────────────────────────────────────────────────

class FileRow(QFrame):
    def __init__(self, parent, entry: DownloadEntry, cancel_cb, resume_cb, retry_cb):
        super().__init__(parent)
        self._entry_id = entry.id
        self._file_size = entry.file_size
        self._bytes = entry.bytes_downloaded
        self._rate_samples: deque = deque()
        self._rate = 0.0
        self._status = "queued"
        self._local_path = entry.local_path
        self._cancel_cb = cancel_cb
        self._resume_cb = resume_cb
        self._retry_cb = retry_cb

        self.setStyleSheet(
            f"QFrame {{ background: {_th_surface()}; "
            f"border-bottom: 1px solid {_th_mist()}; }}")
        main = QVBoxLayout(self)
        main.setContentsMargins(10, 6, 10, 2)
        main.setSpacing(0)

        row = QWidget()
        row.setStyleSheet("background: transparent;")
        rl = QHBoxLayout(row)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)

        disp = entry.rel_path or entry.file_name
        self._name_lbl = QLabel()
        self._name_lbl.setFont(F_MONO(12))
        self._name_lbl.setStyleSheet(f"color: {_th_ink()};")
        self._name_lbl.setFixedWidth(230)
        m = QFontMetrics(self._name_lbl.font())
        self._name_lbl.setText(m.elidedText(disp, Qt.TextElideMode.ElideMiddle, 230))
        self._name_lbl.setToolTip(disp)
        rl.addWidget(self._name_lbl)

        self._size_lbl = QLabel(_fmt_size(entry.file_size) if entry.file_size else "—")
        self._size_lbl.setFont(F_BODY(11))
        self._size_lbl.setStyleSheet(f"color: {_th_stone()};")
        self._size_lbl.setFixedWidth(64)
        self._size_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        rl.addWidget(self._size_lbl)

        self._bar = GradientBar(pct=0.0, height=4)
        rl.addWidget(self._bar, 1)

        self._stat_lbl = QLabel("queued")
        self._stat_lbl.setFont(F_SEMIBOLD(11))
        self._stat_lbl.setStyleSheet(f"color: {_th_stone()};")
        self._stat_lbl.setFixedWidth(48)
        self._stat_lbl.setFixedHeight(22)
        self._stat_lbl.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        rl.addWidget(self._stat_lbl)

        self._ctrl = QWidget()
        self._ctrl.setStyleSheet("background: transparent;")
        self._ctrl_lay = QHBoxLayout(self._ctrl)
        self._ctrl_lay.setContentsMargins(0, 0, 0, 0)
        self._ctrl_lay.setSpacing(3)
        rl.addWidget(self._ctrl)
        main.addWidget(row)

        self._stats_lbl = QLabel("—")
        self._stats_lbl.setFont(F_BODY(11))
        self._stats_lbl.setStyleSheet(f"color: {_th_stone()};")
        main.addWidget(self._stats_lbl)

        if entry.status == STATUS_IN_PROGRESS:
            self.set_downloading()
        elif entry.status == STATUS_PAUSED:
            self.set_paused()
        elif entry.status == STATUS_COMPLETED:
            self.set_done(entry.local_path)
        elif entry.status == STATUS_FAILED:
            self.set_failed(entry.error or "Unknown error")
        else:
            self._rebuild_ctrl("queued")

    def _icon_btn(self, text: str, tip: str = "") -> QPushButton:
        b = QPushButton(text)
        b.setObjectName("icon-btn")
        b.setFixedSize(22, 22)
        b.setFont(F_BODY(11))
        b.setToolTip(tip)
        b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        return b

    def _text_btn(self, text: str, tip: str = "") -> QPushButton:
        b = QPushButton(text)
        b.setFont(F_BODY(11))
        b.setFixedHeight(22)
        b.setToolTip(tip)
        b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        b.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {_th_ink()};"
            f" border: 1px solid {TEAL_PALE}; border-radius: 4px;"
            f" padding: 0px 8px; font-size: 11px; }}"
            f"QPushButton:hover {{ background: {_th_teal_wash()};"
            f" border-color: {TEAL_MID}; }}")
        return b

    def _rebuild_ctrl(self, status: str):
        self._status = status
        while self._ctrl_lay.count():
            item = self._ctrl_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        eid = self._entry_id
        if status == "queued":
            b = self._icon_btn("✕", "Remove")
            b.clicked.connect(lambda: self._cancel_cb(eid))
            self._ctrl_lay.addWidget(b)
        elif status in ("downloading", "in_progress"):
            b1 = self._icon_btn("⏸︎", "Pause")
            b1.clicked.connect(lambda: self._cancel_cb(eid))
            b2 = self._icon_btn("✕", "Remove")
            b2.clicked.connect(lambda: self._cancel_cb(eid))
            self._ctrl_lay.addWidget(b1)
            self._ctrl_lay.addWidget(b2)
        elif status == "paused":
            b1 = self._icon_btn("▶︎", "Resume")
            b1.clicked.connect(lambda: self._resume_cb(eid))
            b2 = self._icon_btn("✕", "Remove")
            b2.clicked.connect(lambda: self._cancel_cb(eid))
            self._ctrl_lay.addWidget(b1)
            self._ctrl_lay.addWidget(b2)
        elif status == "failed":
            b1 = self._icon_btn("↺", "Retry")
            b1.clicked.connect(lambda: self._retry_cb(eid))
            b2 = self._icon_btn("✕", "Remove")
            b2.clicked.connect(lambda: self._cancel_cb(eid))
            self._ctrl_lay.addWidget(b1)
            self._ctrl_lay.addWidget(b2)
        elif status == "done":
            b1 = self._text_btn("Reveal", "Reveal in Finder")
            b1.clicked.connect(lambda: _reveal_in_finder(self._local_path))
            b2 = self._text_btn("Open", "Open file")
            b2.clicked.connect(lambda: _open_path(self._local_path))
            self._ctrl_lay.addWidget(b1)
            self._ctrl_lay.addWidget(b2)
        elif status == "pausing":
            b = self._icon_btn("✕", "Cancel")
            b.clicked.connect(lambda: self._cancel_cb(eid))
            self._ctrl_lay.addWidget(b)

    def _refresh_stats(self):
        done = _fmt_size(self._bytes)
        if self._file_size > 0:
            total = _fmt_size(self._file_size)
            pct = int(self._bytes / self._file_size * 100)
            if self._rate > 1024:
                rate = _fmt_size(self._rate) + "/s"
                remaining = (self._file_size - self._bytes) / self._rate
                eta = _fmt_duration(remaining)
                self._stats_lbl.setText(
                    f"{done} / {total} ({pct}%) — {rate} — ~{eta}")
            else:
                self._stats_lbl.setText(f"{done} / {total} ({pct}%)")
            self._bar.set_pct(self._bytes / self._file_size)
        else:
            rate = (_fmt_size(self._rate) + "/s") if self._rate > 1024 else ""
            self._stats_lbl.setText(f"{done} downloaded" +
                                    (f" — {rate}" if rate else ""))

    def update_progress(self, written: int):
        now = time.monotonic()
        self._bytes = written if self._file_size <= 0 else min(written, self._file_size)
        self._rate_samples.append((now, self._bytes))
        cutoff = now - 8.0
        while self._rate_samples and self._rate_samples[0][0] < cutoff:
            self._rate_samples.popleft()
        if len(self._rate_samples) >= 2:
            t0, b0 = self._rate_samples[0]
            t1, b1 = self._rate_samples[-1]
            dt = t1 - t0
            if dt > 0.2:
                self._rate = (b1 - b0) / dt
        self._refresh_stats()

    def set_status(self, text: str):
        self._stats_lbl.setText(text)
        self._stats_lbl.setStyleSheet(f"color: {_th_stone()};")

    def set_retrying(self, attempt: int):
        self._stats_lbl.setText(f"Retrying ({attempt}/5)…")
        self._stats_lbl.setStyleSheet(f"color: {_th_yellow()};")

    def set_quota_fallback(self):
        self._stat_lbl.setText("copy")
        self._stat_lbl.setStyleSheet(f"color: {_th_yellow()};")
        self._stats_lbl.setText("Quota hit — copying to your Drive…")
        self._stats_lbl.setStyleSheet(f"color: {_th_yellow()};")

    def set_verifying(self):
        self._stat_lbl.setText("verify")
        self._stat_lbl.setStyleSheet(f"color: {TEAL};")
        self._stats_lbl.setText("Verifying…")

    def set_downloading(self):
        self._rate_samples.clear()
        self._rate = 0.0
        self._rebuild_ctrl("downloading")
        self._stat_lbl.setText("…")
        self._stat_lbl.setStyleSheet(f"color: {TEAL};")
        self._stats_lbl.setText("Downloading…")
        self._stats_lbl.setStyleSheet(f"color: {_th_stone()};")
        self.setStyleSheet(
            f"QFrame {{ background: {_th_teal_wash()}; "
            f"border-bottom: 1px solid {_th_mist()}; }}")

    def set_pausing(self):
        self._rebuild_ctrl("pausing")
        self._stats_lbl.setText("Pausing…")

    def set_paused(self):
        self._rate_samples.clear()
        self._rate = 0.0
        self._rebuild_ctrl("paused")
        done = _fmt_size(self._bytes)
        if self._file_size > 0:
            total = _fmt_size(self._file_size)
            pct = int(self._bytes / self._file_size * 100)
            self._stats_lbl.setText(f"Paused at {done} / {total} ({pct}%)")
        else:
            self._stats_lbl.setText(f"Paused at {done}")
        self._stats_lbl.setStyleSheet(f"color: {_th_stone()};")
        self._stat_lbl.setText("paused")
        self._stat_lbl.setStyleSheet(f"color: {_th_stone()};")
        self.setStyleSheet(
            f"QFrame {{ background: {_th_surface()}; "
            f"border-bottom: 1px solid {_th_mist()}; }}")

    def set_queued(self):
        self._rebuild_ctrl("queued")
        self._stats_lbl.setText("Waiting to download…")
        self._stats_lbl.setStyleSheet(f"color: {_th_stone()};")
        self._stat_lbl.setText("queued")
        self._stat_lbl.setStyleSheet(f"color: {_th_stone()};")
        self.setStyleSheet(
            f"QFrame {{ background: {_th_surface()}; "
            f"border-bottom: 1px solid {_th_mist()}; }}")

    def set_done(self, local_path: str = ""):
        if local_path:
            self._local_path = local_path
        if self._file_size > 0:
            self._bytes = self._file_size
        self._rebuild_ctrl("done")
        self._bar.set_pct(1.0)
        size = self._file_size or (os.path.getsize(self._local_path)
                                   if os.path.exists(self._local_path) else 0)
        self._stats_lbl.setText(f"{_fmt_size(size)} downloaded")
        self._stats_lbl.setStyleSheet(f"color: {_th_green()};")
        self._stat_lbl.setFixedWidth(58)
        self._stat_lbl.setText("done")
        self._stat_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._stat_lbl.setStyleSheet(
            f"color: {TEAL}; border: 1px solid {TEAL_PALE}; "
            f"border-radius: 4px; padding: 2px 6px;")
        self.setStyleSheet(
            f"QFrame {{ background: {_th_surface()}; "
            f"border-bottom: 1px solid {_th_mist()}; }}")

    def set_failed(self, msg: str):
        self._rebuild_ctrl("failed")
        short = msg if len(msg) < 70 else msg[:68] + "…"
        self._stats_lbl.setText(f"Error: {short}")
        self._stats_lbl.setStyleSheet(f"color: {_th_red()};")
        self._stat_lbl.setText("failed")
        self._stat_lbl.setStyleSheet(f"color: {_th_red()};")

    def refresh_theme(self):
        self._name_lbl.setStyleSheet(f"color: {_th_ink()};")
        self._size_lbl.setStyleSheet(f"color: {_th_stone()};")
        status = getattr(self, "_status", "queued")
        bg = _th_teal_wash() if status == "downloading" else _th_surface()
        self.setStyleSheet(
            f"QFrame {{ background: {bg}; border-bottom: 1px solid {_th_mist()}; }}")
        self._rebuild_ctrl(status)
        if status == "done":
            self._stats_lbl.setStyleSheet(f"color: {_th_green()};")
        elif status == "failed":
            self._stats_lbl.setStyleSheet(f"color: {_th_red()};")
            self._stat_lbl.setStyleSheet(f"color: {_th_red()};")
        elif status in ("retrying", "quota_fallback"):
            self._stats_lbl.setStyleSheet(f"color: {_th_yellow()};")
        else:
            self._stats_lbl.setStyleSheet(f"color: {_th_stone()};")
            self._stat_lbl.setStyleSheet(f"color: {_th_stone()};")


# ── DownloadTile (mirror of Uplift's JobTile) ───────────────────────────────────

class DownloadTile(QFrame):
    def __init__(self, job_id: str, title: str, kind: str, app, parent=None):
        super().__init__(parent)
        self._job_id = job_id
        self._app = app
        self._kind = kind
        self._rows: dict[str, FileRow] = {}
        self._expanded = True

        self.setStyleSheet(
            f"DownloadTile {{ background: {_th_surface()}; "
            f"border: 1px solid {TEAL_PALE}; border-radius: 2px; }}")
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        accent = QFrame()
        accent.setFixedWidth(3)
        accent.setStyleSheet(f"background: {TEAL}; border: none;")
        outer.addWidget(accent)

        self._inner = inner = QWidget()
        inner.setStyleSheet(f"background: {_th_surface()};")
        il = QVBoxLayout(inner)
        il.setContentsMargins(0, 0, 0, 0)
        il.setSpacing(0)
        self._hdr = self._build_header(title, kind)
        il.addWidget(self._hdr)
        self._prog_bar = GradientBar(pct=0.0, height=3)
        il.addWidget(self._prog_bar)
        self._controls_row = self._build_controls_row()
        il.addWidget(self._controls_row)

        self._files_widget = QWidget()
        self._files_widget.setStyleSheet(f"background: {_th_surface()};")
        self._files_lay = QVBoxLayout(self._files_widget)
        self._files_lay.setContentsMargins(0, 0, 0, 0)
        self._files_lay.setSpacing(0)
        il.addWidget(self._files_widget)
        outer.addWidget(inner, 1)

    def _build_header(self, title: str, kind: str) -> QWidget:
        hdr = QWidget()
        hdr.setStyleSheet(f"background: {_th_surface()};")
        hdr.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        lay = QHBoxLayout(hdr)
        lay.setContentsMargins(10, 8, 10, 6)
        lay.setSpacing(8)

        self._tri = QLabel("▾")
        self._tri.setFont(F_BODY(10))
        self._tri.setStyleSheet(f"color: {_th_stone()};")
        lay.addWidget(self._tri, 0, Qt.AlignmentFlag.AlignVCenter)

        badge_text = "FOLDER" if kind == "folder" else "FILE"
        self._badge = QLabel(badge_text)
        self._badge.setFont(F_LABEL(10))
        self._badge.setStyleSheet(
            f"color: {TEAL_DEEP}; background: {_th_teal_wash()}; "
            f"border-radius: 2px; padding: 2px 6px; letter-spacing: 1px;")
        lay.addWidget(self._badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self._name_lbl = ElideLabel(title)
        self._name_lbl.setFont(F_SEMIBOLD(13))
        self._name_lbl.setStyleSheet(f"color: {_th_ink()};")
        lay.addWidget(self._name_lbl, 1)

        self._count_lbl = QLabel("")
        self._count_lbl.setFont(F_BODY(11))
        self._count_lbl.setStyleSheet(f"color: {_th_stone()};")
        lay.addWidget(self._count_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        hdr.mousePressEvent = lambda e: self._toggle_expand()
        return hdr

    def _build_controls_row(self) -> QWidget:
        row = QWidget()
        row.setStyleSheet(f"background: {_th_surface2()};")
        lay = QHBoxLayout(row)
        lay.setContentsMargins(12, 4, 10, 4)
        lay.setSpacing(8)

        self._dest_lbl = QLabel("")
        self._dest_lbl.setFont(F_MONO(10))
        self._dest_lbl.setStyleSheet(f"color: {_th_stone()};")
        lay.addWidget(self._dest_lbl, 1)

        for label, tip, slot in (
            ("Pause", "Pause all in this download", self._pause_all),
            ("Resume", "Resume all paused in this download", self._resume_all),
            ("Reveal", "Reveal destination in Finder", self._reveal),
            ("Remove", "Remove this download from the queue", self._remove),
        ):
            b = QPushButton(label)
            b.setObjectName("ghost")
            b.setFixedHeight(22)
            b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            b.clicked.connect(slot)
            lay.addWidget(b)
        return row

    def refresh_theme(self):
        if GLASS_PANELS_ACTIVE:
            self.setStyleSheet(
                f"DownloadTile {{ background: transparent; "
                f"border: 1px solid {TEAL_PALE}; border-radius: 2px; }}")
            self._inner.setStyleSheet("QWidget { background: transparent; }")
            self._hdr.setStyleSheet("QFrame { background: transparent; }")
            self._files_widget.setStyleSheet("background: transparent;")
            self._tri.setStyleSheet(f"color: {_th_graphite()};")
            self._count_lbl.setStyleSheet(f"color: {_th_graphite()};")
        else:
            self.setStyleSheet(
                f"DownloadTile {{ background: {_th_surface()}; "
                f"border: 1px solid {TEAL_PALE}; border-radius: 2px; }}")
            self._inner.setStyleSheet(f"background: {_th_surface()};")
            self._hdr.setStyleSheet(f"background: {_th_surface()};")
            self._files_widget.setStyleSheet(f"background: {_th_surface()};")
            self._tri.setStyleSheet(f"color: {_th_stone()};")
            self._count_lbl.setStyleSheet(f"color: {_th_stone()};")
        self._name_lbl.setStyleSheet(f"color: {_th_ink()};")
        self._badge.setStyleSheet(
            f"color: {TEAL_DEEP}; background: {_th_teal_wash()}; "
            f"border-radius: 2px; padding: 2px 6px; letter-spacing: 1px;")
        self._controls_row.setStyleSheet(f"background: {_th_surface2()};")
        self._dest_lbl.setStyleSheet(f"color: {_th_stone()};")
        for row in self._rows.values():
            row.refresh_theme()

    def set_destination(self, path: str):
        self._dest_root = path
        short = path if len(path) <= 52 else "…" + path[-50:]
        self._dest_lbl.setText(f"›  {short}")
        self._dest_lbl.setToolTip(path)

    def _reveal(self):
        path = getattr(self, "_dest_root", "")
        if path:
            _reveal_in_finder(path)

    def _remove(self):
        self._app._remove_tile(self._job_id)

    def _pause_all(self):
        for eid, row in list(self._rows.items()):
            if getattr(row, "_status", "") in ("downloading", "in_progress", "queued"):
                self._app._pause_download(eid)

    def _resume_all(self):
        for eid, row in list(self._rows.items()):
            if getattr(row, "_status", "") == "paused":
                self._app._resume_download(eid)

    def _toggle_expand(self):
        self._expanded = not self._expanded
        self._tri.setText("▾" if self._expanded else "▸")
        self._files_widget.setVisible(self._expanded)

    def add_file(self, entry: DownloadEntry):
        row = FileRow(self._files_widget, entry,
                      cancel_cb=self._app._cancel_download,
                      resume_cb=self._app._resume_download,
                      retry_cb=self._app._resume_download)
        self._rows[entry.id] = row
        self._files_lay.addWidget(row)
        self.update_counts()

    def get_file_row(self, entry_id: str):
        return self._rows.get(entry_id)

    def update_counts(self):
        n = len(self._rows)
        done = sum(1 for r in self._rows.values()
                   if getattr(r, "_status", "") == "done")
        self._count_lbl.setText(f"{done}/{n}" if n else "")
        total = sum(r._file_size for r in self._rows.values())
        got = sum(r._bytes for r in self._rows.values())
        self._prog_bar.set_pct(got / total if total else 0.0)

    def remove_completed_rows(self):
        for eid, row in list(self._rows.items()):
            if getattr(row, "_status", "") in ("done", "failed"):
                row.setParent(None)
                row.deleteLater()
                del self._rows[eid]
        self.update_counts()

    @property
    def rows(self):
        return self._rows


# ── QueuePanel ──────────────────────────────────────────────────────────────────

class QueuePanel(QWidget):
    def __init__(self, app, parent=None):
        super().__init__(parent)
        self._app = app
        self._tiles: dict[str, DownloadTile] = {}
        self.setStyleSheet(f"background: {_th_surface()};")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._toolbar = toolbar = QFrame()
        toolbar.setFixedHeight(40)
        toolbar.setStyleSheet(
            f"QFrame {{ background: {_th_surface()}; "
            f"border-bottom: 1px solid {_th_mist()}; }}")
        tl = QHBoxLayout(toolbar)
        tl.setContentsMargins(SP_QUEUE_H, 0, 16, 0)
        tl.setSpacing(10)
        self._queue_lbl = QLabel("Queue")
        self._queue_lbl.setFont(F_SEMIBOLD(12))
        self._queue_lbl.setStyleSheet(f"color: {_th_ink()};")
        tl.addWidget(self._queue_lbl)
        tl.addStretch()

        verify_btn = QPushButton("Verify & Repair")
        verify_btn.setObjectName("ghost")
        verify_btn.setFont(F_BODY(11))
        verify_btn.setFixedHeight(26)
        verify_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        verify_btn.setToolTip("Re-check completed files and re-download any that "
                              "are incomplete or corrupt")
        verify_btn.clicked.connect(lambda: self._app._verify_and_repair())
        tl.addWidget(verify_btn)

        clear_btn = QPushButton("Clear Done")
        clear_btn.setObjectName("ghost")
        clear_btn.setFont(F_BODY(11))
        clear_btn.setFixedHeight(26)
        clear_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        clear_btn.clicked.connect(lambda: self._app._clear_completed())
        tl.addWidget(clear_btn)
        lay.addWidget(toolbar)

        self._scroll = scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._content = QWidget()
        self._content.setStyleSheet(f"background: {_th_surface()};")
        self._content_lay = QVBoxLayout(self._content)
        self._content_lay.setContentsMargins(SP_QUEUE_H, 12, SP_QUEUE_H, SP_QUEUE_H)
        self._content_lay.setSpacing(SP_TILE_GAP)
        self._empty_lbl = QLabel("No downloads yet. Paste a Drive link above to start.")
        self._empty_lbl.setFont(F_BODY(12))
        self._empty_lbl.setStyleSheet(f"color: {_th_stone()};")
        self._empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._content_lay.addWidget(self._empty_lbl)
        self._content_lay.addStretch()
        scroll.setWidget(self._content)
        lay.addWidget(scroll, 1)

    def refresh_theme(self):
        if GLASS_PANELS_ACTIVE:
            self.setStyleSheet("background: transparent;")
            self._toolbar.setStyleSheet(
                f"QFrame {{ background: transparent; border-bottom: 1px solid {_th_mist()}; }}")
            self._content.setStyleSheet("background: transparent;")
            self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
            self._scroll.viewport().setStyleSheet("background: transparent;")
        else:
            self.setStyleSheet(f"background: {_th_surface()};")
            self._toolbar.setStyleSheet(
                f"QFrame {{ background: {_th_surface()}; "
                f"border-bottom: 1px solid {_th_mist()}; }}")
            self._content.setStyleSheet(f"background: {_th_surface()};")
        self._queue_lbl.setStyleSheet(f"color: {_th_ink()};")
        self._empty_lbl.setStyleSheet(f"color: {_th_stone()};")

    def add_tile(self, job_id: str, tile: DownloadTile):
        self._tiles[job_id] = tile
        self._content_lay.insertWidget(self._content_lay.count() - 1, tile)
        self._empty_lbl.setVisible(False)

    def remove_tile(self, job_id: str):
        tile = self._tiles.pop(job_id, None)
        if tile:
            tile.setParent(None)
            tile.deleteLater()
        self._empty_lbl.setVisible(len(self._tiles) == 0)

    def get_tile(self, job_id: str):
        return self._tiles.get(job_id)

    def update_active_count(self, n: int):
        self._queue_lbl.setText(f"Queue — {n} active" if n else "Queue")


# ── LinkInputPanel (mirror of Uplift's JobCreationPanel) ────────────────────────

class LinkInputPanel(QFrame):
    download_requested = pyqtSignal(str, bool)   # (link_text, preview)
    browse_requested = pyqtSignal()
    dest_changed = pyqtSignal(str)
    account_changed = pyqtSignal(str)
    quota_toggled = pyqtSignal(bool)
    clear_history_requested = pyqtSignal()
    anon_mode_changed = pyqtSignal(bool)

    _CLEAR_SENTINEL = "__clear_history__"

    def __init__(self, cfg: dict, parent=None):
        super().__init__(parent)
        self._cfg = cfg
        self.setStyleSheet(
            f"LinkInputPanel {{ background: {_th_surface()}; "
            f"border-bottom: 1px solid {_th_mist()}; }}")
        root = QVBoxLayout(self)
        root.setContentsMargins(SP_PANEL_H, SP_PANEL_V, SP_PANEL_H, SP_PANEL_V)
        root.setSpacing(SP_ROW_GAP + 2)

        # Row 1 — link field + browse.
        r1 = QHBoxLayout()
        r1.setSpacing(8)
        lbl = QLabel("Link")
        lbl.setFont(F_LABEL(10))
        lbl.setStyleSheet(f"color: {_th_graphite()};")
        lbl.setFixedWidth(34)
        self._link_lbl = lbl
        r1.addWidget(lbl)

        self._link_combo = QComboBox()
        self._link_combo.setEditable(True)
        self._link_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._link_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._link_combo.lineEdit().setPlaceholderText(
            "Paste a Google Drive link (file or folder) or an ID…")
        self._link_combo.lineEdit().returnPressed.connect(self._emit_download)
        self._link_combo.activated.connect(self._on_history_activated)
        r1.addWidget(self._link_combo, 1)

        self._recent_btn = QPushButton("Recent ▾")
        self._recent_btn.setObjectName("ghost")
        self._recent_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._recent_btn.setToolTip("Show recent Drive links")
        self._recent_btn.clicked.connect(
            lambda: QTimer.singleShot(0, self._link_combo.showPopup))
        self._recent_btn.setEnabled(False)
        r1.addWidget(self._recent_btn)

        self._browse_btn = QPushButton("Browse Drive…")
        self._browse_btn.setObjectName("ghost")
        self._browse_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._browse_btn.clicked.connect(lambda: self.browse_requested.emit())
        r1.addWidget(self._browse_btn)
        root.addLayout(r1)

        # Row 1.5 — anonymous mode toggle (always visible).
        r_anon = QHBoxLayout()
        r_anon.setSpacing(6)
        self._anon_toggle = KToggle(on=cfg.get("anonymous_mode_enabled", False))
        self._anon_toggle.toggled.connect(self._on_anon_toggled)
        r_anon.addWidget(self._anon_toggle)
        self._anon_lbl = QLabel("Anonymous mode")
        self._anon_lbl.setFont(F_BODY(11))
        self._anon_lbl.setStyleSheet(f"color: {_th_stone()};")
        r_anon.addWidget(self._anon_lbl)
        r_anon.addStretch()
        root.addLayout(r_anon)
        self._anon_sub = QLabel(
            "Single public files only — best effort, not guaranteed. "
            "Folders need an account.")
        self._anon_sub.setFont(F_LABEL(10))
        self._anon_sub.setStyleSheet(f"color: {_th_stone()};")
        self._anon_sub.setVisible(cfg.get("anonymous_mode_enabled", False))
        root.addWidget(self._anon_sub)

        # Row 2 — destination, account, quota toggle, actions.
        r2 = QHBoxLayout()
        r2.setSpacing(8)
        dlbl = QLabel("Save to")
        dlbl.setFont(F_LABEL(10))
        dlbl.setStyleSheet(f"color: {_th_graphite()};")
        dlbl.setFixedWidth(46)
        self._save_to_lbl = dlbl
        r2.addWidget(dlbl)
        self._dest_btn = QPushButton()
        self._dest_btn.setObjectName("ghost")
        self._dest_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._dest_btn.clicked.connect(self._pick_dest)
        self._set_dest_label(cfg.get("destination_dir", ""))
        r2.addWidget(self._dest_btn, 1)

        albl = QLabel("Account")
        albl.setFont(F_LABEL(10))
        albl.setStyleSheet(f"color: {_th_graphite()};")
        self._acct_lbl = albl
        r2.addWidget(albl)
        self._account_combo = QComboBox()
        self._account_combo.setFixedWidth(180)
        self._account_combo.currentIndexChanged.connect(self._on_account_idx)
        r2.addWidget(self._account_combo)

        qlbl = QLabel("Quota fallback")
        qlbl.setFont(F_BODY(11))
        qlbl.setStyleSheet(f"color: {_th_graphite()};")
        qlbl.setToolTip("If a public file hits its download cap, copy it into "
                        "your Drive and download that copy instead.")
        self._quota_lbl = qlbl
        r2.addWidget(qlbl)
        self._quota_toggle = KToggle(on=cfg.get("quota_fallback_enabled", True))
        self._quota_toggle.toggled.connect(lambda v: self.quota_toggled.emit(v))
        r2.addWidget(self._quota_toggle)

        r2.addSpacing(6)
        self._preview_btn = QPushButton("Preview")
        self._preview_btn.setObjectName("ghost")
        self._preview_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._preview_btn.setToolTip("Show the full tree and total size before "
                                     "downloading")
        self._preview_btn.clicked.connect(lambda: self._emit_download(preview=True))
        r2.addWidget(self._preview_btn)
        self._download_btn = QPushButton("Download")
        self._download_btn.setObjectName("primary")
        self._download_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._download_btn.clicked.connect(lambda: self._emit_download(preview=False))
        r2.addWidget(self._download_btn)
        root.addLayout(r2)

    def _emit_download(self, preview: bool = False):
        text = self._link_combo.lineEdit().text().strip()
        if text:
            self.download_requested.emit(text, preview)

    def _on_history_activated(self, idx: int):
        if idx < 0:
            return
        url = self._link_combo.itemData(idx)
        if url == self._CLEAR_SENTINEL:
            self._link_combo.lineEdit().clear()
            self._link_combo.setCurrentIndex(-1)
            self.clear_history_requested.emit()
            return
        if url:
            self._link_combo.lineEdit().setText(url)
            self._link_combo.lineEdit().selectAll()

    def refresh_theme(self):
        if GLASS_PANELS_ACTIVE:
            self.setStyleSheet("LinkInputPanel { background: transparent; border: none; }")
        else:
            self.setStyleSheet(
                f"LinkInputPanel {{ background: {_th_surface()}; "
                f"border-bottom: 1px solid {_th_mist()}; }}")
        g = _th_graphite()
        self._link_lbl.setStyleSheet(f"color: {g};")
        self._save_to_lbl.setStyleSheet(f"color: {g};")
        self._acct_lbl.setStyleSheet(f"color: {g};")
        self._quota_lbl.setStyleSheet(f"color: {g};")
        s = _th_stone()
        self._anon_lbl.setStyleSheet(f"color: {s};")
        self._anon_sub.setStyleSheet(f"color: {s};")

    def refresh_history(self, history: list) -> None:
        """Repopulate the dropdown with recent history items."""
        self._link_combo.blockSignals(True)
        current_text = self._link_combo.lineEdit().text()
        self._link_combo.clear()
        for entry in history:
            name = entry.get("display_name", "")
            kind = entry.get("kind", "file")
            label = f"{name}  [{kind}]"
            url = config.history_entry_url(entry)
            self._link_combo.addItem(label, url)
            self._link_combo.setItemData(
                self._link_combo.count() - 1, url, Qt.ItemDataRole.ToolTipRole)
        if history:
            self._link_combo.insertSeparator(self._link_combo.count())
            self._link_combo.addItem("— Clear history —", self._CLEAR_SENTINEL)
        self._link_combo.lineEdit().setText(current_text)
        self._link_combo.setCurrentIndex(-1)
        self._link_combo.blockSignals(False)
        self._recent_btn.setEnabled(bool(history))

    def clear_link(self):
        self._link_combo.lineEdit().clear()
        self._link_combo.setCurrentIndex(-1)

    def set_link(self, text: str):
        self._link_combo.lineEdit().setText(text)

    def is_anon_mode(self) -> bool:
        return self._anon_toggle.is_on()

    def set_anon_mode(self, on: bool):
        self._anon_toggle.set(on)
        self._anon_sub.setVisible(on)

    def _on_anon_toggled(self, on: bool):
        self._anon_sub.setVisible(on)
        self.anon_mode_changed.emit(on)

    def _set_dest_label(self, path: str):
        short = path if len(path) <= 48 else "…" + path[-46:]
        self._dest_btn.setText(f"📁  {short}" if path else "Choose folder…")
        self._dest_btn.setToolTip(path)

    def _pick_dest(self):
        start = self._cfg.get("destination_dir") or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, "Choose download folder", start)
        if path:
            self._set_dest_label(path)
            self.dest_changed.emit(path)

    def set_dest(self, path: str):
        self._set_dest_label(path)

    def set_accounts(self, accounts: list, active_id: str):
        self._account_combo.blockSignals(True)
        self._account_combo.clear()
        for a in accounts:
            self._account_combo.addItem(a.get("name") or a.get("email") or a["id"],
                                        a["id"])
        if active_id:
            idx = self._account_combo.findData(active_id)
            if idx >= 0:
                self._account_combo.setCurrentIndex(idx)
        self._account_combo.blockSignals(False)

    def current_account_id(self) -> str:
        return self._account_combo.currentData() or ""

    def _on_account_idx(self, _idx):
        aid = self._account_combo.currentData()
        if aid:
            self.account_changed.emit(aid)


# ── Dialogs ─────────────────────────────────────────────────────────────────────

class AddAccountDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Add Google Account")
        self.setFixedSize(420, 360)
        self.setModal(True)
        self.result_account = None
        self._creds_path = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 16)
        lay.setSpacing(8)
        title = QLabel("Add Google Drive Account")
        title.setFont(F_SEMIBOLD(14))
        lay.addWidget(title)
        sub = QLabel("A browser window opens for Google sign-in.")
        sub.setFont(F_BODY(12))
        sub.setStyleSheet(f"color: {_th_stone()};")
        lay.addWidget(sub)

        info = QFrame()
        info.setStyleSheet("QFrame { background: #EAF4F7; border: 1px solid "
                           "#B0D8E4; border-radius: 6px; }")
        il = QVBoxLayout(info)
        il.setContentsMargins(12, 10, 12, 10)
        il.setSpacing(4)
        for step in (
            "1.  Go to console.cloud.google.com → create/select a project",
            "2.  APIs & Services → enable the Google Drive API",
            "3.  OAuth consent screen → add your email under Test users",
            "4.  Credentials → Create → OAuth client ID → Desktop app",
            "5.  Download the JSON — that's your credentials.json",
        ):
            s = QLabel(step)
            s.setFont(F_BODY(11))
            s.setStyleSheet("background: transparent; color: #1C1C1E; border: none;")
            s.setWordWrap(True)
            il.addWidget(s)
        lay.addWidget(info)

        form = QFrame()
        form.setStyleSheet(f"QFrame {{ background: {_th_surface2()}; "
                           f"border: 1px solid {_th_mist()}; border-radius: 6px; }}")
        fl = QVBoxLayout(form)
        fl.setContentsMargins(14, 10, 14, 10)
        fl.setSpacing(6)
        nick_row = QHBoxLayout()
        nick_row.addWidget(QLabel("Nickname"))
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("e.g. Personal (optional)")
        nick_row.addWidget(self._name_edit, 1)
        fl.addLayout(nick_row)
        creds_row = QHBoxLayout()
        creds_row.addWidget(QLabel("Credentials"))
        self._creds_lbl = QLabel("— not selected —")
        self._creds_lbl.setFont(F_BODY(11))
        self._creds_lbl.setStyleSheet(f"color: {_th_stone()};")
        creds_row.addWidget(self._creds_lbl, 1)
        browse = QPushButton("Browse…")
        browse.setObjectName("ghost")
        browse.clicked.connect(self._browse)
        creds_row.addWidget(browse)
        fl.addLayout(creds_row)
        lay.addWidget(form)

        self._status_lbl = QLabel("")
        self._status_lbl.setFont(F_BODY(11))
        self._status_lbl.setStyleSheet(f"color: {_th_stone()};")
        lay.addWidget(self._status_lbl)
        self._connect_btn = QPushButton("Connect Google Account")
        self._connect_btn.setObjectName("primary")
        self._connect_btn.setFixedHeight(36)
        self._connect_btn.setEnabled(False)
        self._connect_btn.clicked.connect(self._connect)
        lay.addWidget(self._connect_btn)

    def _browse(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select credentials.json", "", "JSON (*.json);;All files (*)")
        if path:
            self._creds_path = path
            self._creds_lbl.setText(Path(path).name)
            self._creds_lbl.setStyleSheet(f"color: {_th_ink()};")
            self._connect_btn.setEnabled(True)

    def _connect(self):
        self._connect_btn.setEnabled(False)
        self._connect_btn.setText("Connecting…")
        self._status_lbl.setText("Browser opening — finish sign-in within 2 min…")
        name = self._name_edit.text().strip()
        threading.Thread(target=self._do_oauth, args=(name,), daemon=True).start()

    def _do_oauth(self, name: str):
        try:
            acct = drive_accounts.add_account(self._creds_path, display_name=name)
            self.result_account = acct
            QTimer.singleShot(0, self.accept)
        except Exception as e:
            err = str(e)

            def _err():
                self._connect_btn.setEnabled(True)
                self._connect_btn.setText("Try Again")
                self._status_lbl.setText(f"Failed: {err[:80]}")
                self._status_lbl.setStyleSheet(f"color: {_th_red()};")
                QMessageBox.critical(
                    self, "Connection Failed",
                    f"{err}\n\nCommon causes:\n"
                    "• credentials.json must be a Desktop app type\n"
                    "• OAuth consent screen must be configured\n"
                    "• Add your email under Test users if app is in Testing\n"
                    "• Finish browser sign-in within 2 minutes")
            QTimer.singleShot(0, _err)


class DriveAccountsDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Google Drive Accounts")
        self.setFixedSize(440, 360)
        self.setModal(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 16)
        lay.setSpacing(10)
        title = QLabel("Google Drive Accounts")
        title.setFont(F_SEMIBOLD(15))
        lay.addWidget(title)

        self._list = QTreeWidget()
        self._list.setHeaderHidden(True)
        self._list.setRootIsDecorated(False)
        lay.addWidget(self._list, 1)

        btns = QHBoxLayout()
        add = QPushButton("+ Add Account")
        add.setObjectName("primary")
        add.clicked.connect(self._add)
        btns.addWidget(add)
        rm = QPushButton("Remove Selected")
        rm.setObjectName("ghost")
        rm.clicked.connect(self._remove)
        btns.addWidget(rm)
        btns.addStretch()
        close = QPushButton("Done")
        close.setObjectName("ghost")
        close.clicked.connect(self.accept)
        btns.addWidget(close)
        lay.addLayout(btns)
        self._refresh()

    def _refresh(self):
        self._list.clear()
        for a in drive_accounts.list_accounts():
            label = a.get("name") or a.get("email") or a["id"]
            if a.get("email") and a.get("name") != a.get("email"):
                label += f"   ({a['email']})"
            item = QTreeWidgetItem([label])
            item.setData(0, Qt.ItemDataRole.UserRole, a["id"])
            self._list.addTopLevelItem(item)

    def _add(self):
        dlg = AddAccountDialog(self)
        if dlg.exec() and dlg.result_account:
            self._refresh()

    def _remove(self):
        item = self._list.currentItem()
        if not item:
            return
        aid = item.data(0, Qt.ItemDataRole.UserRole)
        if QMessageBox.question(self, "Remove Account",
                                "Remove this account and its stored credentials?"
                                ) == QMessageBox.StandardButton.Yes:
            drive_accounts.remove_account(aid)
            self._refresh()


class DriveBrowserDialog(QDialog):
    """Lazy tree of My Drive + Shared with me. Returns picked items."""

    def __init__(self, parent, account_id: str):
        super().__init__(parent)
        self.setWindowTitle("Browse Google Drive")
        self.resize(560, 520)
        self.setModal(True)
        self._account_id = account_id
        self._service = None
        self.picked: list[dict] = []   # [{id, name, is_folder, resource_key}]

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 12)
        lay.setSpacing(8)
        title = QLabel("Browse Google Drive")
        title.setFont(F_SEMIBOLD(15))
        lay.addWidget(title)
        hint = QLabel("Pick a file or folder. Folders download as a full tree.")
        hint.setFont(F_BODY(11))
        hint.setStyleSheet(f"color: {_th_stone()};")
        lay.addWidget(hint)

        self._tree = QTreeWidget()
        self._tree.setHeaderHidden(True)
        self._tree.itemExpanded.connect(self._on_expand)
        self._tree.itemSelectionChanged.connect(self._on_sel)
        lay.addWidget(self._tree, 1)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel = QPushButton("Cancel")
        cancel.setObjectName("ghost")
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        self._ok = QPushButton("Download Selected")
        self._ok.setObjectName("primary")
        self._ok.setEnabled(False)
        self._ok.clicked.connect(self._confirm)
        btns.addWidget(self._ok)
        lay.addLayout(btns)

        QTimer.singleShot(0, self._populate_roots)

    def _svc(self):
        if self._service is None:
            self._service = drive_accounts.get_service(self._account_id)
        return self._service

    def _make_item(self, meta: dict, is_root_section: bool = False):
        name = meta.get("name", "?")
        item = QTreeWidgetItem([name])
        item.setData(0, Qt.ItemDataRole.UserRole, meta)
        is_folder = (is_root_section or drivelib.is_folder(meta))
        if is_folder:
            item.setText(0, f"📁  {name}")
            # Placeholder child so the expand arrow shows; replaced on expand.
            item.addChild(QTreeWidgetItem(["…"]))
        else:
            size = drivelib.meta_size(meta)
            suffix = f"   ({_fmt_size(size)})" if size else ""
            item.setText(0, f"📄  {name}{suffix}")
        return item

    def _populate_roots(self):
        self.setCursor(Qt.CursorShape.WaitCursor)
        try:
            my = QTreeWidgetItem(["📂  My Drive"])
            my.setData(0, Qt.ItemDataRole.UserRole,
                       {"_section": "my_drive", "id": "root",
                        "mimeType": drivelib.FOLDER_MIME, "name": "My Drive"})
            my.addChild(QTreeWidgetItem(["…"]))
            self._tree.addTopLevelItem(my)
            shared = QTreeWidgetItem(["🤝  Shared with me"])
            shared.setData(0, Qt.ItemDataRole.UserRole,
                           {"_section": "shared", "id": "", "name": "Shared with me"})
            shared.addChild(QTreeWidgetItem(["…"]))
            self._tree.addTopLevelItem(shared)
        finally:
            self.unsetCursor()

    def _on_expand(self, item: QTreeWidgetItem):
        # Only fetch if the single child is the placeholder.
        if item.childCount() != 1 or item.child(0).text(0) != "…":
            return
        meta = item.data(0, Qt.ItemDataRole.UserRole)
        self.setCursor(Qt.CursorShape.WaitCursor)
        try:
            children = self._list_children(meta)
        except Exception as e:
            item.takeChildren()
            err = QTreeWidgetItem([f"⚠ {e}"])
            item.addChild(err)
            self.unsetCursor()
            return
        item.takeChildren()
        if not children:
            item.addChild(QTreeWidgetItem(["(empty)"]))
        for child in children:
            item.addChild(self._make_item(child))
        self.unsetCursor()

    def _list_children(self, meta: dict) -> list[dict]:
        section = meta.get("_section")
        if section == "shared":
            return self._query("sharedWithMe=true and trashed=false")
        folder_id = meta.get("id", "root")
        rk = meta.get("resourceKey")
        return drivelib.list_folder_children(self._svc(), folder_id, rk)

    def _query(self, q: str) -> list[dict]:
        out, token = [], None
        while True:
            resp = self._svc().files().list(
                q=q, fields=drivelib.LIST_FIELDS, pageSize=200, pageToken=token,
                supportsAllDrives=True, includeItemsFromAllDrives=True,
                spaces="drive").execute()
            out.extend(resp.get("files", []))
            token = resp.get("nextPageToken")
            if not token:
                break
        return out

    def _on_sel(self):
        items = self._tree.selectedItems()
        valid = [it for it in items
                 if isinstance(it.data(0, Qt.ItemDataRole.UserRole), dict)
                 and not it.data(0, Qt.ItemDataRole.UserRole).get("_section")]
        self._ok.setEnabled(bool(valid))

    def _confirm(self):
        for it in self._tree.selectedItems():
            meta = it.data(0, Qt.ItemDataRole.UserRole)
            if not isinstance(meta, dict) or meta.get("_section"):
                continue
            self.picked.append({
                "id": meta["id"], "name": meta.get("name", "download"),
                "is_folder": drivelib.is_folder(meta),
                "resource_key": meta.get("resourceKey"),
            })
        if self.picked:
            self.accept()


class PreviewDialog(QDialog):
    """Dry-run: full tree + total size before downloading."""

    def __init__(self, parent, payload: dict):
        super().__init__(parent)
        self._payload = payload
        self.setWindowTitle("Download Preview")
        self.resize(560, 520)
        self.setModal(True)
        self.confirmed = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 12)
        lay.setSpacing(8)
        title = QLabel(payload.get("group_name", "Preview"))
        title.setFont(F_SEMIBOLD(15))
        lay.addWidget(title)

        n = payload.get("n_files", 0)
        total = payload.get("total_size", 0)
        skipped = payload.get("skipped", [])
        summary = QLabel(f"{n} file(s) — {_fmt_size(total)} total"
                         + (f"  •  {len(skipped)} skipped" if skipped else ""))
        summary.setFont(F_BODY(12))
        summary.setStyleSheet(f"color: {_th_graphite()};")
        lay.addWidget(summary)

        tree = QTreeWidget()
        tree.setHeaderHidden(True)
        self._build_tree(tree, payload)
        lay.addWidget(tree, 1)

        if skipped:
            sl = QLabel("Skipped:\n" + "\n".join(
                f"  • {p} — {r}" for p, r in skipped[:8])
                + (f"\n  …and {len(skipped) - 8} more" if len(skipped) > 8 else ""))
            sl.setFont(F_BODY(11))
            sl.setStyleSheet(f"color: {_th_yellow()};")
            sl.setWordWrap(True)
            lay.addWidget(sl)

        btns = QHBoxLayout()
        btns.addStretch()
        cancel = QPushButton("Cancel")
        cancel.setObjectName("ghost")
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        ok = QPushButton(f"Download {n} file(s)")
        ok.setObjectName("primary")
        ok.setEnabled(n > 0)
        ok.clicked.connect(self._ok)
        btns.addWidget(ok)
        lay.addLayout(btns)

    def _build_tree(self, tree: QTreeWidget, payload: dict):
        # Build a nested view from rel_paths.
        nodes: dict[str, QTreeWidgetItem] = {}

        def ensure_dir(rel: str) -> QTreeWidgetItem | None:
            if not rel:
                return None
            if rel in nodes:
                return nodes[rel]
            parent_rel, _, name = rel.rpartition("/")
            parent = ensure_dir(parent_rel)
            item = QTreeWidgetItem([f"📁  {name}"])
            if parent is None:
                tree.addTopLevelItem(item)
            else:
                parent.addChild(item)
            nodes[rel] = item
            return item

        for entry in payload.get("entries", []):
            rel = entry.rel_path or entry.file_name
            parent_rel, _, name = rel.rpartition("/")
            parent = ensure_dir(parent_rel)
            size = entry.file_size
            label = f"📄  {name}" + (f"   ({_fmt_size(size)})" if size else "")
            leaf = QTreeWidgetItem([label])
            if parent is None:
                tree.addTopLevelItem(leaf)
            else:
                parent.addChild(leaf)
        tree.expandAll()

    def _ok(self):
        self.confirmed = True
        self.accept()


class SettingsDialog(QDialog):
    def __init__(self, parent, cfg: dict):
        super().__init__(parent)
        self._cfg = cfg
        self.setWindowTitle("Settings")
        self.setFixedSize(460, 460)
        self.setModal(True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 16)
        lay.setSpacing(12)
        title = QLabel("Settings")
        title.setFont(F_SEMIBOLD(15))
        lay.addWidget(title)

        # Destination.
        dest_row = QHBoxLayout()
        dest_row.addWidget(self._label("Default destination"))
        self._dest_btn = QPushButton()
        self._dest_btn.setObjectName("ghost")
        self._set_dest(cfg.get("destination_dir", ""))
        self._dest_btn.clicked.connect(self._pick_dest)
        dest_row.addWidget(self._dest_btn, 1)
        lay.addLayout(dest_row)

        # Concurrency.
        cc_row = QHBoxLayout()
        cc_row.addWidget(self._label("Parallel downloads"))
        self._cc_spin = QSpinBox()
        self._cc_spin.setRange(config.MIN_CONCURRENT, config.MAX_CONCURRENT)
        self._cc_spin.setValue(int(cfg.get("max_concurrent", config.DEFAULT_CONCURRENT)))
        cc_row.addWidget(self._cc_spin)
        cc_row.addStretch()
        lay.addLayout(cc_row)

        # Bandwidth.
        bw_row = QHBoxLayout()
        bw_row.addWidget(self._label("Bandwidth limit (MB/s, 0 = off)"))
        self._bw_spin = QSpinBox()
        self._bw_spin.setRange(0, 10000)
        self._bw_spin.setValue(int(cfg.get("bandwidth_limit", 0) // (1024 * 1024)))
        bw_row.addWidget(self._bw_spin)
        bw_row.addStretch()
        lay.addLayout(bw_row)

        self._quota = self._toggle_row(lay, "Quota fallback (copy then download)",
                                       cfg.get("quota_fallback_enabled", True))
        self._cleanup = self._toggle_row(lay, "Delete the temporary copy afterward",
                                         cfg.get("quota_fallback_cleanup", True))
        self._verify = self._toggle_row(lay, "Verify size / md5 after each file",
                                        cfg.get("verify_checksums", True))
        self._notify = self._toggle_row(lay, "Desktop notification on completion",
                                        cfg.get("notify_on_complete", True))
        self._ws = self._toggle_row(lay, "Export Google Workspace docs (Docs→docx…)",
                                    cfg.get("workspace_export_enabled", True))
        lay.addStretch()

        btns = QHBoxLayout()
        accts = QPushButton("Manage Accounts…")
        accts.setObjectName("ghost")
        accts.clicked.connect(lambda: DriveAccountsDialog(self).exec())
        btns.addWidget(accts)
        btns.addStretch()
        cancel = QPushButton("Cancel")
        cancel.setObjectName("ghost")
        cancel.clicked.connect(self.reject)
        btns.addWidget(cancel)
        save = QPushButton("Save")
        save.setObjectName("primary")
        save.clicked.connect(self._save)
        btns.addWidget(save)
        lay.addLayout(btns)

    def _label(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setFont(F_BODY(12))
        return lbl

    def _toggle_row(self, parent_lay, text: str, on: bool) -> KToggle:
        row = QHBoxLayout()
        row.addWidget(self._label(text), 1)
        tog = KToggle(on=on)
        row.addWidget(tog)
        parent_lay.addLayout(row)
        return tog

    def _set_dest(self, path: str):
        short = path if len(path) <= 36 else "…" + path[-34:]
        self._dest_btn.setText(short or "Choose…")
        self._dest_btn.setToolTip(path)

    def _pick_dest(self):
        path = QFileDialog.getExistingDirectory(
            self, "Default download folder",
            self._cfg.get("destination_dir") or str(Path.home()))
        if path:
            self._cfg["destination_dir"] = path
            self._set_dest(path)

    def _save(self):
        self._cfg["max_concurrent"] = self._cc_spin.value()
        self._cfg["bandwidth_limit"] = self._bw_spin.value() * 1024 * 1024
        self._cfg["quota_fallback_enabled"] = self._quota.is_on()
        self._cfg["quota_fallback_cleanup"] = self._cleanup.is_on()
        self._cfg["verify_checksums"] = self._verify.is_on()
        self._cfg["notify_on_complete"] = self._notify.is_on()
        self._cfg["workspace_export_enabled"] = self._ws.is_on()
        config.save(self._cfg)
        self.accept()


# ── App ──────────────────────────────────────────────────────────────────────────

class App(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Pushdown")
        self.resize(1000, 760)
        self.setMinimumSize(840, 560)

        _load_fonts()
        global _IS_DARK
        _IS_DARK = (QApplication.instance().styleHints().colorScheme()
                    == Qt.ColorScheme.Dark)
        QApplication.instance().setStyleSheet(_build_app_qss())
        QApplication.instance().styleHints().colorSchemeChanged.connect(
            self._on_scheme_changed)

        self._cfg = config.load()
        self._state = StateManager()
        self._progress_queue: queue.Queue = queue.Queue()
        self._active_workers: dict[str, tuple] = {}   # entry_id -> (thread, stop)
        self._tiles: dict[str, DownloadTile] = {}     # job_id -> tile
        self._bucket = drivelib.TokenBucket(self._cfg.get("bandwidth_limit", 0))
        self._accounts: list = []

        self._build_ui()
        self._handle_startup_state()

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(100)
        self._poll_timer.timeout.connect(self._poll_progress)
        self._poll_timer.start()

        QTimer.singleShot(0, self._init_drive)
        QTimer.singleShot(0, self._refresh_history_panel)

    # ── UI ──────────────────────────────────────────────────────────────────────
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._titlebar = TitleBar()
        self._titlebar._settings_btn.clicked.connect(self._open_settings)
        self._titlebar._accounts_btn.clicked.connect(self._manage_accounts)
        root.addWidget(self._titlebar)

        self._panel = LinkInputPanel(self._cfg)
        self._panel.download_requested.connect(self._on_download_requested)
        self._panel.browse_requested.connect(self._on_browse)
        self._panel.dest_changed.connect(self._on_dest_changed)
        self._panel.account_changed.connect(self._on_account_changed)
        self._panel.quota_toggled.connect(self._on_quota_toggled)
        self._panel.clear_history_requested.connect(self._on_clear_history)
        self._panel.anon_mode_changed.connect(self._on_anon_mode_changed)
        root.addWidget(self._panel)

        self._queue_panel = QueuePanel(app=self)
        root.addWidget(self._queue_panel, 1)

    def prepare_glass_panels(self):
        """Call BEFORE show(). Marks panel widgets transparent so native glass shows through."""
        try:
            import pyqt_liquidglass as lg
            lg.prepare_widget_for_glass(self._panel)
            lg.prepare_widget_for_glass(self._queue_panel)
        except Exception:
            pass

    def apply_glass_panels(self):
        """Call AFTER show() and first layout pass. Inserts native glass behind each panel."""
        global GLASS_PANELS_ACTIVE
        try:
            import pyqt_liquidglass as lg
            opts = lg.GlassOptions(corner_radius=12)
            lg.apply_glass_to_widget(self._panel, options=opts)
            lg.apply_glass_to_widget(self._queue_panel, options=opts)
            GLASS_PANELS_ACTIVE = True
            self._panel.setStyleSheet("LinkInputPanel { background: transparent; border: none; }")
            self._queue_panel.setStyleSheet("background: transparent;")
            for tile in self._tiles.values():
                tile.refresh_theme()
        except Exception:
            pass

    def _on_scheme_changed(self, _scheme):
        global _IS_DARK
        _IS_DARK = (QApplication.instance().styleHints().colorScheme()
                    == Qt.ColorScheme.Dark)
        QApplication.instance().setStyleSheet(_build_app_qss())
        self._titlebar.refresh_theme()
        self._panel.refresh_theme()
        self._queue_panel.refresh_theme()
        for tile in self._tiles.values():
            tile.refresh_theme()

    # ── Drive init / accounts ─────────────────────────────────────────────────────
    def _init_drive(self):
        self._refresh_accounts()
        if not self._accounts:
            self._titlebar.update_status("No account — open Accounts", _th_red(),
                                         dot_color=_th_red())
            return
        active = self._cfg.get("active_drive_account_id", "")
        if not active or not any(a["id"] == active for a in self._accounts):
            active = self._accounts[0]["id"]
            self._cfg["active_drive_account_id"] = active
            config.save(self._cfg)
        name = next((a.get("name") or a.get("email") for a in self._accounts
                     if a["id"] == active), active)
        self._titlebar.update_status(f"Ready — {name}", _th_green(),
                                     dot_color=_th_green())

    def _refresh_accounts(self):
        self._accounts = drive_accounts.list_accounts()
        self._panel.set_accounts(self._accounts,
                                 self._cfg.get("active_drive_account_id", ""))

    def _manage_accounts(self):
        DriveAccountsDialog(self).exec()
        self._refresh_accounts()
        self._init_drive()

    def _open_settings(self):
        dlg = SettingsDialog(self, self._cfg)
        if dlg.exec():
            self._cfg = config.load()
            self._bucket.set_rate(self._cfg.get("bandwidth_limit", 0))
            self._panel.set_dest(self._cfg.get("destination_dir", ""))
            self._start_next_downloads()

    # ── Panel signals ─────────────────────────────────────────────────────────────
    def _on_dest_changed(self, path: str):
        self._cfg["destination_dir"] = path
        config.save(self._cfg)

    def _on_account_changed(self, account_id: str):
        self._cfg["active_drive_account_id"] = account_id
        config.save(self._cfg)
        self._init_drive()

    def _on_quota_toggled(self, on: bool):
        self._cfg["quota_fallback_enabled"] = on
        config.save(self._cfg)

    def _on_clear_history(self):
        config.clear_history(self._cfg)
        config.save(self._cfg)
        self._refresh_history_panel()

    def _refresh_history_panel(self):
        self._panel.refresh_history(self._cfg.get("link_history", []))

    def _on_browse(self):
        account_id = self._panel.current_account_id()
        if not account_id:
            QMessageBox.warning(self, "No Account",
                                "Connect a Google Drive account first.")
            return
        dlg = DriveBrowserDialog(self, account_id)
        if dlg.exec() and dlg.picked:
            for item in dlg.picked:
                kind = "folder" if item["is_folder"] else "file"
                config.add_history_entry(self._cfg, {
                    "display_name": item["name"],
                    "kind": kind,
                    "file_id": item["id"],
                    "resource_key": item.get("resource_key"),
                    "url": "",
                    "account_id": account_id,
                })
                self._resolve(item["id"], item.get("resource_key"), kind,
                              preview=False)
            config.save(self._cfg)
            self._refresh_history_panel()

    def _on_download_requested(self, text: str, preview: bool):
        parsed = parse_resource(text)
        if not parsed:
            QMessageBox.warning(
                self, "Unrecognized Link",
                "Could not find a supported link in:\n\n"
                f"{text}\n\nPaste a Google Drive, Dropbox, or Frame.io link.")
            return

        if parsed.service == SERVICE_DROPBOX:
            acct = self._cfg.get("active_dropbox_account_id", "")
            if not acct or not any(a["id"] == acct
                                   for a in dropbox_accounts.list_accounts()):
                accounts = dropbox_accounts.list_accounts()
                if accounts:
                    acct = accounts[0]["id"]
                    self._cfg["active_dropbox_account_id"] = acct
                    config.save(self._cfg)
                else:
                    QMessageBox.warning(
                        self, "No Dropbox Account",
                        "Connect a Dropbox account first.\n\n"
                        "Open Accounts and click '+ Add Dropbox Account'.")
                    return
            self._panel.clear_link()
            self._resolve_dropbox(parsed.file_id, acct, url=text)
            return

        if parsed.service == SERVICE_FRAMEIO:
            self._panel.clear_link()
            self._resolve_frameio(parsed.file_id, url=text)
            return

        # Drive
        if self._panel.is_anon_mode():
            if parsed.kind == KIND_FOLDER:
                QMessageBox.information(
                    self, "Folder Not Supported",
                    "Folder downloads require a connected Google account.\n\n"
                    "Connect an account in Accounts, or paste a single-file link.")
                return
            self._panel.clear_link()
            self._resolve_anonymous(parsed.file_id, parsed.resource_key, url=text)
            return

        if not self._panel.current_account_id():
            QMessageBox.warning(self, "No Account",
                                "Connect a Google Drive account first.")
            return
        self._panel.clear_link()
        self._resolve(parsed.file_id, parsed.resource_key, parsed.kind, preview,
                      url=text)

    def _resolve(self, file_id: str, resource_key, kind: str, preview: bool,
                 url: str = ""):
        account_id = self._panel.current_account_id()
        dest = self._cfg.get("destination_dir") or str(Path.home() / "Downloads")
        token = str(uuid.uuid4())
        self._titlebar.update_status("Reading link…", dot_color=TEAL)
        worker = ResolveWorker(
            token, file_id, resource_key, kind, account_id, dest,
            self._cfg.get("workspace_export_enabled", True), preview,
            self._progress_queue, url=url)
        threading.Thread(target=worker.run, daemon=True).start()

    def _resolve_anonymous(self, file_id: str, resource_key, url: str = ""):
        dest = self._cfg.get("destination_dir") or str(Path.home() / "Downloads")
        token = str(uuid.uuid4())
        self._titlebar.update_status("Checking public link…", dot_color=TEAL)
        worker = AnonResolveWorker(token, file_id, resource_key, dest,
                                   self._progress_queue, url=url)
        threading.Thread(target=worker.run, daemon=True).start()

    def _resolve_dropbox(self, shared_link_url: str, account_id: str, url: str = ""):
        dest = self._cfg.get("destination_dir") or str(Path.home() / "Downloads")
        token = str(uuid.uuid4())
        self._titlebar.update_status("Reading Dropbox link…", dot_color=TEAL)
        worker = DropboxResolveWorker(token, shared_link_url, account_id,
                                      dest, self._progress_queue, url=url)
        threading.Thread(target=worker.run, daemon=True).start()

    def _resolve_frameio(self, file_id: str, url: str = ""):
        dest = self._cfg.get("destination_dir") or str(Path.home() / "Downloads")
        token = str(uuid.uuid4())
        self._titlebar.update_status("Reading Frame.io link…", dot_color=TEAL)
        worker = FrameioResolveWorker(token, file_id, dest,
                                      self._progress_queue, url=url)
        threading.Thread(target=worker.run, daemon=True).start()

    def _on_anon_mode_changed(self, on: bool):
        self._cfg["anonymous_mode_enabled"] = on
        config.save(self._cfg)

    # ── Progress polling ──────────────────────────────────────────────────────────
    def _poll_progress(self):
        try:
            while True:
                msg = self._progress_queue.get_nowait()
                kind = msg[0]
                if kind == "progress":
                    self._call_file_row(msg[1], "update_progress", msg[2])
                    self._update_tile_counts(msg[1])
                elif kind == "status":
                    self._call_file_row(msg[1], "set_status", msg[2])
                elif kind == "retrying":
                    self._call_file_row(msg[1], "set_retrying", msg[2])
                elif kind == "quota_fallback":
                    self._call_file_row(msg[1], "set_quota_fallback")
                elif kind == "verifying":
                    self._call_file_row(msg[1], "set_verifying")
                elif kind == "done":
                    self._on_download_done(msg[1], msg[2])
                elif kind == "error":
                    self._on_download_error(msg[1], msg[2])
                elif kind == "cancelled":
                    self._active_workers.pop(msg[1], None)
                    self._call_file_row(msg[1], "set_paused")
                    self._update_tile_counts(msg[1])
                    self._start_next_downloads()
                elif kind == "resolve_status":
                    self._titlebar.update_status(msg[2], dot_color=TEAL)
                elif kind == "resolve_done":
                    self._handle_resolve_done(msg[2])
                elif kind == "resolve_error":
                    self._init_drive()
                    QMessageBox.warning(self, "Could Not Read Link", msg[2])
                elif kind == "repair_done":
                    self._apply_repair(msg[1], msg[2])
        except queue.Empty:
            pass
        self._queue_panel.update_active_count(len(self._active_workers))

    # ── Resolve → queue ───────────────────────────────────────────────────────────
    def _handle_resolve_done(self, payload: dict):
        svc = payload.get("service", SERVICE_DRIVE)
        if payload.get("is_anonymous") or svc in (SERVICE_DROPBOX, SERVICE_FRAMEIO):
            self._titlebar.update_status("Downloading…", _th_stone(),
                                         dot_color=_th_stone())
        else:
            self._init_drive()  # reset titlebar status
        # Record resolved item in history using the real Drive name.
        if payload.get("file_id") and payload.get("group_name"):
            config.add_history_entry(self._cfg, {
                "display_name": payload["group_name"],
                "kind": payload.get("kind", "file"),
                "file_id": payload["file_id"],
                "resource_key": payload.get("resource_key"),
                "url": payload.get("url", ""),
                "account_id": payload.get("account_id", ""),
            })
            config.save(self._cfg)
            self._refresh_history_panel()
        if payload.get("n_files", 0) == 0:
            skipped = payload.get("skipped", [])
            extra = ("\n\nSkipped:\n" + "\n".join(
                f"  • {p} — {r}" for p, r in skipped[:6])) if skipped else ""
            QMessageBox.information(
                self, "Nothing to Download",
                f"'{payload.get('group_name')}' has no downloadable files.{extra}")
            return
        if payload.get("preview"):
            dlg = PreviewDialog(self, payload)
            if not (dlg.exec() and dlg.confirmed):
                return
        if not self._check_disk_space(payload):
            return
        self._queue_payload(payload)

    def _check_disk_space(self, payload: dict) -> bool:
        """Warn (and let the user bail) if the destination lacks free space.

        Returns True to proceed. Workspace exports have unknown size; they are
        excluded from the total, so a small headroom margin is applied."""
        total = payload.get("total_size", 0)
        if total <= 0:
            return True
        dest = payload.get("destination") or self._cfg.get("destination_dir", "")
        probe = dest
        while probe and not os.path.exists(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        try:
            free = shutil.disk_usage(probe or str(Path.home())).free
        except OSError:
            return True
        if total <= free:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Not Enough Disk Space")
        box.setText(f"This download needs ~{_fmt_size(total)} but only "
                    f"{_fmt_size(free)} is free at the destination.")
        box.setInformativeText("Download anyway?")
        box.setStandardButtons(QMessageBox.StandardButton.Yes
                               | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _queue_payload(self, payload: dict):
        job_id = payload["job_id"]
        entries = payload["entries"]
        kind = payload.get("kind", "file")
        tile = self._tiles.get(job_id)
        if tile is None:
            tile = DownloadTile(job_id, payload.get("group_name", "Download"),
                                kind, app=self)
            self._tiles[job_id] = tile
            self._queue_panel.add_tile(job_id, tile)
        paths = [e.local_path for e in entries]
        try:
            root_dir = (os.path.commonpath(paths) if len(paths) > 1
                        else os.path.dirname(paths[0]))
        except ValueError:
            root_dir = os.path.dirname(paths[0])
        tile.set_destination(root_dir)
        # Recreate the full directory structure up front, including folders that
        # contain no downloadable files (structure fidelity).
        destination = payload.get("destination", "")
        for rel in payload.get("dir_paths", []):
            try:
                os.makedirs(os.path.join(destination, rel), exist_ok=True)
            except OSError:
                pass
        added = 0
        for entry in entries:
            if self._state.add(entry):
                tile.add_file(entry)
                added += 1
        self._log(f"Queued {added} file(s) from '{payload.get('group_name')}'")
        skipped = payload.get("skipped", [])
        if skipped:
            self._log(f"Skipped {len(skipped)} item(s)")
        self._start_next_downloads()

    # ── Dispatch ────────────────────────────────────────────────────────────────
    def _start_next_downloads(self):
        max_c = int(self._cfg.get("max_concurrent", config.DEFAULT_CONCURRENT))
        available = max_c - len(self._active_workers)
        if available <= 0:
            return
        for entry in self._state.get_queued()[:available]:
            if entry.id in self._active_workers:
                continue
            stop = threading.Event()
            verify = self._cfg.get("verify_checksums", True)
            svc = getattr(entry, "service", SERVICE_DRIVE)
            if svc == SERVICE_DROPBOX:
                worker = DropboxDownloadWorker(
                    entry, self._state, self._progress_queue, stop,
                    self._bucket, verify=verify)
            elif svc == SERVICE_FRAMEIO:
                worker = FrameioDownloadWorker(
                    entry, self._state, self._progress_queue, stop,
                    self._bucket, verify=verify)
            elif entry.is_anonymous:
                worker = AnonDownloadWorker(
                    entry, self._state, self._progress_queue, stop, self._bucket,
                    verify=verify)
            else:
                worker = DownloadWorker(
                    entry, self._state, self._progress_queue, stop, self._bucket,
                    quota_fallback=self._cfg.get("quota_fallback_enabled", True),
                    quota_cleanup=self._cfg.get("quota_fallback_cleanup", True),
                    verify=verify)
            t = threading.Thread(target=worker.run, daemon=True)
            self._active_workers[entry.id] = (t, stop)
            self._call_file_row(entry.id, "set_downloading")
            t.start()

    def _cancel_download(self, entry_id: str):
        if entry_id in self._active_workers:
            _, stop = self._active_workers[entry_id]
            stop.set()
            self._call_file_row(entry_id, "set_pausing")
        else:
            # Not running — remove it outright.
            entry = self._state.get(entry_id)
            self._state.remove(entry_id)
            if entry:
                tile = self._tiles.get(entry.job_id)
                if tile:
                    row = tile.get_file_row(entry_id)
                    if row:
                        row.setParent(None)
                        row.deleteLater()
                        tile._rows.pop(entry_id, None)
                        tile.update_counts()

    def _pause_download(self, entry_id: str):
        if entry_id in self._active_workers:
            _, stop = self._active_workers[entry_id]
            stop.set()
            self._call_file_row(entry_id, "set_pausing")
        else:
            self._state.update(entry_id, status=STATUS_PAUSED)
            self._call_file_row(entry_id, "set_paused")

    def _resume_download(self, entry_id: str):
        if entry_id in self._active_workers:
            return
        self._state.update(entry_id, status=STATUS_QUEUED, error=None)
        self._call_file_row(entry_id, "set_queued")
        self._start_next_downloads()

    def _call_file_row(self, entry_id: str, method: str, *args):
        entry = self._state.get(entry_id)
        if not entry:
            return
        tile = self._tiles.get(entry.job_id)
        if not tile:
            return
        row = tile.get_file_row(entry_id)
        if row and hasattr(row, method):
            getattr(row, method)(*args)

    def _update_tile_counts(self, entry_id: str):
        entry = self._state.get(entry_id)
        if entry:
            tile = self._tiles.get(entry.job_id)
            if tile:
                tile.update_counts()

    def _on_download_done(self, entry_id: str, local_path: str):
        self._active_workers.pop(entry_id, None)
        self._call_file_row(entry_id, "set_done", local_path)
        self._update_tile_counts(entry_id)
        entry = self._state.get(entry_id)
        if entry:
            self._log(f"Downloaded: {entry.file_name} → {local_path}")
            self._maybe_notify_group(entry.job_id, entry.group_name)
        self._start_next_downloads()

    def _on_download_error(self, entry_id: str, msg: str):
        self._active_workers.pop(entry_id, None)
        self._call_file_row(entry_id, "set_failed", msg)
        self._update_tile_counts(entry_id)
        entry = self._state.get(entry_id)
        self._log(f"Error: {entry.file_name if entry else entry_id} — {msg}")
        self._start_next_downloads()

    def _maybe_notify_group(self, job_id: str, group_name: str):
        if not self._cfg.get("notify_on_complete", True):
            return
        # Notify only once the whole group has finished (nothing pending and no
        # worker still running for it).
        group_entries = [e for e in self._state.all() if e.job_id == job_id]
        if not group_entries:
            return
        if any(e.status in (STATUS_QUEUED, STATUS_IN_PROGRESS, STATUS_PAUSED)
               for e in group_entries):
            return
        group_ids = {e.id for e in group_entries}
        if any(eid in group_ids for eid in self._active_workers):
            return
        done = sum(1 for e in group_entries if e.status == STATUS_COMPLETED)
        failed = sum(1 for e in group_entries if e.status == STATUS_FAILED)
        msg = f"{done} file(s) downloaded"
        if failed:
            msg += f", {failed} failed"
        notify.notify("Pushdown", msg, subtitle=group_name or "")

    def _remove_tile(self, job_id: str):
        # Stop any running workers in this tile, then drop entries + tile.
        tile = self._tiles.get(job_id)
        if not tile:
            return
        for eid in list(tile.rows.keys()):
            if eid in self._active_workers:
                _, stop = self._active_workers[eid]
                stop.set()
        for e in self._state.all():
            if e.job_id == job_id:
                self._state.remove(e.id)
        self._queue_panel.remove_tile(job_id)
        self._tiles.pop(job_id, None)

    def _clear_completed(self):
        self._state.clear_completed()
        empty_jobs = []
        for job_id, tile in list(self._tiles.items()):
            tile.remove_completed_rows()
            if not tile.rows:
                empty_jobs.append(job_id)
        for job_id in empty_jobs:
            self._queue_panel.remove_tile(job_id)
            self._tiles.pop(job_id, None)

    # ── Verify & repair ───────────────────────────────────────────────────────────
    def _verify_and_repair(self):
        self._titlebar.update_status("Verifying downloaded files…", dot_color=TEAL)
        completed = [e for e in self._state.all()
                     if e.status == STATUS_COMPLETED and not e.is_workspace_export]
        threading.Thread(target=self._verify_worker, args=(completed,),
                         daemon=True).start()

    def _verify_worker(self, entries: list):
        bad = []
        for e in entries:
            ok, _reason = drivelib.verify_file(e.local_path, e.file_size,
                                               e.md5_checksum)
            if not ok:
                bad.append(e.id)
        self._progress_queue.put(("repair_done", bad, len(entries)))

    def _apply_repair(self, bad_ids: list, n_checked: int):
        self._init_drive()
        if not bad_ids:
            QMessageBox.information(self, "Verify & Repair",
                                   f"Checked {n_checked} file(s). All good.")
            return
        requeued = 0
        for eid in bad_ids:
            entry = self._state.get(eid)
            if not entry:
                continue
            try:
                if os.path.exists(entry.local_path):
                    os.remove(entry.local_path)
            except OSError:
                pass
            self._state.update(eid, status=STATUS_QUEUED, bytes_downloaded=0,
                               error=None)
            tile = self._tiles.get(entry.job_id)
            if tile is None:
                self._rebuild_tile_for_entry(entry)
                tile = self._tiles.get(entry.job_id)
            if tile and tile.get_file_row(eid) is None:
                tile.add_file(self._state.get(eid))
            self._call_file_row(eid, "set_queued")
            requeued += 1
        QMessageBox.information(
            self, "Verify & Repair",
            f"Checked {n_checked} file(s). Re-downloading {requeued} "
            "incomplete/corrupt file(s).")
        self._start_next_downloads()

    # ── Startup ───────────────────────────────────────────────────────────────────
    def _handle_startup_state(self):
        pending = self._state.get_pending()
        # Rebuild a tile per job that still has unfinished entries.
        by_job: dict[str, list] = defaultdict(list)
        for entry in self._state.all():
            if entry.status in (STATUS_QUEUED, STATUS_IN_PROGRESS, STATUS_PAUSED):
                by_job[entry.job_id].append(entry)
        for job_id, entries in by_job.items():
            for e in entries:
                if e.status == STATUS_IN_PROGRESS:
                    self._state.update(e.id, status=STATUS_QUEUED)
                    e.status = STATUS_QUEUED
            self._rebuild_tile(job_id, entries)
        if pending:
            self._show_resume_dialog(len(pending))

    def _rebuild_tile_for_entry(self, entry):
        self._rebuild_tile(entry.job_id, [entry])

    def _rebuild_tile(self, job_id: str, entries: list):
        if not entries:
            return
        if job_id in self._tiles:
            tile = self._tiles[job_id]
        else:
            kind = "folder" if any(e.rel_path for e in entries) or len(entries) > 1 \
                else "file"
            tile = DownloadTile(job_id, entries[0].group_name or "Download",
                                kind, app=self)
            self._tiles[job_id] = tile
            self._queue_panel.add_tile(job_id, tile)
            paths = [e.local_path for e in entries]
            try:
                root = (os.path.commonpath(paths) if len(paths) > 1
                        else os.path.dirname(paths[0]))
            except ValueError:
                root = os.path.dirname(paths[0])
            tile.set_destination(root)
        for entry in entries:
            if tile.get_file_row(entry.id) is None:
                tile.add_file(entry)

    def _show_resume_dialog(self, n: int):
        s = "s" if n != 1 else ""
        box = QMessageBox(self)
        box.setWindowTitle("Resume Downloads")
        box.setText(f"Resume {n} incomplete download{s}?")
        box.setInformativeText("They continue from the exact byte they stopped at.")
        box.setStandardButtons(QMessageBox.StandardButton.Yes
                               | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.Yes)
        if box.exec() == QMessageBox.StandardButton.Yes:
            for e in self._state.get_pending():
                if e.status == STATUS_PAUSED:
                    self._state.update(e.id, status=STATUS_QUEUED)
                    self._call_file_row(e.id, "set_queued")
            QTimer.singleShot(200, self._start_next_downloads)
        else:
            for e in self._state.get_pending():
                self._state.update(e.id, status=STATUS_PAUSED)
                self._call_file_row(e.id, "set_paused")

    # ── Logging ─────────────────────────────────────────────────────────────────
    def _log(self, message: str):
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(LOG_PATH, "a") as f:
                f.write(f"[{stamp}] {message}\n")
        except OSError:
            pass

    # ── Quit handling ─────────────────────────────────────────────────────────────
    def closeEvent(self, event):
        """Confirm before quitting with active downloads. Quitting is safe — every
        in-flight file resumes from its exact byte on the next launch — so this is a
        heads-up, not a data-loss warning."""
        n = len(self._active_workers)
        if n > 0:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Quit Pushdown?")
            box.setText(f"{n} download(s) are still in progress.")
            box.setInformativeText("They'll resume from where they stopped next "
                                   "time you open Pushdown. Quit now?")
            box.setStandardButtons(QMessageBox.StandardButton.Cancel
                                   | QMessageBox.StandardButton.Yes)
            box.setDefaultButton(QMessageBox.StandardButton.Cancel)
            if box.exec() != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            # Signal workers to flush their partials so resume is byte-accurate.
            for _t, stop in self._active_workers.values():
                stop.set()
        event.accept()


# ── macOS niceties ───────────────────────────────────────────────────────────────
def _fix_macos_app_name(name: str) -> None:
    try:
        import ctypes
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.sel_registerName.restype = ctypes.c_void_p
        send = objc.objc_msgSend
        send.restype = ctypes.c_void_p

        def msg(obj, sel, *args):
            send.argtypes = ([ctypes.c_void_p, ctypes.c_void_p]
                             + [type(a) for a in args])
            return send(obj, objc.sel_registerName(sel.encode()), *args)

        ns_str = msg(objc.objc_getClass(b"NSString"), "stringWithUTF8String:",
                     ctypes.c_char_p(name.encode()))
        proc = msg(objc.objc_getClass(b"NSProcessInfo"), "processInfo")
        msg(proc, "setProcessName:", ctypes.c_void_p(ns_str))
    except Exception:
        pass


if __name__ == "__main__":
    import sys
    _fix_macos_app_name("Pushdown")
    app = QApplication(sys.argv)
    app.setApplicationName("Pushdown")
    app.setApplicationDisplayName("Pushdown")
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyRegular
        NSApplication.sharedApplication().setActivationPolicy_(
            NSApplicationActivationPolicyRegular)
    except Exception:
        pass
    window = App()
    window.prepare_glass_panels()
    window.show()
    QTimer.singleShot(0, window.apply_glass_panels)
    sys.exit(app.exec())
