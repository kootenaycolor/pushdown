#!/usr/bin/env bash
# Build Pushdown.app for macOS (sibling of Uplift's build.sh).
#
# Uses system Python for dev builds; bundles a complete Python framework into
# the DMG so the receiving machine needs nothing pre-installed.
#
# PyInstaller bundles an older OpenSSL that crashes on macOS 26's xzone
# allocator, so we embed Python ourselves instead. The CFBundleExecutable is a
# compiled C binary because macOS 26 blocks shell scripts as app executables.
#
#   bash build.sh          — fast dev build (requires system Python 3.14)
#   bash build.sh --dmg    — portable DMG with bundled Python (no Python on target)

set -e

MAKE_DMG=0
for arg in "$@"; do
  [ "$arg" = "--dmg" ] && MAKE_DMG=1
done

APP_NAME="Pushdown"
BUNDLE_ID="com.kootenaycolor.pushdown"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DIST="$SCRIPT_DIR/dist/$APP_NAME.app"

PYVER="3.14"
PYFW="/Library/Frameworks/Python.framework/Versions/$PYVER"

echo "Building $APP_NAME.app…"

rm -rf "$DIST"
mkdir -p "$DIST/Contents/MacOS"
mkdir -p "$DIST/Contents/Resources"

# ── Info.plist ──────────────────────────────────────────────────────────────
cat > "$DIST/Contents/Info.plist" << EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>             <string>$APP_NAME</string>
  <key>CFBundleDisplayName</key>      <string>$APP_NAME</string>
  <key>CFBundleIdentifier</key>       <string>$BUNDLE_ID</string>
  <key>CFBundleVersion</key>          <string>1.0</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleExecutable</key>       <string>$APP_NAME</string>
  <key>CFBundlePackageType</key>      <string>APPL</string>
  <key>CFBundleIconFile</key>         <string>AppIcon</string>
  <key>NSHighResolutionCapable</key>  <true/>
  <key>LSMinimumSystemVersion</key>   <string>12.0</string>
</dict>
</plist>
EOF

# ── Compiled C launcher ─────────────────────────────────────────────────────
LAUNCHER_SRC="$SCRIPT_DIR/launcher_stub.c"
cat > "$LAUNCHER_SRC" << 'CSRC'
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <wchar.h>
#include <sys/stat.h>
#include <mach-o/dyld.h>
#include <Python.h>

int main(int argc, char *argv[]) {
    char exec_path[4096];
    uint32_t size = sizeof(exec_path);
    if (_NSGetExecutablePath(exec_path, &size) != 0) {
        fprintf(stderr, "Pushdown: could not resolve executable path\n");
        return 1;
    }
    char *slash = strrchr(exec_path, '/');
    if (!slash) return 1;
    *slash = '\0';

    char resources[4096], main_py[4096];
    snprintf(resources, sizeof(resources), "%s/../Resources", exec_path);
    snprintf(main_py,   sizeof(main_py),   "%s/main.py", resources);

    char py_home[4096];
    struct stat st;
    snprintf(py_home, sizeof(py_home),
        "%s/../Frameworks/Python.framework/Versions/3.14", exec_path);
    if (stat(py_home, &st) != 0 || !S_ISDIR(st.st_mode)) {
        strlcpy(py_home,
            "/Library/Frameworks/Python.framework/Versions/3.14",
            sizeof(py_home));
    }

    chdir(resources);

    PyConfig cfg;
    PyConfig_InitPythonConfig(&cfg);
    PyConfig_SetBytesString(&cfg, &cfg.home, py_home);

    wchar_t prog[4096];
    mbstowcs(prog, exec_path, 4096);
    wcscat(prog, L"/Pushdown");
    PyConfig_SetString(&cfg, &cfg.program_name, prog);

    PyConfig_SetBytesString(&cfg, &cfg.run_filename, main_py);
    cfg.isolated = 0;
    cfg.site_import = 1;

    PyStatus status = Py_InitializeFromConfig(&cfg);
    PyConfig_Clear(&cfg);
    if (PyStatus_Exception(status)) {
        Py_ExitStatusException(status);
    }

    PyRun_SimpleString("import sys, os; sys.path.insert(0, os.getcwd())");

    FILE *fp = fopen(main_py, "r");
    if (!fp) {
        fprintf(stderr, "Pushdown: cannot open %s\n", main_py);
        return 1;
    }
    int rc = PyRun_SimpleFile(fp, main_py);
    fclose(fp);

    Py_Finalize();
    return rc;
}
CSRC

