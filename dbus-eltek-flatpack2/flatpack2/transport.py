"""CAN transports: raw SocketCAN and an in-memory loopback pair.

Link configuration (``ip``) and interface resolution live in link.py. See
docs/ARCHITECTURE.md. This module depends only on
``flatpack2.protocol.Frame``; it never imports dbus, gi or velib.

Python 3.8+ syntax only; stdlib ``socket.AF_CAN`` only (no python-can).
"""
from __future__ import annotations

import abc
import collections
import errno
import logging
import os
import socket
import struct
import threading
import time
from typing import Callable

from flatpack2.guard import RepeatedCondition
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

#: Minimum interval between repeated log lines of the same kind (seconds).
LOG_INTERVAL_S = 10.0
#: Minimum interval between "still bus-off" summaries (seconds).
BUS_OFF_SUMMARY_S = 600.0


class TransportError(Exception):
    """Unrecoverable transport problem (link down, bad config, command failure)."""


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


# --- SocketCAN transport ---------------------------------------------------

class SocketCanTransport(CanTransport):
    """Raw SocketCAN (AF_CAN/CAN_RAW), non-blocking, 29-bit class-0x05 only."""

    def __init__(self, ifname: str, sysfs_root: str = "/sys/class/net",
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.ifname = ifname
        self._sysfs_root = sysfs_root
        self._sock: socket.socket | None = None
        self._limiter = _RateLimiter(LOG_INTERVAL_S, clock)
        self._bus_off = RepeatedCondition(log, BUS_OFF_SUMMARY_S, clock)

    def open(self) -> None:
        if self._sock is not None:
            return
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
        if frames:
            self._bus_off.cleared("%s: CAN bus healthy again (frames received)", self.ifname)
        return frames

    def _log_error_frame(self, raw: bytes) -> None:
        try:
            can_id, _dlc, data = unpack_raw(raw)
        except ValueError:
            return
        names = describe_error_frame(can_id & CAN_ERR_MASK, data)
        if can_id & _ERR_BUSOFF:
            self._bus_off.occurred("%s: CAN bus-off (%s)", self.ifname, ", ".join(names))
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
