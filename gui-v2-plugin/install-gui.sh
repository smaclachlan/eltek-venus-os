#!/bin/sh
# Install the optional gui-v2 pages for dbus-eltek-flatpack2 (Venus OS >= 3.70).
# Idempotent. ROOT (default empty) is prefixed to absolute paths, for testing.
#
# The route follows the installed gui-v2 (`opkg list-installed gui-v2`; OPKG overrides the
# command). If the version cannot be read, `vam` on PATH selects the vam route, else an
# existing /data/apps/enabled the legacy one.
#
#   gui-v2 >= 1.4 (newer firmware): `vam` (venus-extension-manager) adds and enables the
#     prebuilt EltekVenus.gxa. Fails if vam is not installed.
#   gui-v2 1.3.x (Venus OS 3.8x), no vam: gui-v2 loads every *.json in
#     /data/apps/enabled/<app>/gui-v2/, so the 1.3 build (gui-v2-1.3/) goes there, alone:
#       /data/apps/available/dbus-eltek-flatpack2/gui-v2/EltekVenus.Flatpack2.json
#       /data/apps/available/dbus-eltek-flatpack2/gui-v2-source/*.qml
#       /data/apps/enabled/dbus-eltek-flatpack2 -> ../available/dbus-eltek-flatpack2
#
# --vam / --legacy-apps-dir force a route. If the prebuilt JSON is missing it is built here
# with the GX's compiler, which needs Qt's rcc/lupdate/lrelease.
set -e

ROOT="${ROOT:-}"
APP=dbus-eltek-flatpack2
JSON=EltekVenus.Flatpack2.json
AVAILABLE="$ROOT/data/apps/available/$APP"
LINK="$ROOT/data/apps/enabled/$APP"

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
GXA="$SCRIPT_DIR/EltekVenus.gxa"
APPID=EltekVenus

# Major.minor of the installed gui-v2, e.g. "gui-v2 - 1.3.29-r0" -> 1.3 (empty if unknown).
OPKG="${OPKG:-opkg}"
GUIV2=$($OPKG list-installed gui-v2 2>/dev/null | sed -n 's/^gui-v2 - \([0-9]*\.[0-9]*\).*/\1/p' | head -n 1)

case "${1:-}" in
    --vam) ROUTE=vam; WHY="forced by --vam" ;;
    --legacy-apps-dir) ROUTE=legacy; WHY="forced by --legacy-apps-dir" ;;
    "")
        case "$GUIV2" in
            "")
                if command -v vam >/dev/null 2>&1; then
                    ROUTE=vam; WHY="gui-v2 version unknown, vam found"
                elif [ -d "$ROOT/data/apps/enabled" ]; then
                    ROUTE=legacy; WHY="gui-v2 version unknown, no vam, /data/apps/enabled exists"
                else
                    echo "error: cannot read the gui-v2 version, and neither vam nor /data/apps/enabled exists." >&2
                    exit 1
                fi ;;
            0.*|1.[0-3]) ROUTE=legacy; WHY="gui-v2 $GUIV2 loads plugins from /data/apps" ;;
            *) ROUTE=vam; WHY="gui-v2 $GUIV2 loads plugins through vam" ;;
        esac ;;
    *) echo "usage: install-gui.sh [--vam | --legacy-apps-dir]" >&2; exit 2 ;;
esac
echo "Route: $ROUTE ($WHY)."

if [ "$ROUTE" = vam ]; then
    if ! command -v vam >/dev/null 2>&1; then
        echo "error: 'vam' (venus-extension-manager) was not found on PATH." >&2
        echo "The GUI pages are installed as an app with vam; install it first, then re-run." >&2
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

if ! ls "$SCRIPT_DIR"/qml-1.3/*.qml >/dev/null 2>&1; then
    echo "No QML sources in $SCRIPT_DIR/qml-1.3; is this a complete copy of gui-v2-plugin?" >&2
    exit 1
fi
if [ -e "$LINK" ] && [ ! -L "$LINK" ]; then
    echo "$LINK exists and is not a symlink; refusing to touch it." >&2
    exit 1
fi

mkdir -p "$AVAILABLE/gui-v2" "$AVAILABLE/gui-v2-source"

# gui-v2 1.3 loads every *.json here, so this must be the only one.
rm -f "$AVAILABLE"/gui-v2/*.json
# QML sources: replace, so removed pages do not linger.
rm -f "$AVAILABLE"/gui-v2-source/*.qml
cp "$SCRIPT_DIR"/qml-1.3/*.qml "$AVAILABLE/gui-v2-source/"

if [ -f "$SCRIPT_DIR/gui-v2-1.3/$JSON" ] && [ -z "$FORCE_BUILD" ]; then
    cp "$SCRIPT_DIR/gui-v2-1.3/$JSON" "$AVAILABLE/gui-v2/$JSON"
    echo "Installed prebuilt $JSON."
else
    COMPILER="${COMPILER:-$ROOT/opt/victronenergy/gui-v2/gui-v2-plugin-compiler.py}"
    if [ ! -f "$COMPILER" ]; then
        echo "No prebuilt $JSON and no plugin compiler at $COMPILER." >&2
        echo "Build it on a workstation with build-plugin.sh and copy gui-v2-1.3/ here." >&2
        exit 1
    fi
    echo "Building $JSON with $COMPILER ..."
    SKIP_GXA=1 COMPILER="$COMPILER" OUT_DIR="$AVAILABLE/gui-v2" sh "$SCRIPT_DIR/build-plugin.sh" 1.3
fi

mkdir -p "$ROOT/data/apps/enabled"
ln -sfn "$AVAILABLE" "$LINK"
echo "Linked $LINK -> $AVAILABLE"

cat <<MSG

Installed. Restart the GUI (or reboot the GX) so it loads the plugin, then open
Settings -> Devices -> (Flatpack2 shelf). Needs Venus OS >= 3.70; the plugin API
is unofficial and may change, and it shows on the local display only.
MSG
