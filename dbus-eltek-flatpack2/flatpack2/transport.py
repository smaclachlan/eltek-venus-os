"""CAN transports, link configuration and interface resolution.

See docs/ARCHITECTURE.md section 3.2. This module depends only on
``flatpack2.protocol.Frame``; it never imports dbus, gi or velib.

Python 3.8+ syntax only; stdlib ``socket.AF_CAN`` only (no python-can).
"""
from __future__ import annotations

import abc
import collections
import errno
import json
import logging
import os
import re
import socket
import struct
import subprocess
import threading
import time
from typing import Callable, NamedTuple, Sequence

from flatpack2.protocol import Frame

log = logging.getLogger(__name__)

# --- Linux CAN constants (linux/can.h, linux/can/raw.h) --------------------
CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000
CAN_ERR_FLAG = 0x20000000
CAN_EFF_MASK = 0x1FFFFFFF
CAN_ERR_MASK = 0x1FFFFFFF

# Not exported by every Python build, so fall back to the kernel values.
SOL_CAN_RAW = getattr(socket, "SOL_CAN_RAW", 101)
CAN_RAW_FILTER = getattr(socket, "CAN_RAW_FILTER", 1)
CAN_RAW_ERR_FILTER = getattr(socket, "CAN_RAW_ERR_FILTER", 2)

#: All Flatpack2 rectifier traffic is device class 0x05 in the top byte.
FLATPACK_CLASS_ID = 0x05000000
FLATPACK_CLASS_MASK = 0x1F000000

# struct can_frame: canid_t (u32), dlc (u8), 3 pad bytes, data[8]
_CAN_FRAME_FMT = "=IB3x8s"
CAN_FRAME_SIZE = struct.calcsize(_CAN_FRAME_FMT)  # 16
_FILTER_FMT = "=II"

# Error-frame class bits (can_id of an error frame, linux/can/error.h)
_ERR_CLASSES = (
    (0x001, "tx-timeout"),
    (0x002, "lost-arbitration"),
    (0x004, "controller"),
    (0x008, "protocol"),
    (0x010, "transceiver"),
    (0x020, "no-ack"),
    (0x040, "bus-off"),
    (0x080, "bus-error"),
    (0x100, "restarted"),
)
_ERR_CTRL_BITS = (
    (0x01, "rx-overflow"),
    (0x02, "tx-overflow"),
    (0x04, "rx-warning"),
    (0x08, "tx-warning"),
    (0x10, "rx-passive"),
    (0x20, "tx-passive"),
    (0x40, "back-to-active"),
)
_ERR_BUSOFF = 0x040
_ERR_RESTARTED = 0x100
_ERR_CTRL = 0x004

ARPHRD_CAN = 280
IFF_UP = 0x1

#: Minimum interval between repeated log lines of the same kind (seconds).
LOG_INTERVAL_S = 10.0
#: Minimum interval between link reconfiguration attempts (seconds).
RECONFIGURE_INTERVAL_S = 30.0


class TransportError(Exception):
    """Unrecoverable transport problem (link down, bad config, command failure)."""


class LinkRefused(TransportError):
    """Refused to reconfigure an interface that is already UP at another bitrate."""


# --- pure helpers ----------------------------------------------------------

def pack_frame(frame: Frame) -> bytes:
    """Pack a Frame as a 16-byte ``struct can_frame`` with CAN_EFF_FLAG set."""
    data = bytes(frame.data)
    if len(data) > 8:
        raise ValueError(f"CAN data longer than 8 bytes: {len(data)}")
    if frame.can_id < 0 or frame.can_id > CAN_EFF_MASK:
        raise ValueError(f"CAN id out of 29-bit range: 0x{frame.can_id:X}")
    return struct.pack(_CAN_FRAME_FMT, frame.can_id | CAN_EFF_FLAG, len(data),
                       data.ljust(8, b"\x00"))


def unpack_raw(raw: bytes) -> tuple[int, int, bytes]:
    """Split a raw ``struct can_frame`` into (can_id incl. flags, dlc, data[:dlc]).

    Raises ValueError for a short buffer.
    """
    if len(raw) < CAN_FRAME_SIZE:
        raise ValueError(f"short CAN frame: {len(raw)} bytes")
    can_id, dlc, data = struct.unpack(_CAN_FRAME_FMT, raw[:CAN_FRAME_SIZE])
    return can_id, min(dlc, 8), data[:min(dlc, 8)]


def unpack_frame(raw: bytes) -> Frame | None:
    """Convert a raw ``struct can_frame`` to a Frame.

    Returns None for frames we never want: error frames, RTR frames, and
    standard (11-bit) frames. The EFF flag is masked off the returned id.
    """
    try:
        can_id, _dlc, data = unpack_raw(raw)
    except ValueError:
        return None
    if can_id & CAN_ERR_FLAG or can_id & CAN_RTR_FLAG or not can_id & CAN_EFF_FLAG:
        return None
    return Frame(can_id=can_id & CAN_EFF_MASK, data=data)


