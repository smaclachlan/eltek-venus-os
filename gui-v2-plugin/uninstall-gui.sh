#!/bin/sh
# Remove the optional gui-v2 pages installed by install-gui.sh. Idempotent.
# ROOT (default empty) is prefixed to absolute paths, for testing.
set -e

ROOT="${ROOT:-}"
APP=dbus-eltek-flatpack2
AVAILABLE="$ROOT/data/apps/available/$APP"
LINK="$ROOT/data/apps/enabled/$APP"

if command -v vam >/dev/null 2>&1; then
    if vam remove EltekVenus >/dev/null 2>&1; then
        echo "Removed EltekVenus with vam."
    fi
fi

if [ -L "$LINK" ]; then
    rm -f "$LINK"
    echo "Removed $LINK"
elif [ -e "$LINK" ]; then
    echo "$LINK is not a symlink; leaving it alone." >&2
fi

if [ -d "$AVAILABLE" ]; then
    rm -rf "$AVAILABLE"
    echo "Removed $AVAILABLE"
fi

echo "Done. Restart the GUI (or reboot the GX) to drop the pages."
