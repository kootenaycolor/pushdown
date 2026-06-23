"""macOS desktop notifications for Pushdown.

Best-effort: tries pyobjc's UserNotifications/NSUserNotification, then falls back
to `osascript`. Never raises — a failed notification must not break a download.
"""

import shutil
import subprocess


def notify(title: str, message: str, subtitle: str = "") -> None:
    """Post a desktop notification. Silently no-ops if nothing is available."""
    if _notify_pyobjc(title, message, subtitle):
        return
    _notify_osascript(title, message, subtitle)


def _notify_pyobjc(title: str, message: str, subtitle: str) -> bool:
    try:
        from Foundation import NSUserNotification, NSUserNotificationCenter
    except Exception:
        return False
    try:
        note = NSUserNotification.alloc().init()
        note.setTitle_(title)
        if subtitle:
            note.setSubtitle_(subtitle)
        note.setInformativeText_(message)
        center = NSUserNotificationCenter.defaultUserNotificationCenter()
        if center is None:
            return False
        center.deliverNotification_(note)
        return True
    except Exception:
        return False


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _notify_osascript(title: str, message: str, subtitle: str) -> None:
    osa = shutil.which("osascript")
    if not osa:
        return
    script = f'display notification "{_esc(message)}" with title "{_esc(title)}"'
    if subtitle:
        script += f' subtitle "{_esc(subtitle)}"'
    try:
        subprocess.run([osa, "-e", script], check=False,
                       capture_output=True, timeout=5)
    except Exception:
        pass
