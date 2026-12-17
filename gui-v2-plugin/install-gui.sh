#!/bin/sh
# Install the optional gui-v2 pages for dbus-eltek-flatpack2 (Venus OS >= 3.70).
# Idempotent. ROOT (default empty) is prefixed to absolute paths, for testing.
#
# Default route: `vam` (venus-extension-manager) adds and enables the prebuilt
# EltekVenus.gxa. If vam is not installed the script fails (non-zero) instead of
# silently using another layout.
#
# --legacy-apps-dir (explicit opt-in, for GX images that load plugins from
# /data/apps instead of vam) uses the older layout, as in the gui-v2 plugin wiki:
#   /data/apps/available/dbus-eltek-flatpack2/gui-v2/EltekVenus.Flatpack2.json
#   /data/apps/available/dbus-eltek-flatpack2/gui-v2-source/*.qml
#   /data/apps/enabled/dbus-eltek-flatpack2 -> ../available/dbus-eltek-flatpack2
#
# The JSON is shipped prebuilt (gui-v2/ next to this script). If it is missing it
# is built here with the GX's compiler, which needs Qt's rcc/lupdate/lrelease.
set -e

ROOT="${ROOT:-}"
APP=dbus-eltek-flatpack2
JSON=EltekVenus.Flatpack2.json
AVAILABLE="$ROOT/data/apps/available/$APP"
LINK="$ROOT/data/apps/enabled/$APP"

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
GXA="$SCRIPT_DIR/EltekVenus.gxa"
APPID=EltekVenus

LEGACY=0
case "${1:-}" in
    "") ;;
    --legacy-apps-dir) LEGACY=1 ;;
    *) echo "usage: install-gui.sh [--legacy-apps-dir]" >&2; exit 2 ;;
esac

if [ "$LEGACY" = 0 ]; then
    if ! command -v vam >/dev/null 2>&1; then
        echo "error: 'vam' (venus-extension-manager) was not found on PATH." >&2
        echo "The GUI pages are installed as an app with vam; install it first, then re-run." >&2
        echo "Only if your GX loads plugins from /data/apps, re-run with --legacy-apps-dir." >&2
        exit 1
    fi
    if [ ! -f "$GXA" ]; then
        echo "error: $GXA is missing; is this a complete copy of gui-v2-plugin?" >&2
        echo "Build it with build-plugin.sh on a workstation and copy it here." >&2
        exit 1
    fi
    # Re-adding an installed app may be refused, so remove first (ignore
    # "not installed"), then add and enable.
    vam remove "$APPID" >/dev/null 2>&1 || true
    vam add "$GXA"
    vam enable "$APPID"
    # Drop any legacy layout so the plugin is not offered twice.
    [ -L "$LINK" ] && rm -f "$LINK"
    rm -rf "$AVAILABLE"
    echo "Added and enabled $APPID with vam."
    echo "Restart the GUI (or reboot the GX), then open Settings -> Devices -> Flatpack2 shelf."
    exit 0
fi

if ! ls "$SCRIPT_DIR"/qml/*.qml >/dev/null 2>&1; then
    echo "No QML sources in $SCRIPT_DIR/qml; is this a complete copy of gui-v2-plugin?" >&2
    exit 1
fi
if [ -e "$LINK" ] && [ ! -L "$LINK" ]; then
    echo "$LINK exists and is not a symlink; refusing to touch it." >&2
    exit 1
fi

mkdir -p "$AVAILABLE/gui-v2" "$AVAILABLE/gui-v2-source"

# QML sources: replace, so removed pages do not linger.
rm -f "$AVAILABLE"/gui-v2-source/*.qml
cp "$SCRIPT_DIR"/qml/*.qml "$AVAILABLE/gui-v2-source/"

if [ -f "$SCRIPT_DIR/gui-v2/$JSON" ] && [ -z "$FORCE_BUILD" ]; then
    cp "$SCRIPT_DIR/gui-v2/$JSON" "$AVAILABLE/gui-v2/$JSON"
    echo "Installed prebuilt $JSON."
else
    COMPILER="${COMPILER:-$ROOT/opt/victronenergy/gui-v2/gui-v2-plugin-compiler.py}"
    if [ ! -f "$COMPILER" ]; then
        echo "No prebuilt $JSON and no plugin compiler at $COMPILER." >&2
        echo "Build it on a workstation with build-plugin.sh and copy gui-v2/ here." >&2
        exit 1
    fi
    echo "Building $JSON with $COMPILER ..."
    SKIP_GXA=1 COMPILER="$COMPILER" OUT_DIR="$AVAILABLE/gui-v2" sh "$SCRIPT_DIR/build-plugin.sh"
fi

mkdir -p "$ROOT/data/apps/enabled"
ln -sfn "$AVAILABLE" "$LINK"
echo "Linked $LINK -> $AVAILABLE"

cat <<MSG

Installed. Restart the GUI (or reboot the GX) so it loads the plugin, then open
Settings -> Devices -> (Flatpack2 shelf). Needs Venus OS >= 3.70; the plugin API
is unofficial and may change, and it shows on the local display only.
MSG
