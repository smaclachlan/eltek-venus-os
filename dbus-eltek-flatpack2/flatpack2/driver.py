"""Driver orchestration: transport <-> shelf <-> policy <-> publisher.

No GLib/dbus imports: the entry script wires ``on_readable`` to an I/O watch
and ``tick`` to a 100 ms timer, and passes in a ``publisher`` callable. This is
the same wiring as tests/test_e2e.py plus link supervision and 1 Hz publishing.
See docs/ARCHITECTURE.md.

Failure isolation: ``publisher`` is called inside try/except with a
rate-limited error log;
only errors in the control core (policy, shelf, transport handling) propagate
and end the process.
Link recovery runs the blocking ``ip`` commands through an injected ``executor``
(the entry script supplies a worker thread that hands the result back on the
mainloop), so the mainloop never waits on a subprocess.
"""
import dataclasses
import logging
from datetime import datetime
from typing import Any, Callable, List, Optional

from .control import ControlPolicy, Decision
from .guard import RateLimitedLog, RepeatedCondition
from .link import LinkConfigurator
from .schedule import ScheduleRouter
from .shelf import ShelfManager, ShelfSnapshot
from .soc import SocController, SocDirective, SocInputs, SocSettings
from .transport import CanTransport, SocketCanTransport, TransportError
from .window import ScheduleSlot, WindowController, WindowState

log = logging.getLogger(__name__)

PUBLISH_INTERVAL_S = 1.0
RECOVER_INTERVAL_S = 5.0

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


#: publisher(snapshot, decision, now, window_state, soc_directive); the directive
#: is None when the SOC feature is off.
Publisher = Callable[[ShelfSnapshot, Decision, float, WindowState, Optional[SocDirective]],
                     None]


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
        """Synchronous recovery (startup): prepare, then reopen if the link is up."""
        return bool(self.prepare(now)) and self.is_up() and self.reopen()


class SocketCanSupervisor(LinkSupervisor):
    def __init__(self, transport: SocketCanTransport, configurator: LinkConfigurator,
                 bitrate: int, restart_ms: int) -> None:
        self._t = transport
        self._cfg = configurator
        self._bitrate = bitrate
        self._restart_ms = restart_ms

    def is_up(self) -> bool:
        return self._t.is_link_up()

    def prepare(self, now: float) -> bool:
        # Rate-limited (30 s) inside; failures are logged, not raised. Runs ``ip``
        # with short timeouts; never touches the transport.
        self._cfg.ensure(self._t.ifname, self._bitrate, self._restart_ms, now)
        # Never open (and transmit on) a bus we refused to set up.
        return not self._cfg.is_refused(self._t.ifname)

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
                 publisher: Publisher, window: WindowController,
                 supervisor: Optional[LinkSupervisor] = None,
                 mode_on: Callable[[], bool] = lambda: True,
                 user_limit: Callable[[], float] = lambda: 1e9,
                 on_reopen: Optional[Callable[[], None]] = None,
                 wall_clock: Callable[[], datetime] = datetime.now,
                 executor: Executor = run_inline,
                 on_link_down: Optional[Callable[[], None]] = None,
                 soc: Optional[SocController] = None,
                 soc_inputs: Callable[[], SocInputs] = SocInputs,
                 soc_settings: Callable[[], SocSettings] = SocSettings,
                 schedule: Optional[ScheduleRouter] = None) -> None:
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
        #: Called once when the link is lost, before any close/reopen: the entry
        #: script removes its I/O watch here.
        self.on_link_down = on_link_down
        self.executor = executor
        #: SOC-aware control; None = the feature is off.
        self.soc = soc
        self.soc_inputs = soc_inputs
        self.soc_settings = soc_settings
        #: Chooses between the ESS and the internal schedule every tick; None =
        #: the schedule is whatever ``set_schedule`` was given last.
        self.schedule = schedule
        self._errors = RateLimitedLog(log)
        self._link_lost = RepeatedCondition(log)
        self._recovering = False
        self.link_ok = True
        self.decision = None  # type: Optional[Decision]
        self._last_park = None  # type: Optional[bool]    # for the transition log
        self.window_state = None  # type: Optional[WindowState]
        self.soc_directive = None  # type: Optional[SocDirective]
        self._last_publish = None  # type: Optional[float]
        self._next_recover = 0.0

    # -- I/O ----------------------------------------------------------------

    def _fail(self, exc: Exception) -> None:
        if self.link_ok:
            self._link_lost.occurred("CAN link lost: %s", exc)
            self.link_ok = False
            if self.on_link_down is not None:
                try:
                    self.on_link_down()
                except Exception:
                    self._errors.error("on_link_down", "link-down handler failed")
        self.link_ok = False

    def _send(self, frame) -> bool:
        """Send one frame; False if it was not sent (the shelf retries it later)."""
        try:
            return bool(self.transport.send(frame))
        except TransportError as exc:
            self._fail(exc)
            return False

    def on_readable(self, now: float) -> bool:
        """Drain the transport. Returns False if the link is down (drop the watch)."""
        if not self.link_ok:
            return False
        try:
            frames = self.transport.recv_all()
        except TransportError as exc:
            self._fail(exc)
            return False
        if frames:
            self._link_lost.cleared("CAN link healthy again (frames received)")
        for frame in frames:
            for reply in self.shelf.on_frame(frame, now):
                if not self._send(reply):
                    break
        return self.link_ok

    # -- window inputs (called by the D-Bus side) ------------------------------

    def set_schedule(self, slots: Optional[List[ScheduleSlot]]) -> None:
        """``None`` = schedule unavailable (parks); a list is the schedule."""
        self.window.set_schedule(slots)

    def set_override(self, mode: int, expires_at: Optional[datetime] = None) -> None:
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

        if self.schedule is not None:
            self.window.set_schedule(self.schedule.update(now))
        self.window.set_mode_on(self.mode_on())
        state = self.window.evaluate(self.wall_clock())
        self.window_state = state
        user_limit = self.user_limit()
        directive = None  # type: Optional[SocDirective]
        if self.soc is not None:
            inputs = dataclasses.replace(self.soc_inputs(),
                                         eltek_current_a=self.shelf.total_current_a(now))
            if self.schedule is not None:
                inputs = self.schedule.soc_inputs(inputs)
            directive = self.soc.evaluate(now, state, inputs, self.soc_settings(),
                                          self.policy.current_cap(now, user_limit))
        self.soc_directive = directive
        self.decision = self.policy.decide(now, user_limit, window=state, soc=directive)
        self.shelf.set_output(self.decision.voltage_v, self.decision.current_a)
        if self.decision.park != self._last_park:
            log.info("%s: %s", "parked" if self.decision.park else "released",
                     self.decision.source)
            self._last_park = self.decision.park
        self.shelf.set_parked(self.decision.park)
        if self.link_ok:
            self.shelf.tick(now, self._send)

        if self._last_publish is None or now - self._last_publish >= PUBLISH_INTERVAL_S:
            self._last_publish = now
            try:
                self.publisher(self.shelf.snapshot(now), self.decision, now, state,
                               directive)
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
        supervisor = self.supervisor
        # Only reopen once the interface really is up: while it stays down there
        # is nothing to recover, and reopening (then failing the poll again)
        # would flap and log "recovered" every attempt.
        if supervisor.is_up() and supervisor.reopen():  # type: ignore[union-attr]
            log.debug("CAN link reopened")
            self.link_ok = True
            if self.on_reopen is not None:
                self.on_reopen()
