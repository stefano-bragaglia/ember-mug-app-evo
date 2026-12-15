#!/bin/bash

# Raycast Script Command: show the mug's status (and optionally set a temperature).
# Add this folder as a Script Directory in Raycast → Extensions → Script Commands.

# @raycast.schemaVersion 1
# @raycast.title Ember Mug
# @raycast.mode inline
# @raycast.refreshTime 30s
# @raycast.packageName Ember
# @raycast.icon ☕
# @raycast.argument1 { "type": "text", "placeholder": "temp (optional)", "optional": true }

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="${EMBER_MUG_PYTHON:-$APP_DIR/.venv/bin/python}"
if [ ! -x "$PYTHON" ]; then
    echo "Run 'uv sync' in $APP_DIR first"
    exit 1
fi

if [ -n "$1" ]; then
    "$PYTHON" -m ember_mug_app --set-temp "$1" >/dev/null && sleep 1
fi
"$PYTHON" -m ember_mug_app --status --brief 2>&1
