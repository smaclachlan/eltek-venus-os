"""CAN link configuration with ``ip``, and interface resolution.

Brings the SocketCAN link up at the shelf bitrate, and refuses to touch an
interface that is already UP at another bitrate (probably the BMS-Can port).
Never imports dbus, gi or velib.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from typing import Callable, NamedTuple, Sequence

from flatpack2.transport import TransportError

log = logging.getLogger(__name__)

ARPHRD_CAN = 280
IFF_UP = 0x1

#: Minimum interval between link reconfiguration attempts (seconds).
RECONFIGURE_INTERVAL_S = 30.0


class LinkRefused(TransportError):
    """Refused to reconfigure an interface that is already UP at another bitrate."""


class CommandResult(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str]], CommandResult]


#: Per-command timeout for ``ip``. Link recovery runs in a worker thread (see
#: driver.py), but a hung command must still end quickly.
IP_TIMEOUT_S = 2.0


def default_runner(args: Sequence[str], timeout: float = IP_TIMEOUT_S) -> CommandResult:
    """Run a command without a shell. Never raises on non-zero exit; a command
    that runs longer than ``timeout`` is killed and reported as rc 127."""
    try:
        proc = subprocess.run(list(args), capture_output=True,
                              text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CommandResult(127, "", str(exc))
    return CommandResult(proc.returncode, proc.stdout or "", proc.stderr or "")


class LinkState(NamedTuple):
    """What we know about a CAN link. ``None`` means unknown."""
    up: bool
    bitrate: int | None = None
    restart_ms: int | None = None
    can_state: str | None = None  # e.g. ERROR-ACTIVE, BUS-OFF, STOPPED


Reader = Callable[[str], LinkState]


def parse_ip_json(text: str) -> LinkState | None:
    """Parse ``ip -details -json link show <if>`` output. None if unusable."""
    try:
        doc = json.loads(text)
        entry = doc[0]
        flags = entry.get("flags", [])
        info = (entry.get("linkinfo") or {}).get("info_data") or {}
        bittiming = info.get("bittiming") or {}
        bitrate = bittiming.get("bitrate")
        restart = info.get("restart_ms")
        return LinkState(up="UP" in flags,
                         bitrate=int(bitrate) if bitrate is not None else None,
                         restart_ms=int(restart) if restart is not None else None,
                         can_state=info.get("state"))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        return None


_FLAGS_RE = re.compile(r"<([^>]*)>")
_BITRATE_RE = re.compile(r"\bbitrate\s+(\d+)")
_RESTART_RE = re.compile(r"\brestart-ms\s+(\d+)")
_CANSTATE_RE = re.compile(r"\bcan\b.*?\bstate\s+([A-Z][A-Z-]+)", re.DOTALL)


def parse_ip_text(text: str) -> LinkState | None:
    """Parse BusyBox/iproute2 ``ip -details link show <if>`` text output."""
    m = _FLAGS_RE.search(text)
    if not m:
        return None
    flags = m.group(1).split(",")
    bit = _BITRATE_RE.search(text)
    rst = _RESTART_RE.search(text)
    cst = _CANSTATE_RE.search(text)
    return LinkState(up="UP" in flags,
                     bitrate=int(bit.group(1)) if bit else None,
                     restart_ms=int(rst.group(1)) if rst else None,
                     can_state=cst.group(1) if cst else None)


def read_sysfs_state(ifname: str, sysfs_root: str = "/sys/class/net") -> LinkState | None:
    """Last-resort state from sysfs: admin-up flag only; bitrate is unknown."""
    try:
        with open(os.path.join(sysfs_root, ifname, "flags")) as fh:
            flags = int(fh.read().strip(), 0)
    except (OSError, ValueError):
        return None
    return LinkState(up=bool(flags & IFF_UP))


class LinkConfigurator:
    """Configure a SocketCAN link with ``ip``. Idempotent and rate-limited."""

    def __init__(self, runner: Runner | None = None, reader: Reader | None = None,
                 ip_cmd: str = "ip", sysfs_root: str = "/sys/class/net",
                 min_interval_s: float = RECONFIGURE_INTERVAL_S,
                 force_reconfigure: bool = False) -> None:
        self._force = force_reconfigure
        self._refused: set[str] = set()
        self._runner = runner or default_runner
        self._reader = reader or self._read_system
        self._ip = ip_cmd
        self._sysfs_root = sysfs_root
        self._min_interval = min_interval_s
        self._last_ensure: dict[str, float] = {}

    def _read_system(self, ifname: str) -> LinkState:
        """Try ``ip -json``, then ``ip`` text, then sysfs (BusyBox-friendly)."""
        res = self._runner([self._ip, "-details", "-json", "link", "show", ifname])
        if res.returncode == 0:
            state = parse_ip_json(res.stdout)
            if state is not None:
                return state
        res = self._runner([self._ip, "-details", "link", "show", ifname])
        if res.returncode == 0:
            state = parse_ip_text(res.stdout)
            if state is not None:
                return state
        state = read_sysfs_state(ifname, self._sysfs_root)
        if state is not None:
            return state
        return LinkState(up=False)

    def read_state(self, ifname: str) -> LinkState:
        return self._reader(ifname)

    def is_configured(self, ifname: str, bitrate: int) -> bool:
        state = self.read_state(ifname)
        return (state.up and state.bitrate == bitrate
                and state.can_state not in ("BUS-OFF", "STOPPED"))

    def _run(self, args: list[str]) -> None:
        res = self._runner(args)
        if res.returncode != 0:
            raise TransportError(
                f"{' '.join(args)} failed (rc={res.returncode}): {res.stderr.strip()}")

    def configure(self, ifname: str, bitrate: int, restart_ms: int = 100) -> bool:
        """Bring ``ifname`` up at ``bitrate``. Returns True if it reconfigured.

        Skips all work if the bitrate already matches and the link is up.
        Raises TransportError if a command fails.
        """
        if self.is_configured(ifname, bitrate):
            log.debug("%s already up at %d bit/s; not reconfiguring", ifname, bitrate)
            return False
        state = self.read_state(ifname)
        if state.up and state.bitrate is not None and state.bitrate != bitrate:
            if not self._force:
                raise LinkRefused(
                    f"{ifname} is UP at {state.bitrate} bit/s (state {state.can_state}), not "
                    f"{bitrate}; it is probably in use by something else (e.g. the BMS-Can "
                    f"port). Not reconfiguring. Check [can] interface, or set "
                    f"[can] force_reconfigure = true if you are sure")
            log.warning("%s is UP at %d bit/s; reconfiguring to %d (force_reconfigure)",
                        ifname, state.bitrate, bitrate)
        log.info("Configuring %s: %d bit/s, restart-ms %d", ifname, bitrate, restart_ms)
        ip = self._ip
        self._run([ip, "link", "set", ifname, "down"])
        self._run([ip, "link", "set", ifname, "type", "can", "bitrate", str(bitrate),
                   "restart-ms", str(restart_ms)])
        self._run([ip, "link", "set", ifname, "up"])
        return True

    def ensure(self, ifname: str, bitrate: int, restart_ms: int, now: float) -> bool:
        """Mainloop hook: check and, if needed, reconfigure, at most once per 30 s.

        ``now`` is a monotonic timestamp supplied by the caller. The first call
        for an interface acts immediately; calls inside the interval do
        nothing (no ``ip`` process is spawned). Failures are logged, not raised.
        Returns True only if the link was reconfigured.
        """
        last = self._last_ensure.get(ifname)
        if last is not None and now - last < self._min_interval:
            return False
        self._last_ensure[ifname] = now
        try:
            changed = self.configure(ifname, bitrate, restart_ms)
        except LinkRefused as exc:
            self._refused.add(ifname)
            log.error("Refusing to configure %s: %s", ifname, exc)
            return False
        except TransportError as exc:
            self._refused.discard(ifname)
            log.error("Could not (re)configure %s: %s", ifname, exc)
            return False
        self._refused.discard(ifname)
        return changed

    def is_refused(self, ifname: str) -> bool:
        """True if the last ensure() refused to touch ``ifname``."""
        return ifname in self._refused


# --- interface resolution --------------------------------------------------

def resolve_interface(spec: str, sysfs_root: str = "/sys/class/net") -> str:
    """Resolve a config interface spec to a netdev name.

    ``spec`` is a literal name (``can1``) or ``driver:<name>`` (e.g.
    ``driver:gs_usb``), matched against the basename of the realpath of
    ``<sysfs_root>/<if>/device/driver`` for CAN-type interfaces only.
    Raises TransportError on zero or multiple matches.
    """
    spec = (spec or "").strip()
    if not spec:
        raise TransportError("empty CAN interface spec")
    if not spec.startswith("driver:"):
        return spec
    driver = spec[len("driver:"):].strip()
    if not driver:
        raise TransportError(f"empty driver name in interface spec {spec!r}")
    try:
        names = sorted(os.listdir(sysfs_root))
    except OSError as exc:
        raise TransportError(f"cannot list {sysfs_root}: {exc}") from exc
    matches: list[str] = []
    for name in names:
        base = os.path.join(sysfs_root, name)
        try:
            with open(os.path.join(base, "type")) as fh:
                if int(fh.read().strip()) != ARPHRD_CAN:
                    continue
        except (OSError, ValueError):
            continue
        drv = os.path.join(base, "device", "driver")
        if not os.path.exists(drv):
            continue
        if os.path.basename(os.path.realpath(drv)) == driver:
            matches.append(name)
    if not matches:
        raise TransportError(f"no CAN interface uses driver {driver!r}")
    if len(matches) > 1:
        raise TransportError("multiple CAN interfaces use driver {!r}: {}; "
                             "set the interface name explicitly".format(driver, ", ".join(matches)))
    return matches[0]
