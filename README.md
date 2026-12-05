# Pushdown

A native macOS app for **downloading** files and entire folder trees *from* Google
Drive to local disk — including from links that were shared with you or made public
by someone else. It is the inverse of [Uplift](../uplift) and shares its design
system, threading model, and resumable transfer-state machine.

---

## Features

- **Paste a Drive link** (file or folder) — or browse My Drive / "Shared with me"
- **Whole folder trees**, recreated on disk with their exact structure — never a zip
- **Resumable downloads** — `bytes_downloaded` is saved continuously; an interrupted
  overnight download continues from the **exact byte** on the next launch
- **Pause / Resume / Stop**, surviving full app restarts (HTTP `Range` resume)
- **Quota fallback** — when a public file hits its owner's download cap
  (`downloadQuotaExceeded`), Pushdown copies it into your Drive and downloads the
  copy, then cleans the copy up. Toggleable, on by default
- **Works for three ownership cases** — files you own, files shared with you, and
  "anyone with the link" files you don't own
- **Resource keys** (`?resourcekey=…`) forwarded so link-shared items don't 404
- **Shared Drives** supported (`supportsAllDrives` everywhere)
- **Google Workspace docs** exported to Office formats (Docs→`.docx`, Sheets→`.xlsx`,
  Slides→`.pptx`, Drawings→`.png`)
- **Dry-run preview** — see the full tree and total size before downloading
- **Verify & repair** — size/md5 check after each file; re-download anything incomplete
- **Parallel downloads** with a configurable cap, **bandwidth limiting**, **desktop
  notifications**, **multi-account switching**, and **dark/light themes**

---

## Requirements

- macOS 12+
- Python 3.11+ with pip (developed on 3.14)
- A Google Cloud project with the Drive API enabled (setup below)

---

## Installation

```bash
pip3 install -r requirements.txt

# Run directly
python3 main.py

# Or build a standalone .app (macOS)
bash build.sh
```

On first launch, open **Accounts** (top right) to connect a Google Drive account.

---

## Scopes — which one, and why

Pushdown requests a single OAuth scope:

```
https://www.googleapis.com/auth/drive
```

**Why the full scope and not something narrower:**

| Candidate scope | Can download link-shared files you don't own? | Can run the quota-copy fallback? |
| --- | --- | --- |
| `drive.file` | ❌ only sees files the app itself created | ❌ |
| `drive.readonly` | ✅ reads anything the link grants | ❌ cannot create the copy |
| **`drive`** | ✅ | ✅ |

The headline **quota fallback** must `files.copy` the locked file **into your Drive**
(a write) and later `files.delete` that copy. Reading arbitrary link-shared files
already needs more than `drive.file`, and the copy step needs write access that
`drive.readonly` forbids. The narrowest single scope that covers *both* reading any
link-accessible file *and* copying it is full `drive`.

If you never need the quota fallback, you can change `SCOPES` in
[`drive_accounts.py`](drive_accounts.py) to `drive.readonly` for download-only,
least-privilege operation — but the quota fallback will then be unavailable. Tokens
are scoped, so changing this requires re-connecting each account.

---

## Google Drive Setup

You need a `credentials.json` from Google Cloud Console.

