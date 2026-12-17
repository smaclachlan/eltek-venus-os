#!/bin/sh
# Install dbus-eltek-flatpack2 as a daemontools service on Venus OS.
# Idempotent: safe to run again (e.g. after a firmware update).
# ROOT (default empty) is prefixed to absolute paths, for testing.
set -e

ROOT="${ROOT:-}"
NAME=dbus-eltek-flatpack2
REAL_DIR=/data/etc/$NAME
INSTALL_DIR="$ROOT$REAL_DIR"
SERVICE_LINK="$ROOT/service/$NAME"
RCLOCAL="$ROOT/data/rc.local"
BEGIN="# >>> $NAME (managed by install.sh) >>>"
END="# <<< $NAME <<<"

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
WANT_DIR=$(cd "$INSTALL_DIR" 2>/dev/null && pwd -P) || WANT_DIR=

if [ "$SCRIPT_DIR" != "$WANT_DIR" ]; then
    echo "install.sh must run from $REAL_DIR (found it in $SCRIPT_DIR)." >&2
    echo "Copy the directory there first, for example:" >&2
    echo "  scp -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/" >&2
    echo "  ssh root@<gx-ip> $REAL_DIR/install.sh" >&2
    exit 1
fi

cd "$INSTALL_DIR"

# Executable bits (scp/zip often lose them).
for f in install.sh uninstall.sh restart.sh service/run service/log/run \
         dbus-eltek-flatpack2.py tools/flatpack2-cli.py; do
    [ -f "$f" ] && chmod +x "$f"
done

# Config: config.ini is an overlay on config.default.ini (only the keys you
# set override the defaults), so create a commented stub, never overwrite.
if [ ! -f config.default.ini ]; then
    echo "config.default.ini is missing; is this a complete copy of the driver?" >&2
    exit 1
fi
if [ -f config.ini ]; then
    echo "config.ini exists, leaving it untouched."
else
    cat > config.ini <<'STUB'
# Local overrides for dbus-eltek-flatpack2.
# Only keys set here override config.default.ini (which updates replace).
# Copy the sections/keys you need from config.default.ini, for example:
#
# [can]
# interface = can1
#
# [limits]
# max_voltage_v = 53.5
STUB
    echo "Created config.ini (override stub); see config.default.ini for all keys."
fi

# Service symlink.
mkdir -p "$ROOT/service"
if [ -e "$SERVICE_LINK" ] && [ ! -L "$SERVICE_LINK" ]; then
    echo "$SERVICE_LINK exists and is not a symlink; refusing to touch it." >&2
    exit 1
fi
ln -sfn "$INSTALL_DIR/service" "$SERVICE_LINK"
echo "Linked $SERVICE_LINK -> $INSTALL_DIR/service"

# rc.local block: re-create the symlink after a firmware update.
mkdir -p "$ROOT/data"
if [ ! -f "$RCLOCAL" ]; then
    printf '#!/bin/sh\n' > "$RCLOCAL"
fi
chmod +x "$RCLOCAL"
if grep -qF "$BEGIN" "$RCLOCAL"; then
    echo "rc.local block already present."
else
    # Make sure the file ends in a newline before appending.
    if [ -s "$RCLOCAL" ] && [ -n "$(tail -c 1 "$RCLOCAL")" ]; then
        printf '\n' >> "$RCLOCAL"
    fi
    {
        echo "$BEGIN"
        echo "[ -d $REAL_DIR/service ] && ln -sfn $REAL_DIR/service /service/$NAME"
        echo "$END"
    } >> "$RCLOCAL"
    echo "Added rc.local block."
fi

cat <<MSG

Installed. daemontools starts the service within a few seconds.

Before you power the rectifiers from a battery bank:
  * If you use the onboard VE.Can port, set its profile to "Disabled" in
    Settings -> Services -> VE.Can port (the driver sets 125 kbit/s itself).
  * Follow docs/COMMISSIONING.md. Nothing here has been hardware-verified.

Logs: tail -F /var/log/$NAME/current | tai64nlocal
MSG