clang -O2 \
  -I "$PYFW/Headers" \
  "$PYFW/Python" \
  -Wl,-rpath,"@executable_path/../Frameworks/Python.framework/Versions/$PYVER" \
  -Wl,-rpath,"$PYFW" \
  -o "$DIST/Contents/MacOS/$APP_NAME" "$LAUNCHER_SRC"
rm -f "$LAUNCHER_SRC"

install_name_tool \
  -change "$PYFW/Python" "@rpath/Python" \
  "$DIST/Contents/MacOS/$APP_NAME"

# ── App icon ────────────────────────────────────────────────────────────────
if [ -f "$SCRIPT_DIR/assets/icons/mac/Pushdown.icns" ]; then
  cp "$SCRIPT_DIR/assets/icons/mac/Pushdown.icns" "$DIST/Contents/Resources/AppIcon.icns"
  # Liquid Glass icon (house icon scheme, icon-kitchen skill): macOS 26 reads Assets.car
  # via CFBundleIconName ahead of the .icns. Source: assets/icons/mac/Pushdown.icon.
  cp "$SCRIPT_DIR/assets/icons/mac/Assets.car" "$DIST/Contents/Resources/Assets.car"
  /usr/libexec/PlistBuddy -c "Delete :CFBundleIconName" "$DIST/Contents/Info.plist" 2>/dev/null || true
  /usr/libexec/PlistBuddy -c "Add :CFBundleIconName string Pushdown" "$DIST/Contents/Info.plist"
fi