1. Go to [console.cloud.google.com](https://console.cloud.google.com) → create or
   select a project.
2. **APIs & Services → Library** → search **Google Drive API** → **Enable**.
3. **APIs & Services → OAuth consent screen** → choose **External** → fill in the app
   name, support email, and developer contact. Under **Test users**, add your Google
   account email.
4. **APIs & Services → Credentials** → **+ Create Credentials → OAuth client ID** →
   application type **Desktop app** → **Create**.
5. **Download JSON** — this is your `credentials.json`.
6. In Pushdown → **Accounts → + Add Account** → enter a nickname, select the
   `credentials.json`, and click **Connect**. A browser window opens for sign-in;
   approve it. The token is stored in the macOS Keychain (never written in plaintext).

> The Drive API is free for personal use. No billing required.

### Anonymous mode

Toggle **Anonymous mode** in the link panel to download a single public
("anyone with the link") Google Drive file **without a connected account**.

**What it does:**
- Sends a request to the `drive.usercontent.google.com` download endpoint with
  `confirm=t` — the same approach used by tools like gdown.
- Streams the file in chunks, resumes via HTTP `Range`, and verifies size on
  completion (md5 is not available without the API).
- The filename is derived from the `Content-Disposition` response header; if the
  header is absent, the file is saved as `<file_id>.download`.

**Hard limits — read before using:**
- **Single files only.** Folders require an authenticated account to enumerate
  their children (`files.list` is an authenticated API call). Pasting a folder
  URL in anonymous mode shows an error without attempting any network request.
- **Public files only.** Files that require sign-in or are restricted to specific
  users will fail with a clear message prompting you to connect an account.
- **Best-effort, not guaranteed.** The `usercontent` download endpoint is
  undocumented and may be rate-limited, blocked, or changed by Google at any
  time without notice. Authenticated downloads are always preferred when an
  account is connected.
- **No quota fallback, no Workspace export.** Both features require API calls
  that can only be made with a signed-in account.

**When to use it:**
Anonymous mode is useful for downloading a single public file quickly, without
going through the OAuth consent flow. For anything else — folders, restricted
files, Workspace docs, or reliable production use — connect a Google account.

### Link history

Pushdown keeps a list of the last 25 Drive links and browser selections you've
used. Clicking into the link field shows a dropdown with each item listed by its
resolved Drive name (not the raw URL). Selecting an entry fills the field with a
resolvable URL.

History is stored locally in `~/.pushdown-config.json` under the `link_history`
key — only file/folder names and IDs, nothing that reveals the content of your
files. Select **— Clear history —** at the bottom of the dropdown to remove all
entries immediately.

### Shared accounts with Uplift

Pushdown and Uplift share the same account store (`~/.drive-accounts/`). An
account added in either app is immediately available in the other — no need to
sign in twice.

### Credential storage

Pushdown stores OAuth tokens in **local files by default** — not the macOS
Keychain. Unsigned and developer-run Python apps receive error -25244 from the
Security framework when they attempt Keychain access, which previously caused a
fatal error dialog. Local files are chmod 600 and written atomically.

| Content | Path |
| --- | --- |
| OAuth token | `~/.pushdown/accounts/<account_id>/token.json` |
| OAuth client credentials | `~/.pushdown/accounts/<account_id>/credentials.json` |

**Do not commit these files** — they are equivalent to passwords. They are
already covered by `.gitignore` (`~/.pushdown/` is excluded).

Removing an account (Accounts → ✕) deletes both files for that account.

**Optional: opt into macOS Keychain** by launching with the environment variable:

```bash
PUSHDOWN_USE_KEYCHAIN=1 python3 main.py
```

When enabled, Pushdown tries the Keychain first and falls back to the local
files if the Keychain call fails.

---

## Usage

1. Connect an account in **Accounts**.
2. Pick a **Save to** destination folder.
3. Paste a Google Drive link (file or folder) and click **Download** — or click
   **Preview** to inspect the tree and total size first.
4. Or click **Browse Drive…** to pick from My Drive / Shared with me.
5. Watch per-file progress, speed, and ETA. **⏸** pauses; **▶** resumes from the exact
   byte — even after quitting and relaunching the app.
6. **Verify & Repair** (queue toolbar) re-checks completed files and re-downloads any
   that are incomplete or corrupt.

The **Quota fallback** toggle (on by default) copies a quota-locked public file into
your Drive, downloads the copy, then deletes it. When it kicks in, the file row shows
"Quota hit — copying to your Drive…".

---

## How resume works (the headline feature)

Uplift persists a resumable upload URI and asks the server how many bytes it confirmed.
Pushdown inverts this: the **local partial file is authoritative**.

1. Each file streams to `…/<name>.part`.
2. `bytes_downloaded` is saved to `~/.pushdown-state.json` as it goes.
3. On resume (including after a full restart), Pushdown reads the actual `.part` size
   and sends `Range: bytes=<size>-`. Drive replies `206 Partial Content` and Pushdown
   appends. If the server ignores the Range (`200`), it restarts cleanly; `416` means
   the file is already complete.
4. After the bytes are in, it verifies size/md5 and atomically renames `.part` → final.

---

## File structure

```
pushdown/
├── main.py            # UI + worker/queue + the streaming download loop (PyQt6)
├── drive.py           # Drive API + streaming download engine, planner, quota fallback
├── drive_accounts.py  # Multi-account OAuth + Keychain credential storage
├── state.py           # Download session persistence (~/.pushdown-state.json)
├── config.py          # App settings (~/.pushdown-config.json)
├── links.py           # Drive link / ID / resource-key parser
├── notify.py          # macOS desktop notifications
├── build.sh           # Builds Pushdown.app (macOS)
├── tests/             # pytest unit + integration tests
├── fonts/             # Proxima Nova + Lato
├── design/            # App icon
└── requirements.txt
```

State, config, and Keychain entries are all `pushdown`-namespaced, so Pushdown and
Uplift never collide.

---

## Tests

```bash
QT_QPA_PLATFORM=offscreen python3 -m pytest tests/ -q
```

Covers the link parser, state persistence, the folder-recursion planner, filename
collision de-dup, resume-offset logic, the streaming download (mocked transport),
the quota-fallback path, and an end-to-end pause→restart→resume.

## Icon

House icon scheme (2026-12-05): Kootenay Color (`#1E45D6`) flat Liquid Glass tile, white Material Symbols `download_for_offline`, with the flagship frame. Editable source: `assets/icons/mac/Pushdown.icon`; `build.sh` copies its `.icns` and `Assets.car`. Re-make or re-colour it with the `icon-kitchen` skill (`mac_icon.py … --group kc --flagship`). Icon Kitchen set, if a web or phone set is needed: [kc](https://icon.kitchen/i/H4sIAAAAAAAC_0WPTwvCMAzFv0u8ehH8A7sO7x68iYyuTWYha0bXbcjYdzctij2kL7_Ae8kKs-EJR6hWoK4WlggV7Kg82EP7Zwc8ntxZGXX394CKLPvBxFRQ_dXqM6J-4JDMxHnorYQMZAksxjUksREi9gFhyxE_u5KUza5EaJMuBcg4m4SF3oxzPnQ5IskA1WUP0XevVFQrKUlfJCNltql3L27ifN0DTHBRvMv7yKh1wVZrb6x2z-0De8qMcAgBAAA).
