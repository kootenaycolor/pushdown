#!/usr/bin/env bash
# release.sh — Sign, notarize, and package Pushdown.app for public distribution.
#
# Usage:  bash release.sh [version]
#   e.g.  bash release.sh 1.2
#
# Prerequisites (one-time setup):
#   1. Apple Developer account (/yr)
#   2. Developer ID Application certificate in Keychain
#   3. App-specific password from appleid.apple.com
#   4. brew install create-dmg
#   5. Store credentials in ~/.pushdown_release_env:
#        export APPLE_ID="you@email.com"
#        export APPLE_TEAM_ID="XXXXXXXXXX"
#        export APPLE_APP_PASSWORD="xxxx-xxxx-xxxx-xxxx"
#        export SIGNING_IDENTITY="Developer ID Application: Your Name (TEAMID)"
#
# Dev loop is unaffected — use build.sh for day-to-day work.

set -euo pipefail

APP_NAME="Pushdown"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DIST="$SCRIPT_DIR/dist"

ENV_FILE="$HOME/.pushdown_release_env"
if [[ -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi

VERSION="${1:-1.0}"
DMG_FINAL="$DIST/${APP_NAME}-${VERSION}.dmg"
DMG_SCRATCH="$DIST/${APP_NAME}.dmg"

: "${APPLE_ID:?Set APPLE_ID in ~/.pushdown_release_env}"
: "${APPLE_TEAM_ID:?Set APPLE_TEAM_ID in ~/.pushdown_release_env}"
: "${APPLE_APP_PASSWORD:?Set APPLE_APP_PASSWORD in ~/.pushdown_release_env}"
: "${SIGNING_IDENTITY:?Set SIGNING_IDENTITY in ~/.pushdown_release_env}"

export SIGNING_IDENTITY

log()   { echo "$(tput bold 2>/dev/null)[release]$(tput sgr0 2>/dev/null) $*"; }
error() { echo "$(tput bold 2>/dev/null)[error]$(tput setaf 1 2>/dev/null)$(tput sgr0 2>/dev/null) $*" >&2; }

# ── Pre-flight ─────────────────────────────────────────────────────────────────
log "Pre-flight…"

for cmd in codesign xcrun hdiutil; do
  command -v "$cmd" &>/dev/null || { error "$cmd not found. Install Xcode CLI tools."; exit 1; }
done

if ! security find-identity -v -p codesigning | grep -qF "$SIGNING_IDENTITY"; then
  error "Signing identity not found in keychain: $SIGNING_IDENTITY"
  exit 1
fi

[[ -f "$SCRIPT_DIR/build.sh" ]] || { error "build.sh not found"; exit 1; }

# ── Step 1: Build bundled DMG app ──────────────────────────────────────────────
log "Building bundled app (bash build.sh --dmg)…"
bash "$SCRIPT_DIR/build.sh" --dmg

# build.sh --dmg produces dist/Pushdown.app (signed) + dist/Pushdown.dmg (ad-hoc)
# The DMG staging app was signed with SIGNING_IDENTITY by build.sh above.
# We need to notarize the DMG that was created.
[[ -f "$DMG_SCRATCH" ]] || { error "build.sh --dmg did not produce $DMG_SCRATCH"; exit 1; }

# ── Step 2: Sign the DMG ───────────────────────────────────────────────────────
log "Signing DMG…"
codesign --force -s "$SIGNING_IDENTITY" "$DMG_SCRATCH"

# ── Step 3: Notarize the DMG ──────────────────────────────────────────────────
log "Notarizing DMG (~2 min)…"
NOTARIZE_OUT=$(xcrun notarytool submit "$DMG_SCRATCH" \
  --apple-id    "$APPLE_ID" \
  --team-id     "$APPLE_TEAM_ID" \
  --password    "$APPLE_APP_PASSWORD" \
  --wait 2>&1) || {
  error "Notarization failed:"
  echo "$NOTARIZE_OUT" >&2
  exit 1
}
echo "$NOTARIZE_OUT"

if ! echo "$NOTARIZE_OUT" | grep -qi "status: Accepted" && \
   ! echo "$NOTARIZE_OUT" | grep -qi "\bAccepted\b"; then
  error "Notarization not accepted. Check output above."
  exit 1
fi

# ── Step 4: Staple ────────────────────────────────────────────────────────────
log "Stapling ticket…"
xcrun stapler staple  "$DMG_SCRATCH"
xcrun stapler validate "$DMG_SCRATCH"

# ── Step 5: Rename to versioned filename ──────────────────────────────────────
mv "$DMG_SCRATCH" "$DMG_FINAL"

DMG_SIZE=$(du -sh "$DMG_FINAL" | cut -f1)

log ""
log "Release complete!"
log "  DMG ($DMG_SIZE):  dist/${APP_NAME}-${VERSION}.dmg"
log ""
log "Signed, notarized, and stapled. Safe to share."
