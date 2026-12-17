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
# interface = <canX: NOT the BMS-Can port; see config.default.ini>
#
# [limits]
# max_voltage_v = 53.5
STUB
    echo "Created config.ini (override stub); see config.default.ini for all keys."
fi

# Effective [can] interface: the last 'interface =' in [can] of config.ini if it
# has one, else config.default.ini's. Prints nothing if empty or unset.
can_interface() {
    for f in config.ini config.default.ini; do
        [ -f "$f" ] || continue
        v=$(awk '
            /^[ \t]*\[/ { s = $0; gsub(/[ \t]/, "", s); insec = (s ~ /^\[can\]/); next }
            insec && /^[ \t]*interface[ \t]*=/ {
                v = $0; sub(/^[^=]*=/, "", v); sub(/[ \t]*#.*$/, "", v)
                gsub(/^[ \t]+|[ \t\r]+$/, "", v); val = v; found = 1
            }
            END { if (found) print "found:" val }' "$f")
        case "$v" in
            found:*) echo "${v#found:}"; return 0 ;;
        esac
    done
}

# Service symlink.
mkdir -p "$ROOT/service"
if [ -e "$SERVICE_LINK" ] && [ ! -L "$SERVICE_LINK" ]; then
    echo "$SERVICE_LINK exists and is not a symlink; refusing to touch it." >&2
    exit 1
fi
ln -sfn "$INSTALL_DIR/service" "$SERVICE_LINK"
echo "Linked $SERVICE_LINK -> $INSTALL_DIR/service"

# Safe by default: with no CAN interface chosen, keep the service down so it
# never starts (and never touches a CAN port) until the owner sets one.
# daemontools starts a service on its own unless service/down exists.
IFACE=$(can_interface)
if [ -z "$IFACE" ]; then
    : > "$INSTALL_DIR/service/down"
    HOLD=1
else
    rm -f "$INSTALL_DIR/service/down"
    HOLD=0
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

Installed, but the service is NOT started: no [can] interface is set.
(daemontools: $REAL_DIR/service/down exists.)

Next steps:
  1. Find the right CAN port. NEVER use the BMS-Can (Pylontech) port:
       cat /etc/venus/canbus_ports
       ip -details link show type can
  2. Set it in $REAL_DIR/config.ini:
       [can]
       interface = canX
     If you use the onboard VE.Can port, set its profile to "Disabled" in
     Settings -> Services -> VE.Can port (the driver sets 125 kbit/s itself).
  3. Set [limits] and [failsafe], then do a dry run (docs/COMMISSIONING.md).
  4. Re-run $REAL_DIR/install.sh (it removes the down file), then start:
       svc -u /service/$NAME
Nothing here has been hardware-verified.

Logs: tail -F /var/log/$NAME/current | tai64nlocal
MSG
else
    cat <<MSG

Installed. The service is enabled (interface: $IFACE) and daemontools starts
it within a few seconds.

Before you power the rectifiers from a battery bank:
  * Make sure $IFACE is NOT the BMS-Can (Pylontech) port.
  * If you use the onboard VE.Can port, set its profile to "Disabled" in
    Settings -> Services -> VE.Can port (the driver sets 125 kbit/s itself).
  * Follow docs/COMMISSIONING.md. Nothing here has been hardware-verified.

Logs: tail -F /var/log/$NAME/current | tai64nlocal
MSG
fi
