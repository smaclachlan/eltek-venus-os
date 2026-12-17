"""Driver orchestration: transport <-> shelf <-> policy <-> publisher.

No GLib/dbus imports: the entry script wires ``on_readable`` to an I/O watch
and ``tick`` to a 100 ms timer, and passes in a ``publisher`` callable. This is
the same wiring as tests/test_e2e.py plus link supervision and 1 Hz publishing.
See docs/ARCHITECTURE.md section 3.6.
"""
import logging
from typing import Callable, Optional

from .control import ControlPolicy, Decision
from .shelf import ShelfManager, ShelfSnapshot
from .transport import CanTransport, LinkConfigurator, SocketCanTransport, TransportError

log = logging.getLogger(__name__)

PUBLISH_INTERVAL_S = 1.0
RECOVER_INTERVAL_S = 5.0

Publisher = Callable[[ShelfSnapshot, Decision, float], None]


class LinkSupervisor:
    """Checks the CAN link and brings it back. Subclass/fake for tests."""

    def is_up(self) -> bool:
        raise NotImplementedError

    def recover(self, now: float) -> bool:
        """Close, reconfigure if needed, reopen. True if the transport is open again."""
        raise NotImplementedError


class SocketCanSupervisor(LinkSupervisor):
    def __init__(self, transport: SocketCanTransport, configurator: LinkConfigurator,
                 bitrate: int, restart_ms: int, configure_link: bool) -> None:
        self._t = transport
        self._cfg = configurator
        self._bitrate = bitrate
        self._restart_ms = restart_ms
        self._configure = configure_link

    def is_up(self) -> bool:
        return self._t.is_link_up()

    def recover(self, now: float) -> bool:
        self._t.close()
        if self._configure:
            # Rate-limited (30 s) inside; failures are logged, not raised.
            self._cfg.ensure(self._t.ifname, self._bitrate, self._restart_ms, now)
        try:
            self._t.open()
        except TransportError as exc:
            log.warning("CAN reopen failed: %s", exc)
            return False
        return True


class Driver:
    def __init__(self, transport: CanTransport, shelf: ShelfManager, policy: ControlPolicy,
                 publisher: Publisher, supervisor: Optional[LinkSupervisor] = None,
                 mode_on: Callable[[], bool] = lambda: True,
                 user_limit: Callable[[], float] = lambda: 1e9,
                 on_reopen: Optional[Callable[[], None]] = None) -> None:
        self.transport = transport
        self.shelf = shelf
        self.policy = policy
        self.publisher = publisher
        self.supervisor = supervisor
        self.mode_on = mode_on
        self.user_limit = user_limit
        self.on_reopen = on_reopen
        self.link_ok = True
        self.decision = None  # type: Optional[Decision]
        self._last_publish = None  # type: Optional[float]
        self._next_recover = 0.0

    # -- I/O ----------------------------------------------------------------

    def _fail(self, exc: Exception) -> None:
        if self.link_ok:
            log.error("CAN link lost: %s", exc)
        self.link_ok = False

    def _send(self, frames) -> None:
        for frame in frames:
            try:
                self.transport.send(frame)
            except TransportError as exc:
                self._fail(exc)
                return

    def on_readable(self, now: float) -> bool:
        """Drain the transport. Returns False if the link is down (drop the watch)."""
        if not self.link_ok:
            return False
        try:
            frames = self.transport.recv_all()
        except TransportError as exc:
            self._fail(exc)
            return False
        for frame in frames:
            self._send(self.shelf.on_frame(frame, now))
        return self.link_ok

    # -- periodic -----------------------------------------------------------

    def tick(self, now: float) -> None:
        """Call every 100 ms."""
        if self.supervisor is not None:
            if self.link_ok and not self.supervisor.is_up():
                self._fail(TransportError("link is not up"))
            if not self.link_ok and now >= self._next_recover:
                self._next_recover = now + RECOVER_INTERVAL_S
                if self.supervisor.recover(now):
                    log.info("CAN link recovered")
                    self.link_ok = True
                    if self.on_reopen is not None:
                        self.on_reopen()

        self.decision = self.policy.decide(now, self.mode_on(), self.user_limit())
        self.shelf.set_output(self.decision.voltage_v, self.decision.current_a)
        if self.link_ok:
            self._send(self.shelf.tick(now))

        if self._last_publish is None or now - self._last_publish >= PUBLISH_INTERVAL_S:
            self._last_publish = now
            self.publisher(self.shelf.snapshot(now), self.decision, now)