# ── Source files ────────────────────────────────────────────────────────────
# Copy every top-level module. This was a hardcoded list, which silently
# dropped dropbox_accounts/dropbox_engine/frameio_engine when they were added
# and left the app crashing on launch with ModuleNotFoundError.
for f in "$SCRIPT_DIR"/*.py; do
  cp "$f" "$DIST/Contents/Resources/"
done

if [ -d "$SCRIPT_DIR/fonts" ]; then
  cp -r "$SCRIPT_DIR/fonts" "$DIST/Contents/Resources/fonts"
fi
if [ -d "$SCRIPT_DIR/design/new-icons" ]; then
  cp -r "$SCRIPT_DIR/design/new-icons" "$DIST/Contents/Resources/icons"
fi

# OAuth client credentials (not a user token). Tokens live in Keychain.
if [ -f "$SCRIPT_DIR/credentials.json" ]; then
  cp "$SCRIPT_DIR/credentials.json" "$DIST/Contents/Resources/credentials.json"
  chmod 600 "$DIST/Contents/Resources/credentials.json"
fi

# ── Import check ────────────────────────────────────────────────────────────
# Every module the bundled sources import must be findable: either bundled
# alongside them, in the stdlib, or installed in the build Python. Runs before
# the app is copied to /Applications, so a bad build can't replace a good one.
PYBIN="$PYFW/bin/python3"
[ -x "$PYBIN" ] || PYBIN="python3"
"$PYBIN" - "$DIST/Contents/Resources" << 'PYCHECK'
import ast, importlib.util, pathlib, sys

res = pathlib.Path(sys.argv[1])
bundled = {p.stem for p in res.glob("*.py")}
missing = {}

for path in sorted(res.glob("*.py")):
    for node in ast.walk(ast.parse(path.read_text(), path.name)):
        if isinstance(node, ast.Import):
            names = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module.split(".")[0]]
        else:
            continue
        for name in names:
            if name in bundled or name in sys.stdlib_module_names:
                continue
            try:
                found = importlib.util.find_spec(name) is not None
            except (ImportError, ValueError):
                found = False
            if not found:
                missing.setdefault(name, set()).add(path.name)

if missing:
    print("")
    print("BUILD FAILED — these modules are missing from the app bundle:")
    for name, files in sorted(missing.items()):
        print(f"  {name}  (imported by {', '.join(sorted(files))})")
    print("")
    print("A local module needs its .py file next to build.sh; anything else")
    print("needs installing with pip and adding to requirements.txt.")
    sys.exit(1)

print(f"  (import check passed — {len(bundled)} modules bundled)")
PYCHECK

codesign --deep --force -s - "$DIST" 2>/dev/null && echo "  (ad-hoc signed)" || echo "  (signing skipped)"

echo ""
echo "Done!  →  dist/$APP_NAME.app"
echo ""

rm -rf "/Applications/$APP_NAME.app"
cp -r "$DIST" "/Applications/$APP_NAME.app"
echo "Installed →  /Applications/$APP_NAME.app"

# ── Optional DMG with bundled Python ────────────────────────────────────────
if [ "$MAKE_DMG" = "1" ]; then
  echo ""
  echo "Bundling Python $PYVER…"

  DMG_STAGING="$SCRIPT_DIR/dist/.dmg_staging"
  DMG_OUT="$SCRIPT_DIR/dist/$APP_NAME.dmg"
  DMG_APP="$DMG_STAGING/$APP_NAME.app"
  FW_LIB="$PYFW/lib"

  rm -rf "$DMG_STAGING"
  mkdir -p "$DMG_STAGING"
  cp -r "$DIST" "$DMG_APP"

  BUNDLED_FW="$DMG_APP/Contents/Frameworks/Python.framework/Versions/$PYVER"
  mkdir -p "$BUNDLED_FW/lib"
  ln -sfh "$PYVER" "$DMG_APP/Contents/Frameworks/Python.framework/Versions/Current"
  ln -sfh "Versions/Current/Python" "$DMG_APP/Contents/Frameworks/Python.framework/Python"

  echo "  Python dylib…"
  cp "$PYFW/Python" "$BUNDLED_FW/Python"
  chmod +w "$BUNDLED_FW/Python"

  echo "  lib dylibs…"
  BUNDLE_DYLIBS="libssl.3.dylib libcrypto.3.dylib libzstd.1.dylib libncurses.6.dylib libpanel.6.dylib"
  for DYLIB in $BUNDLE_DYLIBS; do
    SRC="$FW_LIB/$DYLIB"
    SRC=$(python3 -c "import os; print(os.path.realpath('$SRC'))")
    cp "$SRC" "$BUNDLED_FW/lib/$DYLIB"
    chmod +w "$BUNDLED_FW/lib/$DYLIB"
  done
  for DYLIB in $BUNDLE_DYLIBS; do
    DEST="$BUNDLED_FW/lib/$DYLIB"
    install_name_tool -id "@loader_path/$DYLIB" "$DEST"
    for DEPLIB in $BUNDLE_DYLIBS; do
      install_name_tool -change "$FW_LIB/$DEPLIB" "@loader_path/$DEPLIB" "$DEST" 2>/dev/null || true
    done
  done

  echo "  stdlib…"
  rsync -a --exclude '__pycache__/' --exclude 'test/' --exclude 'tests/' \
    --exclude '*.pyc' --exclude 'config-*/' --exclude 'lib-dynload/' \
    "$PYFW/lib/python$PYVER/" "$BUNDLED_FW/lib/python$PYVER/"

  echo "  lib-dynload…"
  mkdir -p "$BUNDLED_FW/lib/python$PYVER/lib-dynload"
  rsync -a "$PYFW/lib/python$PYVER/lib-dynload/" \
    "$BUNDLED_FW/lib/python$PYVER/lib-dynload/"
  for SO in "$BUNDLED_FW/lib/python$PYVER/lib-dynload/"*.so; do
    chmod +w "$SO"
    for DEPLIB in $BUNDLE_DYLIBS; do
      install_name_tool -change "$FW_LIB/$DEPLIB" "@loader_path/../../$DEPLIB" "$SO" 2>/dev/null || true
    done
  done

  echo "  site-packages…"
  SP_SRC="$PYFW/lib/python$PYVER/site-packages"
  SP_DEST="$BUNDLED_FW/lib/python$PYVER/site-packages"
  mkdir -p "$SP_DEST"
  rsync -a --exclude 'pip/' --exclude 'pip-*/' --exclude 'pip*.dist-info/' \
    --exclude 'setuptools/' --exclude 'setuptools-*/' --exclude 'setuptools*.dist-info/' \
    --exclude 'wheel/' --exclude 'wheel-*/' --exclude 'wheel*.dist-info/' \
    --exclude 'PyObjCTest/' --exclude 'PIL/' --exclude 'Pillow*/' \
    --exclude 'PyInstaller/' --exclude '_pyinstaller_hooks_contrib*/' \
    --exclude 'py2app/' --exclude 'pytest/' --exclude '_pytest/' \
    --exclude '__pycache__/' --exclude '*.pyc' \
    "$SP_SRC/" "$SP_DEST/"

  rm -rf "$SP_DEST/googleapiclient/discovery_cache"

  while IFS= read -r -d '' SO; do
    chmod +w "$SO" 2>/dev/null || true
    HAS_REF=$(otool -L "$SO" 2>/dev/null | grep -c "$FW_LIB/" || true)
    [ "$HAS_REF" -eq 0 ] && continue
    SO_DIR=$(dirname "$SO")
    REL=$(python3 -c "import os; print(os.path.relpath('$BUNDLED_FW/lib', '$SO_DIR'))")
    for DEPLIB in $BUNDLE_DYLIBS; do
      install_name_tool -change "$FW_LIB/$DEPLIB" "@loader_path/$REL/$DEPLIB" "$SO" 2>/dev/null || true
    done
  done < <(find "$SP_DEST" -name "*.so" -print0 2>/dev/null)

  echo "  Signing…"
  # SIGNING_IDENTITY env var: Developer ID string for release builds, or "-" for ad-hoc.
  _SIGN="${SIGNING_IDENTITY:--}"
  _SIGN_FLAGS="--force"
  if [ "$_SIGN" != "-" ]; then
    _SIGN_FLAGS="--force --options runtime --timestamp"
  fi
  while IFS= read -r -d '' f; do
    # shellcheck disable=SC2086
    codesign $_SIGN_FLAGS -s "$_SIGN" "$f" 2>/dev/null || true
  done < <(find "$DMG_APP/Contents/Frameworks" -type f \( -name "*.so" -o -name "*.dylib" \) -print0)
  # shellcheck disable=SC2086
  codesign $_SIGN_FLAGS -s "$_SIGN" "$BUNDLED_FW/Python" 2>/dev/null || true
  # shellcheck disable=SC2086
  codesign $_SIGN_FLAGS -s "$_SIGN" "$DMG_APP/Contents/MacOS/$APP_NAME" 2>/dev/null || true
  # shellcheck disable=SC2086
  codesign $_SIGN_FLAGS --deep -s "$_SIGN" "$DMG_APP" 2>/dev/null || true

  echo "  Creating DMG…"
  ln -s /Applications "$DMG_STAGING/Applications"
  rm -f "$DMG_OUT"
  hdiutil create -volname "$APP_NAME" -srcfolder "$DMG_STAGING" \
    -ov -format UDZO -quiet "$DMG_OUT"
  rm -rf "$DMG_STAGING"

  DMG_SIZE=$(du -sh "$DMG_OUT" | cut -f1)
  echo "DMG ($DMG_SIZE)  →  dist/$APP_NAME.dmg"
fi
