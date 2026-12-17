#!/bin/sh
# Restart the service (SIGTERM; daemontools starts it again).
set -e
ROOT="${ROOT:-}"
exec svc -t "$ROOT/service/dbus-eltek-flatpack2"
