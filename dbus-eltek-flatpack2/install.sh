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
# Uncomment a key to set it; keep it under its [section] header.
# See config.default.ini for what each key does.

[can]
# interface = vecan0

[limits]
# max_current_a =
# max_voltage_v = 53.5
# output_offset_v = 0

[failsafe]
# voltage = off
# readback = true
STUB
    echo "Created config.ini (override stub); see config.default.ini for all keys."
fi

# Effective [can] interface: the last 'interface =' line of config.default.ini
# then config.ini ([can] is the only section with that key). Empty if unset.
IFACE=$(cat config.default.ini config.ini |
    sed -n 's/^[[:space:]]*interface[[:space:]]*=[[:space:]]*\([^[:space:]#;]*\).*/\1/p' |
    tail -n 1)

# Effective [limits] max_current_a, found the same way (the key is unique).
MAXI=$(cat config.default.ini config.ini |
    sed -n 's/^[[:space:]]*max_current_a[[:space:]]*=[[:space:]]*\([^[:space:]#;]*\).*/\1/p' |
    tail -n 1)

# Safe by default: until the owner has chosen the CAN interface and the
# current limit, keep the service down so it never starts (and never touches
# a CAN port).
# daemontools starts a service on its own unless service/down exists, so this
# comes before the symlink that makes the service visible.
if [ -z "$IFACE" ] || [ -z "$MAXI" ]; then
    : > "$INSTALL_DIR/service/down"
    HOLD=1
else
    rm -f "$INSTALL_DIR/service/down"
    HOLD=0
fi

# Service symlink.
mkdir -p "$ROOT/service"
if [ -e "$SERVICE_LINK" ] && [ ! -L "$SERVICE_LINK" ]; then
    echo "$SERVICE_LINK exists and is not a symlink; refusing to touch it." >&2
    exit 1
fi
ln -sfn "$INSTALL_DIR/service" "$SERVICE_LINK"
echo "Linked $SERVICE_LINK -> $INSTALL_DIR/service"

# A down file only matters when svscan first sees the service, so removing it
# later does not start a service that was held. Tell daemontools explicitly.
# svscan may need a few seconds to pick up a new link, so retry briefly.
STARTED=0
if [ "$HOLD" = 0 ]; then
    i=0
    while [ $i -lt 10 ]; do
        if svc -u "$SERVICE_LINK" 2>/dev/null; then STARTED=1; break; fi
        i=$((i + 1)); sleep 1
    done
else
    svc -d "$SERVICE_LINK" 2>/dev/null || true
fi

# rc.local block: re-create the symlink after a firmware update.
mkdir -p "$ROOT/data"
if [ ! -f "$RCLOCAL" ]; then
    printf '#!/bin/sh\n' > "$RCLOCAL"
fi
chmod +x "$RCLOCAL"
if grep -qF "$BEGIN" "$RCLOCAL"; then
    echo "rc.local block already present."
else
    # Make sure the file ends in a newline first.
    if [ -s "$RCLOCAL" ] && [ -n "$(tail -c 1 "$RCLOCAL")" ]; then
        printf '\n' >> "$RCLOCAL"
    fi
    # Anything after a trailing "exit" never runs, so insert the block before
    # it; with no trailing exit, append.
    BLOCK="$RCLOCAL.block.$$"
    TMP="$RCLOCAL.tmp.$$"
    {
        echo "$BEGIN"
        echo "[ -d $REAL_DIR/service ] && ln -sfn $REAL_DIR/service /service/$NAME"
        echo "$END"
    } > "$BLOCK"
    awk -v blockfile="$BLOCK" '
        { line[NR] = $0 }
        END {
            last = 0
            for (i = NR; i >= 1; i--) if (line[i] !~ /^[ \t\r]*$/) { last = i; break }
            at = NR + 1
            if (last && line[last] ~ /^[ \t]*exit([ \t]+[0-9]+)?[ \t\r]*$/) at = last
            for (i = 1; i <= NR + 1; i++) {
                if (i == at) while ((getline b < blockfile) > 0) print b
                if (i <= NR) print line[i]
            }
        }' "$RCLOCAL" > "$TMP"
    cat "$TMP" > "$RCLOCAL"   # keep the original inode and permissions
    rm -f "$BLOCK" "$TMP"
    echo "Added rc.local block."
fi

if [ "$HOLD" = 1 ]; then
    cat <<MSG

Installed, but the service is NOT started: [can] interface and/or
[limits] max_current_a are not set.
(daemontools: $REAL_DIR/service/down exists.)

Next steps:
  1. Find the right CAN port. NEVER use the BMS-Can port (your battery BMS):
       ls /sys/class/net                 Venus 3.x: vecan0 = VE.Can, vecan1 = BMS-Can
       ip -details -statistics link show <name>
     The BMS port runs at 500000 with RX traffic climbing; don't use it.
  2. Set it in $REAL_DIR/config.ini:
       [can]
       interface = vecan0
     If you use the onboard VE.Can port, set its profile to "Disabled" in
     Settings -> Services -> VE.Can port (the driver sets 125 kbit/s itself).
  3. Set [limits] max_current_a to your DC cabling/fuse rating (A), check
     max_voltage_v and [failsafe], then do a dry run (docs/COMMISSIONING.md).
  4. Re-run $REAL_DIR/install.sh: it removes the down file and starts the service.
Only partly hardware-verified so far (see the table in COMMISSIONING.md).

Logs: tail -F /var/log/$NAME/current | tai64nlocal
MSG
else
    if [ "$STARTED" = 1 ]; then
        START_MSG="was started (check: svstat /service/$NAME)."
    else
        START_MSG="could not be started yet; run: svc -u /service/$NAME"
    fi
    cat <<MSG

Installed. The service is enabled (interface: $IFACE) and $START_MSG

Before you power the rectifiers from a battery bank:
  * Make sure $IFACE is NOT the BMS-Can port (your battery BMS).
  * If you use the onboard VE.Can port, set its profile to "Disabled" in
    Settings -> Services -> VE.Can port (the driver sets 125 kbit/s itself).
  * Follow docs/COMMISSIONING.md. Only partly hardware-verified so far (see the table in COMMISSIONING.md).

Logs: tail -F /var/log/$NAME/current | tai64nlocal
MSG
fi
