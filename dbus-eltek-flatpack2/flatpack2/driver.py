"""Driver orchestration: transport <-> shelf <-> policy <-> publisher.

No GLib/dbus imports: the entry script wires ``on_readable`` to an I/O watch
and ``tick`` to a 100 ms timer, and passes in a ``publisher`` callable. This is
the same wiring as tests/test_e2e.py plus link supervision and 1 Hz publishing.
See docs/ARCHITECTURE.md section 3.6.

Failure isolation (section 9): ``publisher`` and the override-reverted callback
are called inside try/except with a rate-limited error log; only errors in the
control core (policy, shelf, transport handling) propagate and end the process.
Link recovery runs the blocking ``ip`` commands through an injected ``executor``
(the entry script supplies a worker thread that hands the result back on the
mainloop), so the mainloop never waits on a subprocess.
"""
import logging
from datetime import datetime
from typing import Any, Callable, List, Optional

from .control import ControlPolicy, Decision
from .guard import RateLimitedLog
from .shelf import ShelfManager, ShelfSnapshot
from .transport import CanTransport, LinkConfigurator, SocketCanTransport, TransportError
from .window import (
    REASON_SCHEDULE_CLOSED,
    REASON_SCHEDULE_OPEN,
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
_CLOCK_DEPENDENT = frozenset([REASON_SCHEDULE_OPEN, REASON_SCHEDULE_CLOSED])

#: executor(work, done): run ``work()`` off the mainloop and call ``done(result)``
#: back on it (``False`` if ``work`` raised). ``run_inline`` does both at once.
Executor = Callable[[Callable[[], Any], Callable[[Any], None]], None]


def run_inline(work: Callable[[], Any], done: Callable[[Any], None]) -> None:
    """Synchronous executor (tests, simulation): no thread."""
    try:
        result = work()
    except Exception:
        log.exception("link recovery work failed")
        result = False
    done(result)


#: publisher(snapshot, decision, now, window_state); window_state is None when
#: the driver has no WindowController.
Publisher = Callable[[ShelfSnapshot, Decision, float, Optional[WindowState]], None]


class LinkSupervisor:
    """Checks the CAN link and brings it back. Subclass/fake for tests."""

    def is_up(self) -> bool:
        raise NotImplementedError

    def prepare(self, now: float) -> bool:
        """Blocking part of a recovery (runs ``ip``); safe to run in a worker
        thread, must not touch the transport. False: do not reopen."""
        raise NotImplementedError

    def reopen(self) -> bool:
        """Mainloop part: close and reopen the transport. True if it is open."""
        raise NotImplementedError

    def recover(self, now: float) -> bool:
        """Synchronous recovery (startup): prepare, then reopen."""
        return bool(self.prepare(now)) and self.reopen()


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

    def prepare(self, now: float) -> bool:
        if self._configure:
            # Rate-limited (30 s) inside; failures are logged, not raised. Runs
            # ``ip`` with short timeouts; never touches the transport.
            self._cfg.ensure(self._t.ifname, self._bitrate, self._restart_ms, now)
            if self._cfg.is_refused(self._t.ifname):
                return False      # never open (and transmit on) a bus we refused to set up
        return True

    def reopen(self) -> bool:
        self._t.close()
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
                 failsafe_v: Optional[float] = None,
                 on_override_reverted: Optional[Callable[[], None]] = None,
                 executor: Executor = run_inline,
                 on_link_down: Optional[Callable[[], None]] = None) -> None:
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
        #: Comms-failure fail-safe (EEPROM default) voltage: a constant from
        #: config, handed to the shelf once. None = the driver never writes it.
        self.failsafe_v = failsafe_v
        if failsafe_v is not None:
            shelf.set_default_voltage(failsafe_v)
        self.on_override_reverted = on_override_reverted
        #: Called once when the link is lost, before any close/reopen: the entry
        #: script removes its I/O watch here.
        self.on_link_down = on_link_down
        self.executor = executor
        self._errors = RateLimitedLog(log)
        self._recovering = False
        self.link_ok = True
        self.decision = None  # type: Optional[Decision]
        self.window_state = None  # type: Optional[WindowState]
        self._last_publish = None  # type: Optional[float]
        self._next_recover = 0.0

    # -- I/O ----------------------------------------------------------------

    def _fail(self, exc: Exception) -> None:
        if self.link_ok:
            log.error("CAN link lost: %s", exc)
            self.link_ok = False
            if self.on_link_down is not None:
                try:
                    self.on_link_down()
                except Exception:
                    self._errors.error("on_link_down", "link-down handler failed")
        self.link_ok = False

    def _send_one(self, frame) -> bool:
        """Send one frame; False if it was not sent (shelf retries it later)."""
        try:
            return bool(self.transport.send(frame))
        except TransportError as exc:
            self._fail(exc)
            return False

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

    def set_schedule(self, slots: Optional[List[ScheduleSlot]]) -> None:
        """``None`` = schedule unavailable (parks); a list is the schedule."""
        if self.window is not None:
            self.window.set_schedule(slots)

    def set_override(self, mode: int, expires_at: Optional[datetime] = None) -> None:
        if self.window is not None:
            self.window.set_override(mode, expires_at)

    # -- periodic -----------------------------------------------------------

    def tick(self, now: float) -> None:
        """Call every 100 ms."""
        if self.supervisor is not None:
            if self.link_ok and not self.supervisor.is_up():
                self._fail(TransportError("link is not up"))
            if not self.link_ok and not self._recovering and now >= self._next_recover:
                self._next_recover = now + RECOVER_INTERVAL_S
                self._start_recovery(now)

        state = self._window_state()
        self.window_state = state
        self.decision = self.policy.decide(now, self.mode_on(), self.user_limit(),
                                           window=state)
        self.shelf.set_output(self.decision.voltage_v, self.decision.current_a)
        self.shelf.set_parked(self.decision.park)
        if self.link_ok:
            self.shelf.tick(now, self._send_one)

        if self._last_publish is None or now - self._last_publish >= PUBLISH_INTERVAL_S:
            self._last_publish = now
            try:
                self.publisher(self.shelf.snapshot(now), self.decision, now, state)
            except Exception:
                # D-Bus trouble must never stop the control loop.
                self._errors.error("publish", "publish failed")

    def _start_recovery(self, now: float) -> None:
        """Run the blocking part of a link recovery off the mainloop; the result
        is handed back to ``_recovered`` on the mainloop."""
        self._recovering = True
        supervisor = self.supervisor

        def work() -> bool:
            return bool(supervisor.prepare(now))       # type: ignore[union-attr]

        self.executor(work, self._recovered)

    def _recovered(self, prepared: Any) -> None:
        self._recovering = False
        if not prepared or self.link_ok:
            return
        if self.supervisor.reopen():                   # type: ignore[union-attr]
            log.info("CAN link recovered")
            self.link_ok = True
            if self.on_reopen is not None:
                self.on_reopen()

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
                                state.override_expires, state.override_reverted)
        if state.override_reverted and self.on_override_reverted is not None:
            try:
                self.on_override_reverted()
            except Exception:
                self._errors.error("override_reverted", "clearing the expired override failed")
        return state
