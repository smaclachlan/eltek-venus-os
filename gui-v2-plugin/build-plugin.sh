#!/bin/sh
# Compile the gui-v2 plugin (QML -> EltekVenus.Flatpack2.json).
#
# The compiler needs Python 3 plus Qt's rcc, lupdate and lrelease on PATH, which
# a GX does not normally have. Build on a workstation, commit the JSON, and let
# install-gui.sh ship it. See docs/INSTALL.md ("Optional: GUI pages").
#
#   COMPILER  path to gui-v2-plugin-compiler.py
#             (default: <gui-v2 checkout>/tools/..., see GUIV2_DIR)
#   GUIV2_DIR a victronenergy/gui-v2 checkout (default ../../gui-v2)
#   OUT_DIR   where the JSON is written (default <this dir>/gui-v2)
#   GXA_BUILDER  gui-v2-gxa-builder.py (default: next to COMPILER)
#   GXA_OUT   the .gxa to write (default <this dir>/EltekVenus.gxa)
#   SKIP_GXA  set to 1 to build only the JSON
set -e

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
APPID=EltekVenus
PLUGIN=Flatpack2
# First gui-v2 release that has the Victron.GuiPlugins module with every type
# used here (v1.4.3 has only part of it). The compiler also writes
# requiredGuiPluginsVersion (1.0), which newer GUIs check precisely.
MIN_GUIV2=v1.4.4
# Product id of the driver (flatpack2/dbusservice.py PRODUCT_ID): Victron "generic alternator".
PRODUCT_ID=0xB091

GUIV2_DIR="${GUIV2_DIR:-$SCRIPT_DIR/../../gui-v2}"
COMPILER="${COMPILER:-$GUIV2_DIR/tools/gui-v2-plugin-compiler.py}"
OUT_DIR="${OUT_DIR:-$SCRIPT_DIR/gui-v2}"
GXA_BUILDER="${GXA_BUILDER:-$(dirname "$COMPILER")/gui-v2-gxa-builder.py}"
GXA_OUT="${GXA_OUT:-$SCRIPT_DIR/EltekVenus.gxa}"
APP_VERSION=0.4.0
LICENSE_FILE="$SCRIPT_DIR/../LICENSE"

if [ ! -f "$COMPILER" ]; then
    echo "Plugin compiler not found: $COMPILER" >&2
    echo "Set COMPILER=/path/to/gui-v2-plugin-compiler.py (from a gui-v2 checkout)." >&2
    exit 1
fi

# The compiler packs every .qml in its working directory and writes its output
# there, so work on a copy.
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
cp "$SCRIPT_DIR"/qml/*.qml "$WORK"/
cd "$WORK"

python3 "$COMPILER" \
    --appid "$APPID" \
    --pluginname "$PLUGIN" \
    --plugintitle "Eltek Flatpack2" \
    --min-required-version "$MIN_GUIV2" \
    --devicelist "$PRODUCT_ID" PageFlatpack2Overview.qml 'Flatpack2' \
    --devicelist "$PRODUCT_ID" PageFlatpack2Units.qml 'Flatpack2 units'

mkdir -p "$OUT_DIR"
cp "$APPID.$PLUGIN.json" "$OUT_DIR/"
echo "Wrote $OUT_DIR/$APPID.$PLUGIN.json"

# Pack the plugin as an app for venus-extension-manager (vam). Pure Python.
# --min-venus-os is left out: the real requirement is gui-v2 >= $MIN_GUIV2 (set
# in the plugin JSON), and no authoritative gui-v2 -> Venus OS mapping is
# available to us, so a number here would be a guess.
if [ -n "$SKIP_GXA" ]; then
    exit 0
fi
if [ ! -f "$GXA_BUILDER" ] || [ ! -f "$LICENSE_FILE" ]; then
    echo "Skipping .gxa: need $GXA_BUILDER and $LICENSE_FILE." >&2
    exit 0
fi
python3 "$GXA_BUILDER" \
    --appid "$APPID" \
    --appname "Eltek Flatpack2" \
    --version "$APP_VERSION" \
    --license "$LICENSE_FILE" \
    --ui-plugin "$OUT_DIR/$APPID.$PLUGIN.json" \
    --output "$GXA_OUT"
echo "Wrote $GXA_OUT"
