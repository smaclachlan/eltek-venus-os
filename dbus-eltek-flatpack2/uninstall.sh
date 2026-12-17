#!/bin/sh
# Remove the dbus-eltek-flatpack2 service. Keeps config.ini and the unit store
# unless --purge is given. ROOT (default empty) is prefixed to absolute paths.
set -e

ROOT="${ROOT:-}"
NAME=dbus-eltek-flatpack2
INSTALL_DIR="$ROOT/data/etc/$NAME"
SERVICE_LINK="$ROOT/service/$NAME"
RCLOCAL="$ROOT/data/rc.local"
BEGIN="# >>> $NAME (managed by install.sh) >>>"
END="# <<< $NAME <<<"

PURGE=0
case "${1:-}" in
    "") ;;
    --purge) PURGE=1 ;;
    *) echo "usage: uninstall.sh [--purge]" >&2; exit 2 ;;
esac

if [ -L "$SERVICE_LINK" ]; then
    if command -v svc >/dev/null 2>&1; then
        # -d down, -x let supervise exit once the service is down.
        svc -dx "$SERVICE_LINK" "$SERVICE_LINK/log" || true
    fi
    rm -f "$SERVICE_LINK"
    echo "Removed $SERVICE_LINK"
else
    echo "No service symlink at $SERVICE_LINK."
fi

if [ -f "$RCLOCAL" ] && grep -qF "$BEGIN" "$RCLOCAL"; then
    TMP="$RCLOCAL.tmp.$$"
    awk -v b="$BEGIN" -v e="$END" \
        '$0 == b { skip = 1; next } skip && $0 == e { skip = 0; next } !skip' \
        "$RCLOCAL" > "$TMP"
    cat "$TMP" > "$RCLOCAL"   # keep the original inode and permissions
    rm -f "$TMP"
    echo "Removed rc.local block."
fi

if [ "$PURGE" = 1 ]; then
    rm -f "$INSTALL_DIR/config.ini" "$INSTALL_DIR/units.json"
    # Unit store (outside the program directory) and its backup.
    rm -f "$ROOT/data/conf/$NAME/units.json" "$ROOT/data/conf/$NAME/units.json.bak"
    rmdir "$ROOT/data/conf/$NAME" 2>/dev/null || true
    rm -rf "$ROOT/var/log/$NAME"
    echo "Purged config.ini, the unit store (units.json, units.json.bak) and logs."
else
    echo "Kept config.ini and the unit store in /data/conf/$NAME (use --purge to delete them)."
fi
echo "Program files remain in /data/etc/$NAME; delete that directory to finish."
echo "The rectifiers fall back to their EEPROM default voltage once the service stops."
