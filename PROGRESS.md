# Pushdown — Progress

_Last updated: 2026-06-22, autonomous build session._

## Status: core complete, all definition-of-done items met, 106 tests passing.

```
QT_QPA_PLATFORM=offscreen python3 -m pytest tests/ -q   →   106 passed
```

---

## What works (built and tested)

### Engine (`drive.py`)
- `stream_download()` — streams `files.get(alt=media)` with a requests
  `AuthorizedSession`, writes to `<name>.part`, reports sub-chunk progress, checks a
  stop event every 1 MB, and throttles via a shared `TokenBucket`.
- **Resume via HTTP Range** — reads the partial's on-disk size and sends
  `Range: bytes=<size>-`; handles `206` (append), `200` (server ignored Range →
  restart), and `416` (already complete). The local file is authoritative.
- **Resource keys** forwarded as `X-Goog-Drive-Resource-Keys: <id>/<key>` on
  metadata, list, and media calls.
- **Abuse-flagged files** retried once with `acknowledgeAbuse=true`.
- **403 classification** → `QuotaExceeded` / `DownloadDisabled` / `AbuseAcknowledgeRequired`.
- **Quota fallback** — `copy_for_quota()` (files.copy) → download the copy →
  `delete_file()` cleanup.
- **Folder planner** `plan_folder_tree()` — BFS recursion, full paging, per-directory
  filename collision de-dup, `canDownload` skip, Workspace export mapping, shortcut +
  trashed + cycle handling, depth guard.
- **Workspace export** — Docs→docx, Sheets→xlsx, Slides→pptx, Drawing→png, via the
  `/export` endpoint.
- **Verification** — `verify_file()` (size + md5).
- **Shared Drives** — `supportsAllDrives` / `includeItemsFromAllDrives` on every call.

### State (`state.py`)
- `DownloadEntry` + `StateManager`, atomic JSON persistence to
  `~/.pushdown-state.json`, dedupe by destination path, group progress, resume-friendly
  restore. Path resolved at call time so tests isolate cleanly.

### Links (`links.py`)
- Parses `/file/d/ID/view`, `/drive/folders/ID`, `/drive/u/0/folders/ID`, `?id=ID`,
  `uc?id=ID`, Workspace doc URLs, and bare IDs; captures `?resourcekey=KEY`.

### UI (`main.py`)
- `DownloadWorker` (mirror of Uplift's `UploadWorker`) with retry/backoff+jitter, quota
  fallback, disk-full detection, pause/cancel, verification, atomic `.part`→final move.
- `ResolveWorker` — off-thread metadata fetch + folder planning → `DownloadEntry` list.
- Full PyQt6 UI mirroring Uplift's design tokens, QSS, and component vocabulary:
  `TitleBar`, `KToggle`, `GradientBar`, `PulsingDot`, `FileRow`, `DownloadTile`,
  `QueuePanel`, `LinkInputPanel`.
- Dialogs: Add Account, Manage Accounts, **Drive Browser** (lazy My Drive + Shared with
  me tree), **Preview** (dry-run tree + total size), Settings.
- Worker queue + 100 ms poll loop, parallel cap, bandwidth limit, start/pause/resume/
  cancel, startup resume dialog, Verify & Repair, Clear Done, desktop notifications.

### Definition of done — all met
- ✅ Paste a public "anyone with the link" folder URL you don't own → pick a
  destination → full tree downloads with correct structure. (Engine + planner +
  ResolveWorker proven by `test_resolve_folder_tree` and the worker tests.)
- ✅ Quit mid-download, relaunch, resume from the exact byte
  (`test_resume_end_to_end`: run 1 stops at byte 3, run 2 sends `Range: bytes=3-`).
- ✅ Quota-exceeded fallback works end to end (`test_worker_quota_fallback`).
- ✅ Tests pass; README + PROGRESS complete; app launches clean (offscreen smoke).

---

## Tests (106)
- `test_links.py` (20) — every URL shape, resource keys, edge cases.
- `test_state.py` (16) — persistence, dedupe, group progress, tolerant load.
- `test_drive.py` (57) — planner, collision, sanitization, shortcut resolution,
  offset, verify, token bucket, 403 classification, streaming download incl.
  resume/restart/416/abuse/resource-key/export.
- `test_worker.py` (11) — success, pause-persists-bytes, verify-fail, quota fallback
  (+ disabled), collision rename, **end-to-end resume across a simulated restart**.
- `test_resolve.py` (~12) — single file, disabled, trashed, pasted shortcut, folder
  tree, App queueing, empty-dir recreation, disk-space check, clear-completed.

---

## Decisions and assumptions
- **Scope = full `drive`.** Least-privilege that still allows the quota-copy fallback.
  Rationale documented in README "Scopes". `drive.readonly` would work for downloads
  only but forbids the copy.
- **Local partial file is authoritative for resume** (inverse of Uplift querying the
  server). Simpler and robust across restarts.
- **Independent storage** from Uplift: `~/.pushdown-*` files and `pushdown-*` Keychain
  services, so the siblings never collide. (They share the same scope, so accounts
  *could* be shared, but keeping them separate is cleaner.)
- **One tile per download action**, grouped by `job_id`; folder trees become many
  `DownloadEntry` rows under one tile. Tiles are rebuilt from state alone on startup —
  no separate jobs file needed.
- **Default parallelism = 3**, capped 1–8 (Settings). Bandwidth limit shared across all
  workers via one `TokenBucket` (0 = unlimited).
- **Workspace docs** default to Office formats. Unsupported Workspace types (Forms,
  Sites) are skipped with a clear reason in the preview/skip list.
- **Filename collisions** resolved by appending ` (1)`, ` (2)`… case-insensitively
  (macOS/Windows-safe), both within a folder batch and against existing disk files.
- **Unsafe Drive names** (containing `/`, `\`, `:`, null, control chars, or
  `.`/`..`/trailing dots) are sanitized so they can't escape the destination dir.
- **Shortcuts** are resolved to their targets: a shortcut-to-folder recurses, a
  shortcut-to-file downloads under the shortcut's name; pasted shortcut links are
  followed too. Unreadable targets are skipped with a note.
- **Resolve-phase resilience**: metadata + folder-listing calls retry transient
  HttpError (429/5xx) and network errors with backoff.
- **Disk-space pre-check** warns before queueing if the destination lacks room.
- **Empty folders** in a tree are still recreated on disk (structure fidelity).

---

## Possible follow-ups (not blocking)
- A persistent in-app log viewer (currently logs to `~/.pushdown-log.txt`).
- Menu-bar / background-running mode like Uplift's tray (currently a normal window).
- `--dmg` portable build with bundled Python (build.sh covers the dev `.app`).