def is_error_frame(raw: bytes) -> bool:
    """True if the raw frame has CAN_ERR_FLAG set."""
    if len(raw) < 4:
        return False
    return bool(struct.unpack("=I", raw[:4])[0] & CAN_ERR_FLAG)


def describe_error_frame(can_id: int, data: bytes) -> list[str]:
    """Return human-readable names for the conditions in an error frame."""
    names = [name for bit, name in _ERR_CLASSES if can_id & bit]
    if can_id & _ERR_CTRL and len(data) > 1:
        names.extend("ctrl:" + name for bit, name in _ERR_CTRL_BITS if data[1] & bit)
    return names


def build_filters() -> bytes:
    """Kernel CAN_RAW_FILTER payload: extended frames of device class 0x05."""
    return struct.pack(_FILTER_FMT, FLATPACK_CLASS_ID | CAN_EFF_FLAG,
                       FLATPACK_CLASS_MASK | CAN_EFF_FLAG)


class _RateLimiter:
    """Allow an event at most once per ``interval`` seconds per key."""

    def __init__(self, interval: float = LOG_INTERVAL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._interval = interval
        self._clock = clock
        self._last: dict[str, float] = {}

    def allow(self, key: str) -> bool:
        now = self._clock()
        last = self._last.get(key)
        if last is not None and now - last < self._interval:
            return False
        self._last[key] = now
        return True


# --- transport interface ---------------------------------------------------

class CanTransport(abc.ABC):
    """Abstract CAN transport: non-blocking frame IO with a watchable fd."""

    @abc.abstractmethod
    def open(self) -> None:
        """Open the transport."""

    @abc.abstractmethod
    def close(self) -> None:
        """Close the transport (idempotent)."""

    @abc.abstractmethod
    def fileno(self) -> int:
        """File descriptor for GLib.io_add_watch (readable when frames wait)."""

    @abc.abstractmethod
    def send(self, frame: Frame) -> bool:
        """Send a frame. False if it could not be queued (logged, rate-limited).

        Raises TransportError on fatal errors (e.g. link down).
        """

    @abc.abstractmethod
    def recv_all(self) -> list[Frame]:
        """Non-blocking drain of all pending frames."""


# --- link configuration ----------------------------------------------------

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


# --- SocketCAN transport ---------------------------------------------------

class SocketCanTransport(CanTransport):
    """Raw SocketCAN (AF_CAN/CAN_RAW), non-blocking, 29-bit class-0x05 only."""

    def __init__(self, ifname: str, bitrate: int | None = None,
                 configure_link: bool = False, restart_ms: int = 100,
                 configurator: LinkConfigurator | None = None,
                 sysfs_root: str = "/sys/class/net",
                 clock: Callable[[], float] = time.monotonic) -> None:
        if configure_link and not bitrate:
            raise ValueError("configure_link requires a bitrate")
        self.ifname = ifname
        self.bitrate = bitrate
        self.configure_link = configure_link
        self.restart_ms = restart_ms
        self._configurator = configurator
        self._sysfs_root = sysfs_root
        self._sock: socket.socket | None = None
        self._limiter = _RateLimiter(LOG_INTERVAL_S, clock)

    def open(self) -> None:
        if self._sock is not None:
            return
        if self.configure_link:
            cfg = self._configurator or LinkConfigurator(sysfs_root=self._sysfs_root)
            cfg.configure(self.ifname, int(self.bitrate or 0), self.restart_ms)
        try:
            sock = socket.socket(socket.PF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
            try:
                sock.setsockopt(SOL_CAN_RAW, CAN_RAW_FILTER, build_filters())
                sock.setsockopt(SOL_CAN_RAW, CAN_RAW_ERR_FILTER, CAN_ERR_MASK)
                sock.bind((self.ifname,))
                sock.setblocking(False)
            except OSError:
                sock.close()
                raise
        except OSError as exc:
            raise TransportError(f"cannot open CAN interface {self.ifname}: {exc}") from exc
        self._sock = sock
        log.info("Opened SocketCAN interface %s", self.ifname)

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def fileno(self) -> int:
        if self._sock is None:
            raise TransportError("transport not open")
        return self._sock.fileno()

    def is_link_up(self) -> bool:
        """True if sysfs operstate is up (or unknown, as reported by vcan)."""
        try:
            with open(os.path.join(self._sysfs_root, self.ifname, "operstate")) as fh:
                return fh.read().strip().lower() in ("up", "unknown")
        except OSError:
            return False

    def send(self, frame: Frame) -> bool:
        if self._sock is None:
            raise TransportError("transport not open")
        raw = pack_frame(frame)
        try:
            self._sock.send(raw)
        except OSError as exc:
            if exc.errno in (errno.ENOBUFS, errno.EAGAIN, errno.EWOULDBLOCK):
                if self._limiter.allow("send-full"):
                    log.warning("%s: TX queue full (%s); frame 0x%08X dropped",
                                self.ifname, errno.errorcode.get(exc.errno), frame.can_id)
                return False
            if exc.errno == errno.ENETDOWN:
                raise TransportError(f"{self.ifname} is down") from exc
            raise TransportError(f"send on {self.ifname} failed: {exc}") from exc
        return True

    def recv_all(self) -> list[Frame]:
        if self._sock is None:
            raise TransportError("transport not open")
        frames: list[Frame] = []
        while True:
            try:
                raw = self._sock.recv(CAN_FRAME_SIZE)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                    break
                if exc.errno == errno.ENOBUFS:
                    if self._limiter.allow("recv-overflow"):
                        log.warning("%s: receive buffer overflow", self.ifname)
                    continue
                if exc.errno == errno.ENETDOWN:
                    raise TransportError(f"{self.ifname} is down") from exc
                raise TransportError(f"recv on {self.ifname} failed: {exc}") from exc
            if not raw:
                break
            if is_error_frame(raw):
                self._log_error_frame(raw)
                continue
            frame = unpack_frame(raw)
            if frame is not None:
                frames.append(frame)
        return frames

    def _log_error_frame(self, raw: bytes) -> None:
        try:
            can_id, _dlc, data = unpack_raw(raw)
        except ValueError:
            return
        names = describe_error_frame(can_id & CAN_ERR_MASK, data)
        if can_id & _ERR_BUSOFF:
            if self._limiter.allow("bus-off"):
                log.error("%s: CAN bus-off (%s)", self.ifname, ", ".join(names))
        elif can_id & (_ERR_CTRL | _ERR_RESTARTED):
            if self._limiter.allow("controller"):
                log.warning("%s: CAN controller: %s", self.ifname, ", ".join(names))
        elif self._limiter.allow("bus-error"):
            # Typically no-ack/bus-error while no rectifier is connected.
            log.info("%s: CAN error frame: %s", self.ifname, ", ".join(names) or hex(can_id))


# --- in-memory loopback ----------------------------------------------------

class _LoopbackEnd(CanTransport):
    """One end of a LoopbackPair. Use LoopbackPair to create these."""

    def __init__(self, name: str, max_queue: int) -> None:
        self.name = name
        self._max_queue = max_queue
        self._queue: collections.deque[Frame] = collections.deque()
        self._lock = threading.Lock()
        self._rd, self._wr = socket.socketpair()
        self._rd.setblocking(False)
        self._wr.setblocking(False)
        self._peer: _LoopbackEnd | None = None
        self._closed = False

    def open(self) -> None:
        if self._closed:
            raise TransportError(f"loopback end {self.name} was closed")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._queue.clear()
        self._rd.close()
        self._wr.close()

    def fileno(self) -> int:
        if self._closed:
            raise TransportError(f"loopback end {self.name} is closed")
        return self._rd.fileno()

    def _deliver(self, frame: Frame) -> bool:
        """Called by the peer: queue a frame here and wake our reader."""
        with self._lock:
            if self._closed or len(self._queue) >= self._max_queue:
                return False
            self._queue.append(frame)
            try:
                self._wr.send(b"\x00")  # one wakeup byte per queued frame
            except BlockingIOError:
                pass  # socket buffer full: reader is already woken
        return True

    def send(self, frame: Frame) -> bool:
        if self._closed:
            raise TransportError(f"loopback end {self.name} is closed")
        # Same validation as the real transport.
        pack_frame(frame)
        assert self._peer is not None
        return self._peer._deliver(Frame(can_id=frame.can_id, data=bytes(frame.data)))

    def recv_all(self) -> list[Frame]:
        if self._closed:
            raise TransportError(f"loopback end {self.name} is closed")
        with self._lock:
            while True:  # drain wakeup bytes
                try:
                    if not self._rd.recv(4096):
                        break
                except (BlockingIOError, InterruptedError):
                    break
            frames = list(self._queue)
            self._queue.clear()
        return frames


class LoopbackPair:
    """Two transports wired back to back in memory (tests, ``--simulate``).

    ``pair.driver.send(f)`` appears in ``pair.simulator.recv_all()`` and vice
    versa. Each end has a real, selectable ``fileno()`` that is readable
    while frames are waiting, so it works with ``GLib.io_add_watch``.
    """

    def __init__(self, max_queue: int = 10000) -> None:
        self.driver = _LoopbackEnd("driver", max_queue)
        self.simulator = _LoopbackEnd("simulator", max_queue)
        self.driver._peer = self.simulator
        self.simulator._peer = self.driver

    def __iter__(self):
        return iter((self.driver, self.simulator))

    def close(self) -> None:
        self.driver.close()
        self.simulator.close()
