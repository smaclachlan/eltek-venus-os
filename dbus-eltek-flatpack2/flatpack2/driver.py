"""Driver orchestration: transport <-> shelf <-> policy <-> publisher.

No GLib/dbus imports: the entry script wires ``on_readable`` to an I/O watch
and ``tick`` to a 100 ms timer, and passes in a ``publisher`` callable. This is
the same wiring as tests/test_e2e.py plus link supervision and 1 Hz publishing.
See docs/ARCHITECTURE.md section 3.6.
"""
import logging
from datetime import datetime
from typing import Callable, List, Optional

from .control import ControlPolicy, Decision
from .shelf import ShelfManager, ShelfSnapshot
from .transport import CanTransport, LinkConfigurator, SocketCanTransport, TransportError
from .window import (
    REASON_SCHEDULE_CLOSED,
    REASON_SCHEDULE_OPEN,
    REASON_SOC_TARGET,
    ScheduleSlot,
    WindowController,
    WindowState,
)

log = logging.getLogger(__name__)

PUBLISH_INTERVAL_S = 1.0
RECOVER_INTERVAL_S = 5.0

#: Wall clock (naive local time) below which the date is not trusted.
MIN_VALID_YEAR = 2025
REASON_CLOCK_INVALID = "clock_invalid"
_CLOCK_DEPENDENT = frozenset([REASON_SCHEDULE_OPEN, REASON_SCHEDULE_CLOSED, REASON_SOC_TARGET])

#: publisher(snapshot, decision, now, window_state); window_state is None when
#: the driver has no WindowController.
Publisher = Callable[[ShelfSnapshot, Decision, float, Optional[WindowState]], None]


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
                 on_reopen: Optional[Callable[[], None]] = None,
                 window: Optional[WindowController] = None,
                 wall_clock: Callable[[], datetime] = datetime.now,
                 off_default_v: Optional[float] = None,
                 on_default_v: Optional[float] = None,
                 on_override_reverted: Optional[Callable[[], None]] = None) -> None:
        self.transport = transport
        self.shelf = shelf
        self.policy = policy
        self.publisher = publisher
        self.supervisor = supervisor
        self.mode_on = mode_on
        self.user_limit = user_limit
        self.on_reopen = on_reopen
        self.window = window
        self.wall_clock = wall_clock
        self.off_default_v = off_default_v
        self.on_default_v = (on_default_v if on_default_v is not None
                             else shelf.cfg.default_voltage_v)
        self.on_override_reverted = on_override_reverted
        self.link_ok = True
        self.decision = None  # type: Optional[Decision]
        self.window_state = None  # type: Optional[WindowState]
        #: EEPROM default last *desired* (None until first established; a bad
        #: clock at start leaves it None so nothing is written).
        self._desired_default = None  # type: Optional[float]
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

    # -- window inputs (called by the D-Bus side) ------------------------------

    def set_schedule(self, slots: List[ScheduleSlot]) -> None:
        if self.window is not None:
            self.window.set_schedule(slots)

    def set_override(self, mode: int, expires_at: Optional[datetime] = None) -> None:
        if self.window is not None:
            self.window.set_override(mode, expires_at)

    def set_scheduled_charge(self, value: Optional[int]) -> None:
        if self.window is not None:
            self.window.set_scheduled_charge(value)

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

        state = self._window_state()
        self.window_state = state
        self.decision = self.policy.decide(now, self.mode_on(), self.user_limit(),
                                           window=state)
        self.shelf.set_output(self.decision.voltage_v, self.decision.current_a)
        self._apply_off_state(self.decision, state)
        if self.link_ok:
            self._send(self.shelf.tick(now))

        if self._last_publish is None or now - self._last_publish >= PUBLISH_INTERVAL_S:
            self._last_publish = now
            self.publisher(self.shelf.snapshot(now), self.decision, now, state)

    # -- charge window -----------------------------------------------------------

    def _window_state(self) -> Optional[WindowState]:
        """Evaluate the window for this tick, or None without a controller."""
        if self.window is None:
            return None
        self.window.set_mode_on(self.mode_on())
        wall = self.wall_clock()
        state = self.window.evaluate(wall)
        if wall.year < MIN_VALID_YEAR and state.reason in _CLOCK_DEPENDENT:
            # Clock sanity (ARCHITECTURE 7.4): the schedule needs real local
            # time. Overrides and /Mode off are not clock-dependent and keep
            # their own reasons; no_schedule needs no clock either.
            state = WindowState(False, REASON_CLOCK_INVALID, None, state.override_mode,
                                state.override_expires, False, state.override_reverted)
        if state.override_reverted and self.on_override_reverted is not None:
            self.on_override_reverted()
        return state

    def _apply_off_state(self, decision: Decision, state: Optional[WindowState]) -> None:
        if state is None:
            return
        if self.on_default_v is None:
            # EEPROM default management disabled ([shelf] default_voltage empty).
            self.shelf.set_parked(decision.park)
            return
        if decision.park and decision.swap_eeprom and self.off_default_v is not None:
            desired = self.off_default_v      # close sequence: park, then write off value
        elif decision.park and state.reason == REASON_CLOCK_INVALID:
            if self._desired_default is None:
                # Boot with a bad clock: we cannot tell if the window is open.
                # Park and write nothing until the clock is sane.
                self.shelf.set_default_voltage(None)
                self.shelf.set_parked(True)
                return
            desired = self._desired_default   # keep the last desired value
        else:
            desired = self.on_default_v       # open, soc_target, or swap disabled
        self._desired_default = desired
        self.shelf.apply_off_state(decision.park, desired)
