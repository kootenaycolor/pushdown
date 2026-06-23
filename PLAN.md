# Pushdown — Architecture & Plan

Pushdown is the inverse of **Uplift**. Where Uplift uploads local folders to Google
Drive, Pushdown **downloads** files and whole folder trees *from* Drive to local disk —
including from links shared with you or made public by someone else.

It mirrors Uplift's architecture, module boundaries, naming, threading model, and
visual design so the two apps feel like siblings.

---

## Module layout (mirrors Uplift)

| File | Role | Mirrors Uplift |
| --- | --- | --- |
| `main.py` | PyQt6 UI shell, worker queue, progress tiles, `next_chunk`-style download loop | `main.py` |
| `drive.py` | Drive API wrappers, streaming **download** engine, folder planner, quota fallback | `drive.py` |
| `drive_accounts.py` | Multi-account OAuth desktop flow, Keychain credential storage | `drive_accounts.py` |
| `state.py` | `StateManager`, `DownloadEntry`, persistence of resume progress | `state.py` |
| `config.py` | Persistent settings (`~/.pushdown-config.json`) | `config.py` |
| `links.py` | Parse Drive IDs + resource keys from pasted URLs | *(new)* |
| `notify.py` | macOS desktop notifications | *(new)* |

State/config/keychain use `pushdown`-namespaced paths so the two apps never collide.

---

## Threading model (identical to Uplift)

- `App._progress_queue: queue.Queue` — workers push event tuples; the main thread
  drains it on a 100 ms `QTimer` (`_poll_progress`).
- `App._active_workers: {entry_id: (thread, stop_event)}`.
- `_start_next_downloads()` dispatches queued entries up to `MAX_CONCURRENT`
  (configurable; default 3 — "parallel multi-file downloads with a sane cap").
- Each `DownloadWorker.run()` runs in a daemon thread and pushes:
  `("status"|"progress"|"confirmed"|"retrying"|"done"|"error"|"cancelled"
   |"quota_fallback"|"verify"...)`.
- `stop_event` gives sub-chunk pause/cancel response.

## Resume model (the headline feature) — inverse of Uplift's resumable upload

Uplift persists `resumable_uri` + `resumable_progress` and queries the *server* for the
confirmed byte count. Pushdown inverts this: the **local partial file is authoritative**.

1. Stream `files.get(alt=media)` with `requests` (`AuthorizedSession`), `stream=True`.
2. Write to `…/<name>.part` opened in append mode.
3. Persist `bytes_downloaded` per item to `~/.pushdown-state.json` after each flush.
4. On resume (even after full app restart): read the actual `.part` size on disk → send
   `Range: bytes=<size>-`. Server returns `206 Partial Content` → append. If the server
   returns `200` (ignored Range) we truncate and restart cleanly. `416` → already complete.
5. On completion, verify size (and md5 when available), then atomically rename `.part`
   → final name.

## Link & access handling

- `links.py` parses IDs from `/file/d/<ID>/view`, `/drive/folders/<ID>`, `?id=<ID>`,
  Workspace doc URLs, and bare IDs; captures `?resourcekey=<KEY>`.
- Resource keys are sent via the `X-Goog-Drive-Resource-Keys: <id>/<key>` header on
  every metadata/list/media call, or link-shared items 404.
- Works for: files you own, files shared with you, and "anyone with the link" files you
  do not own — your OAuth token reads all three when the link grants access.
- Before queueing, read metadata and check `capabilities.canDownload`; skip with a clear
  message if download is disabled.
- Abuse-flagged / very large files: retry the media request with `acknowledgeAbuse=true`.
- Shared Drives: `supportsAllDrives=true` + `includeItemsFromAllDrives=true` everywhere.
- Local filename collisions (Drive allows dupes in one folder, the FS does not):
  de-duplicate by appending ` (1)`, ` (2)`, … before the extension.

## Quota fallback (downloadQuotaExceeded)

Public/shared files have a per-file download cap tied to the owner, surfaced as a `403`
with reason `downloadQuotaExceeded`. We cannot raise someone else's quota, so:

1. `files.copy` the file into **my** Drive (the copy does not carry the quota lock).
2. Download my copy.
3. Optionally `files.delete` the copy afterward.

Toggleable in the UI, **default on**, and reported per item when used.

## Scope (least privilege that still allows the quota-copy fallback)

`https://www.googleapis.com/auth/drive`.

Rationale: downloading arbitrary link-shared files you don't own needs more than
`drive.file` (which only sees app-created files). Pure downloads could use
`drive.readonly`, but the headline **quota-copy fallback must create a copy in your Drive
(a write)**, which `drive.readonly` forbids. The narrowest single scope covering *both*
reading any link-accessible file *and* copying it is full `drive`. Documented in README.

---

## Ordered task list

1. **Scaffold** — assets, requirements, `.gitignore`, git, `drive_accounts.py`. ← done
2. **`links.py`** + unit tests (ID/resourcekey extraction, every URL shape).
3. **`state.py`** — `DownloadEntry` + `StateManager` + resume offset + tests.
4. **`config.py`** — defaults, load/save.
5. **`drive.py`** — metadata, streaming download w/ Range resume, folder planner
   (collision de-dup), quota fallback, Workspace export + tests (mocked API).
6. **`main.py`** — full PyQt6 UI mirroring Uplift's design + worker queue.
7. **Polish** — dry-run preview, size/md5 verify, verify-and-repair pass, bandwidth
   limit, parallel cap, desktop notifications.
8. **Docs/packaging** — README (scope + credentials steps), PROGRESS.md, `build.sh`.

## Definition of done (tonight)

- Paste a public "anyone with the link" folder URL I don't own → pick a destination →
  full tree downloads with correct structure.
- Quit mid-download, relaunch → resumes from the exact byte.
- Quota-exceeded fallback works end to end.
- Tests pass; PROGRESS.md + README.md complete; app launches clean.
