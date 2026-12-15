#!/bin/bash
# Build "Ember Mug.app" — a menu-bar-only bundle that launches the ember_mug_app package.
# The app runs from its own copy of Python + the package in ~/Library/Application Support/EmberMug/runtime,
# so it never reads this checkout (which may live in a protected folder such as ~/Documents: macOS would
# ask for Documents access).
#
#   ./build_app.sh                # uv sync, then build the bundle
#   ./build_app.sh --launch       # build, then open the app
#   EMBER_MUG_PYTHON=/path/to/python ./build_app.sh   # use another Python that has the package installed

set -euo pipefail

APP_NAME="Ember Mug"
BUNDLE_ID="com.gwhillhouse.ember-mug"
APP_DIR="$HOME/Applications/$APP_NAME.app"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG_DIR="$HOME/Library/Logs/EmberMug"
RUNTIME_DIR="$HOME/Library/Application Support/EmberMug/runtime"
PYTHON_BIN="${EMBER_MUG_PYTHON:-}"

echo "🫖 Building $APP_NAME.app"

# --- Python environment ------------------------------------------------------
if [ -z "$PYTHON_BIN" ]; then
    command -v uv >/dev/null 2>&1 || { echo "❌ uv is not installed: https://docs.astral.sh/uv/"; exit 1; }
    uv sync --project "$SCRIPT_DIR" --locked --no-dev
    PY_VERSION="$("$SCRIPT_DIR/.venv/bin/python" -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])')"
    # A private environment for the installed app: locked dependencies + a regular (non-editable) copy of the package.
    rm -rf "$RUNTIME_DIR"
    mkdir -p "$RUNTIME_DIR"
    uv venv --quiet --python "$PY_VERSION" "$RUNTIME_DIR"
    uv export --project "$SCRIPT_DIR" --locked --no-dev --no-emit-project --no-hashes --quiet -o "$RUNTIME_DIR/requirements.txt"
    uv pip install --quiet --python "$RUNTIME_DIR/bin/python" -r "$RUNTIME_DIR/requirements.txt"
    uv pip install --quiet --python "$RUNTIME_DIR/bin/python" --no-deps "$SCRIPT_DIR"
    PYTHON_BIN="$RUNTIME_DIR/bin/python"
fi
if ! "$PYTHON_BIN" -c 'import ember_mug_app.app' >/dev/null 2>&1; then
    echo "❌ $PYTHON_BIN cannot import ember_mug_app and its dependencies."
    exit 1
fi
VERSION="$("$PYTHON_BIN" -c 'import ember_mug_app; print(ember_mug_app.__version__)')"
echo "   Python: $PYTHON_BIN ($("$PYTHON_BIN" --version 2>&1))"

# --- bundle ------------------------------------------------------------------
pkill -f '(-m ember_mug_app|ember_mug_app\.py)$' 2>/dev/null || true
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources" "$LOG_DIR"

cat > "$APP_DIR/Contents/Info.plist" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleExecutable</key>          <string>ember-launcher</string>
    <key>CFBundleIdentifier</key>          <string>$BUNDLE_ID</string>
    <key>CFBundleIconFile</key>            <string>AppIcon</string>
    <key>CFBundleName</key>                <string>$APP_NAME</string>
    <key>CFBundleDisplayName</key>         <string>$APP_NAME</string>
    <key>CFBundlePackageType</key>         <string>APPL</string>
    <key>CFBundleShortVersionString</key>  <string>$VERSION</string>
    <key>CFBundleVersion</key>             <string>$VERSION</string>
    <key>LSMinimumSystemVersion</key>      <string>12.0</string>
    <key>LSUIElement</key>                 <false/>
    <key>NSHighResolutionCapable</key>     <true/>
    <key>NSBluetoothAlwaysUsageDescription</key>
    <string>Ember Mug connects to your mug over Bluetooth to show its temperature and battery.</string>
</dict>
</plist>
PLISTEOF

# The icon is not part of the repository: drop your own AppIcon.icns into launcher/ to get one.
if [ -f "$SCRIPT_DIR/launcher/AppIcon.icns" ]; then
    cp "$SCRIPT_DIR/launcher/AppIcon.icns" "$APP_DIR/Contents/Resources/AppIcon.icns"
fi

# Native launcher: embeds the venv's Python in this process so the signed bundle is the process that
# uses Bluetooth (see launcher/ember_launcher.c). Needs the Xcode command line tools (clang).
command -v clang >/dev/null 2>&1 || { echo "❌ clang not found: run xcode-select --install"; exit 1; }
PYTHON_LIB="$("$PYTHON_BIN" -c 'import sysconfig,os; print(os.path.join(sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("LDLIBRARY")))')"
[ -f "$PYTHON_LIB" ] || { echo "❌ libpython not found at $PYTHON_LIB"; exit 1; }
clang -O2 -o "$APP_DIR/Contents/MacOS/ember-launcher" "$SCRIPT_DIR/launcher/ember_launcher.c" \
    -DPYTHON_BIN="\"$PYTHON_BIN\"" -DPYTHON_LIB="\"$PYTHON_LIB\"" \
    -DPROJECT_DIR="\"$(dirname "$RUNTIME_DIR")\"" -DLOG_FILE="\"$LOG_DIR/launcher.log\""
codesign --force --sign - --identifier "$BUNDLE_ID" "$APP_DIR"

echo "✅ Built: $APP_DIR"
echo "   Log:   $LOG_DIR/ember-mug.log"
echo
echo "Launch:  open \"$APP_DIR\""
echo "Login:   use 'Start at Login' in the app's menu"

if [ "${1:-}" = "--launch" ]; then
    open "$APP_DIR"
    echo "🚀 Launched"
fi
