#!/bin/sh
# Compile the gui-v2 plugin (QML -> EltekVenus.Flatpack2.json).
#
#   build-plugin.sh [1.4|1.3]   (default 1.4)
#
# 1.4: qml/ for gui-v2 >= 1.4.4 (Victron.GuiPlugins), loaded through vam. Also packs the .gxa.
# 1.3: qml-1.3/ for gui-v2 1.3.x (Victron.VenusOS), loaded from /data/apps. Build it with the
#      COMPILER of a gui-v2 v1.3.x checkout; the JSON is written to gui-v2-1.3/.
#
# The compiler needs Python 3 plus Qt's rcc, lupdate and lrelease on PATH, which
# a GX does not normally have. Build on a workstation, commit the JSON, and let
# install-gui.sh ship it. See docs/INSTALL.md ("Optional: GUI pages").
#
# With PySide6, use its real rcc (PySide6/Qt/libexec/rcc). The pyside6-rcc wrapper
# writes Python source instead of a Qt resource, and the GUI cannot load that.
# gui-v2-gxa-builder.py is not in every gui-v2 release (v1.4.8 has it).
#
#   COMPILER  path to gui-v2-plugin-compiler.py
#             (default: <gui-v2 checkout>/tools/..., see GUIV2_DIR)
#   GUIV2_DIR a victronenergy/gui-v2 checkout (default ../../gui-v2)
#   OUT_DIR   where the JSON is written (default <this dir>/gui-v2, or gui-v2-1.3 for 1.3)
#   GXA_BUILDER  gui-v2-gxa-builder.py (default: next to COMPILER)
#   GXA_OUT   the .gxa to write (default <this dir>/EltekVenus.gxa)
#   SKIP_GXA  set to 1 to build only the JSON
set -e

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
APPID=EltekVenus
PLUGIN=Flatpack2
VARIANT="${1:-1.4}"
# Product id of the driver (flatpack2/dbusservice.py PRODUCT_ID): Victron "generic alternator".
PRODUCT_ID=0xB091

case "$VARIANT" in
    1.4)
        # First gui-v2 release that has the Victron.GuiPlugins module with every type
        # used here (v1.4.3 has only part of it). The compiler also writes
        # requiredGuiPluginsVersion (1.0), which newer GUIs check precisely.
        QML_DIR=qml
        JSON_DIR=gui-v2
        ;;
    1.3)
        # 1.3 plugins use the GUI's own components. maxRequiredVersion keeps a 1.4 GUI
        # (which loads plugins via vam and has no VenusOS-only plugin pages) from loading it.
        QML_DIR=qml-1.3
        JSON_DIR=gui-v2-1.3
        ;;
    *) echo "usage: build-plugin.sh [1.4|1.3]" >&2; exit 2 ;;
esac

GUIV2_DIR="${GUIV2_DIR:-$SCRIPT_DIR/../../gui-v2}"
COMPILER="${COMPILER:-$GUIV2_DIR/tools/gui-v2-plugin-compiler.py}"
OUT_DIR="${OUT_DIR:-$SCRIPT_DIR/$JSON_DIR}"
GXA_BUILDER="${GXA_BUILDER:-$(dirname "$COMPILER")/gui-v2-gxa-builder.py}"
GXA_OUT="${GXA_OUT:-$SCRIPT_DIR/EltekVenus.gxa}"
APP_VERSION=0.6.0
LICENSE_FILE="$SCRIPT_DIR/../LICENSE"

if [ ! -f "$COMPILER" ]; then
    echo "Plugin compiler not found: $COMPILER" >&2
    echo "Set COMPILER=/path/to/gui-v2-plugin-compiler.py (from a gui-v2 checkout)." >&2
    exit 1
fi

# The compiler packs every .qml in its working directory and writes its output
# there, so work on a copy. The 1.3 compiler requires the directory to be named
# after the plugin.
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
mkdir "$WORK/$APPID.$PLUGIN"
cd "$WORK/$APPID.$PLUGIN"
cp "$SCRIPT_DIR/$QML_DIR"/*.qml .

if [ "$VARIANT" = 1.4 ]; then
    python3 "$COMPILER" \
        --appid "$APPID" \
        --pluginname "$PLUGIN" \
        --plugintitle "Eltek Flatpack2" \
        --min-required-version v1.4.4 \
        --devicelist "$PRODUCT_ID" PageFlatpack2Overview.qml 'Flatpack2' \
        --devicelist "$PRODUCT_ID" PageFlatpack2Units.qml 'Flatpack2 units'
else
    python3 "$COMPILER" \
        --name "$APPID.$PLUGIN" \
        --min-required-version v1.3.0 \
        --max-required-version v1.3.999 \
        --devicelist "$PRODUCT_ID" PageFlatpack2Overview.qml 'Flatpack2' \
        --devicelist "$PRODUCT_ID" PageFlatpack2Units.qml 'Flatpack2 units'
fi

mkdir -p "$OUT_DIR"
cp "$APPID.$PLUGIN.json" "$OUT_DIR/"
echo "Wrote $OUT_DIR/$APPID.$PLUGIN.json"

# Pack the plugin as an app for venus-extension-manager (vam). Pure Python.
# --min-venus-os is left out: the real requirement is gui-v2 >= 1.4.4 (set
# in the plugin JSON), and no authoritative gui-v2 -> Venus OS mapping is
# available to us, so a number here would be a guess.
if [ -n "$SKIP_GXA" ] || [ "$VARIANT" = 1.3 ]; then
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
