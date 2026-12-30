from datetime import datetime, timedelta

import pytest
from flatpack2.control import ControlPolicy, Limits
from flatpack2.driver import Driver, LinkSupervisor
from flatpack2.shelf import ShelfConfig, ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.store import UnitStore
from flatpack2.transport import LoopbackPair, TransportError
from flatpack2.window import ScheduleSlot, WindowController


class FakeSupervisor(LinkSupervisor):
    def __init__(self):
        self.up = True
        self.recovers = 0
        self.recover_ok = True
        self.reopens = 0

    def is_up(self):
        return self.up

    def prepare(self, now):
        self.recovers += 1
        self.up = self.recover_ok        # bringing the interface up works, or it stays down
        return self.recover_ok

    def reopen(self):
        self.reopens += 1
        return True


class Rig:
    def __init__(self, supervisor=None):
        self.pair = LoopbackPair()
        self.sim = SimulatedShelf(self.pair.simulator, make_units(3), BatteryModel())
        self.published = []
        self.policy = ControlPolicy(Limits())
        self.reopened = 0
        window = WindowController()
        window.set_override(1)                   # always open: these tests are about the link
        self.driver = Driver(
            self.pair.driver, ShelfManager(ShelfConfig(failsafe_v=52.0),
                                           UnitStore()),
            self.policy, lambda s, d, n, w, sd: self.published.append((n, s, d)), window,
            supervisor=supervisor, on_reopen=self._reopened)
        self.now = 0.0
        self._next_tick = 0.0

    def _reopened(self):
        self.reopened += 1

    def run(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.sim.step(self.now)
            self.driver.on_readable(self.now)
            if self.now >= self._next_tick:
                self._next_tick += 0.1
                self.policy.update_link(53.0, 30.0, self.now)
                self.driver.tick(self.now)
            self.now += 0.01


def test_publishes_at_one_hertz_with_live_data():
    rig = Rig()
    rig.run(10.0)
    times = [t for t, _, _ in rig.published]
    assert 10 <= len(times) <= 11
    assert all(0.99 <= b - a <= 1.11 for a, b in zip(times, times[1:]))
    _, snap, dec = rig.published[-1]
    assert snap.online_count == 3 and dec.source == "dvcc"


class FlakyTransport:
    """Wraps the driver end; raises TransportError while `broken`."""

    def __init__(self, inner):
        self.inner = inner
        self.broken = False

    def recv_all(self):
        if self.broken:
            raise TransportError("ENETDOWN")
        return self.inner.recv_all()

    def send(self, frame):
        if self.broken:
            raise TransportError("ENETDOWN")
        return self.inner.send(frame)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_recovers_after_transport_error():
    sup = FakeSupervisor()
    rig = Rig(supervisor=sup)
    flaky = FlakyTransport(rig.pair.driver)
    rig.driver.transport = flaky
    rig.run(8.0)
    assert rig.published[-1][1].online_count == 3 and sup.recovers == 0
    flaky.broken = True
    sup.up = False
    sup.recover_ok = False
    rig.run(7.0)                       # link down: recovery attempts are rate-limited
    assert not rig.driver.link_ok and 1 <= sup.recovers <= 2
    assert rig.published[-1][1].online_count == 0      # units went stale, still publishing
    flaky.broken = False
    sup.recover_ok = True
    rig.run(12.0)
    assert rig.driver.link_ok and rig.reopened == 1
    assert rig.published[-1][1].online_count == 3


def test_link_down_detected_by_supervisor_poll():
    sup = FakeSupervisor()
    rig = Rig(supervisor=sup)
    rig.run(3.0)
    sup.up = False
    rig.run(0.2)
    assert sup.recovers >= 1 and rig.driver.link_ok   # recovered immediately (fake)
    assert rig.reopened >= 1


def test_without_supervisor_error_stops_reads():
    rig = Rig()
    flaky = FlakyTransport(rig.pair.driver)
    rig.driver.transport = flaky
    rig.run(2.0)
    flaky.broken = True
    assert rig.driver.on_readable(rig.now) is False
    assert not rig.driver.link_ok
    rig.driver.tick(rig.now + 1.0)   # must not raise, still publishes
    assert rig.published


def test_mode_off_providers_are_honoured():
    rig = Rig()
    rig.driver.mode_on = lambda: False
    rig.run(2.0)
    assert rig.published[-1][2].source == "mode_off"


# --- charge window ---------------------------------------------------

NOON = datetime(2026, 12, 17, 12, 0)
IN_WINDOW = datetime(2026, 12, 18, 2, 0)
SLOT = ScheduleSlot(7, 3600, 6 * 3600)        # every day 01:00 + 6 h
FAILSAFE_V = 43.7


class WindowRig:
    def __init__(self, wall=NOON, n_units=1, schedule=(SLOT,),
                 failsafe_v=FAILSAFE_V):
        self.pair = LoopbackPair()
        self.units = make_units(n_units)
        self.sim = SimulatedShelf(self.pair.simulator, self.units,
                                  BatteryModel(ocv=51.0, r_int=0.01))
        self.published = []
        self.wall = wall
        self.mode = True
        self.policy = ControlPolicy(Limits())
        self.shelf = ShelfManager(
            ShelfConfig(failsafe_v=failsafe_v), UnitStore())
        self.driver = Driver(
            self.pair.driver, self.shelf, self.policy,
            lambda s, d, n, w, sd: self.published.append((n, s, d, w, sd)),
            mode_on=lambda: self.mode, window=WindowController(),
            wall_clock=lambda: self.wall)
        self.driver.set_schedule(list(schedule))
        self.now = 0.0
        self._next_tick = 0.0

    def run(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.sim.step(self.now)
            self.driver.on_readable(self.now)
            if self.now >= self._next_tick:
                self._next_tick += 0.1
                self.policy.update_link(53.0, 30.0, self.now)
                self.driver.tick(self.now)
            self.now += 0.01

    @property
    def snap(self):
        return self.shelf.snapshot(self.now)


def test_window_parks_and_releases_with_no_eeprom_writes_after_commissioning():
    r = WindowRig(wall=NOON)
    r.run(15.0)                                   # closed from the start
    assert r.driver.decision.source == "schedule_closed" and r.driver.decision.park
    assert all(u.parked for u in r.units)
    assert r.units[0].eeprom_default_v == pytest.approx(FAILSAFE_V)
    assert r.snap.total_current_a == pytest.approx(0.0, abs=0.2)
    assert r.snap.lifetime_writes == 1              # the one fail-safe write

    r.wall = IN_WINDOW
    r.run(25.0)
    assert r.driver.decision.source == "dvcc"
    assert not any(u.parked for u in r.units)
    assert r.snap.total_current_a > 5.0

    r.wall = IN_WINDOW.replace(hour=8)            # closed again: park only
    r.run(1.0)
    assert r.driver.decision.park and r.shelf.units[r.units[0].serial].parked
    r.run(14.0)
    assert r.units[0].eeprom_default_v == pytest.approx(FAILSAFE_V)
    assert r.snap.lifetime_writes == 1
    assert r.published[-1][3].reason == "schedule_closed"


def test_failsafe_voltage_is_passed_to_shelf_once():
    r = WindowRig(wall=NOON, failsafe_v=50.0)
    r.run(15.0)
    assert r.units[0].eeprom_default_v == pytest.approx(50.0)
    assert r.snap.lifetime_writes == 1


def test_no_failsafe_means_no_eeprom_write():
    r = WindowRig(wall=NOON, failsafe_v=None)
    r.run(15.0)
    assert r.units[0].parked and r.snap.lifetime_writes == 0
    assert r.units[0].eeprom_default_v == pytest.approx(53.5)    # simulator factory default


def test_schedule_unavailable_parks_without_eeprom_write_and_override_beats_it():
    r = WindowRig(wall=IN_WINDOW)
    r.run(15.0)
    writes = r.snap.lifetime_writes
    assert writes == 1 and not r.units[0].parked
    r.driver.set_schedule(None)                      # settings vanish / restart
    r.run(8.0)
    assert r.driver.decision.source == "schedule_unavailable" and r.units[0].parked
    assert r.snap.lifetime_writes == writes
    r.driver.set_override(1)
    r.run(8.0)
    assert r.driver.decision.source == "dvcc" and not r.units[0].parked
    r.driver.set_override(0)
    r.driver.set_schedule([ScheduleSlot(7, 0, 86400)])
    r.run(8.0)
    assert not r.units[0].parked and r.snap.lifetime_writes == writes


def test_clock_invalid_parks_and_override_applies_with_no_special_default_handling():
    r = WindowRig(wall=datetime(1970, 1, 1, 2, 0))
    r.run(15.0)
    assert r.driver.decision.source == "clock_invalid" and r.driver.decision.park
    assert r.units[0].parked
    assert r.units[0].eeprom_default_v == pytest.approx(FAILSAFE_V)  # constant, clock-independent
    r.driver.set_override(1)                                     # force on
    r.run(25.0)
    assert r.driver.decision.source == "dvcc" and not r.units[0].parked
    r.driver.set_override(0)                                     # back to auto: parked again
    r.run(8.0)
    assert r.driver.decision.source == "clock_invalid" and r.units[0].parked
    assert r.snap.lifetime_writes == 1


def test_expired_override_reverts_to_auto():
    r = WindowRig(wall=NOON)
    r.driver.set_override(1, NOON + timedelta(seconds=5))
    r.run(1.0)
    assert r.driver.window_state.reason == "override_on"
    r.wall = NOON + timedelta(seconds=6)
    r.run(1.0)
    assert r.driver.window_state.reason == "schedule_closed"
    assert r.driver.window_state.override_mode == 0


def test_budget_exhausted_still_parks_and_surfaces_on_publisher(monkeypatch):
    monkeypatch.setattr("flatpack2.shelf.LIFETIME_CAP", 1)
    r = WindowRig(wall=NOON)
    r.run(15.0)                                   # the one allowed write
    assert r.snap.lifetime_writes == 1 and r.units[0].parked
    r.run(12.0)
    assert r.published[-1][1].write_blocked
    assert r.units[0].eeprom_default_v == pytest.approx(FAILSAFE_V)
    assert r.snap.lifetime_writes == 1
    r.wall = IN_WINDOW
    r.run(25.0)
    assert not r.units[0].parked                  # open still releases
    r.wall = NOON
    r.run(3.0)
    assert r.units[0].parked                      # close still parks


# --- robustness ---------------------------------------------------

def test_publish_exceptions_do_not_stop_control_ticks(caplog):
    r = WindowRig(wall=IN_WINDOW)
    calls = []

    def boom(snapshot, decision, now, window, soc):
        calls.append(now)
        raise RuntimeError("dbus exploded")

    r.driver.publisher = boom
    r.run(30.0)                                    # must not raise
    assert len(calls) >= 25                        # still attempted every second
    assert r.driver.decision.source == "dvcc" and not r.units[0].parked
    assert r.snap.total_current_a > 1.0            # control loop kept the shelf charging
    failures = [rec for rec in caplog.records if "publish failed" in rec.message]
    assert len(failures) == 1                      # rate-limited: one log per minute
    assert "dbus exploded" in caplog.text


def test_control_core_errors_still_propagate():
    r = WindowRig(wall=NOON)
    r.driver.mode_on = lambda: (_ for _ in ()).throw(RuntimeError("control bug"))
    with pytest.raises(RuntimeError, match="control bug"):
        r.driver.tick(1.0)


class DeferredExecutor:
    """Collects work; the test runs it 'on the worker' and hands back the result."""

    def __init__(self):
        self.jobs = []

    def __call__(self, work, done):
        self.jobs.append((work, done))

    def run_all(self):
        jobs, self.jobs = self.jobs, []
        for work, done in jobs:
            done(work())


def test_link_recovery_runs_off_the_mainloop_and_hands_back():
    sup = FakeSupervisor()
    ex = DeferredExecutor()
    down = []
    rig = Rig(supervisor=sup)
    rig.driver.executor = ex
    rig.driver.on_link_down = lambda: down.append(rig.now)
    rig.run(2.0)
    sup.up = False
    rig.run(0.3)
    assert not rig.driver.link_ok and len(down) == 1
    assert sup.recovers == 0 and len(ex.jobs) == 1       # queued, nothing blocking ran
    rig.run(6.0)                                         # still one job: no pile-up
    assert len(ex.jobs) == 1 and sup.recovers == 0 and not rig.driver.link_ok
    ex.run_all()                                         # worker finishes; result handed back
    assert sup.recovers == 1 and rig.driver.link_ok and rig.reopened == 1
    assert len(down) == 1


def test_failed_prepare_does_not_reopen_and_retries_later():
    sup = FakeSupervisor()
    sup.recover_ok = False
    ex = DeferredExecutor()
    rig = Rig(supervisor=sup)
    rig.driver.executor = ex
    rig.run(1.0)
    sup.up = False
    rig.run(0.3)
    ex.run_all()
    assert not rig.driver.link_ok and rig.reopened == 0
    rig.run(5.5)                                         # next attempt after RECOVER_INTERVAL_S
    assert len(ex.jobs) == 1
    sup.recover_ok = True
    ex.run_all()
    assert rig.driver.link_ok and rig.reopened == 1


def test_run_inline_executor_turns_worker_errors_into_failure():
    from flatpack2.driver import run_inline
    got = []
    run_inline(lambda: (_ for _ in ()).throw(OSError("ip hung")), got.append)
    assert got == [False]
    run_inline(lambda: True, got.append)
    assert got == [False, True]


def test_park_transitions_are_logged_once_with_the_reason(caplog):
    caplog.set_level("INFO")
    rig = Rig()
    rig.run(5.0)
    rig.driver.window.set_override(2)            # park
    rig.run(5.0)
    rig.driver.window.set_override(1)            # open again
    rig.run(5.0)
    msgs = [r.getMessage() for r in caplog.records
            if r.getMessage().startswith(("parked", "released"))]
    assert len(msgs) == 3 and msgs[0].startswith("released") and msgs[1].startswith("parked")
    assert msgs[2].startswith("released") and "dvcc" in msgs[2]


def test_no_recovery_is_reported_while_the_link_stays_down(caplog):
    caplog.set_level("INFO")
    sup = FakeSupervisor()
    rig = Rig(supervisor=sup)
    rig.run(3.0)
    sup.up = False
    sup.recover_ok = True               # ``ip`` succeeds, yet the interface stays down
    sup.prepare = lambda now: (setattr(sup, "recovers", sup.recovers + 1) or True)
    rig.run(30.0)                       # six recovery attempts
    assert sup.recovers >= 5
    assert sup.reopens == 0 and rig.reopened == 0 and not rig.driver.link_ok
    assert "healthy again" not in caplog.text
    assert caplog.text.count("CAN link lost") == 1      # reported once, no flapping
    sup.up = True                                        # the interface comes back
    rig.run(6.0)
    assert rig.driver.link_ok and sup.reopens == 1 and rig.reopened == 1
    assert caplog.text.count("CAN link healthy again") == 1


def test_startup_recover_needs_the_link_up():
    sup = FakeSupervisor()
    sup.up = False
    sup.prepare = lambda now: True
    assert LinkSupervisor.recover(sup, 0.0) is False and sup.reopens == 0
    sup.up = True
    assert LinkSupervisor.recover(sup, 0.0) is True


def test_repeated_link_loss_is_summarised_not_repeated(caplog):
    import logging

    from flatpack2.guard import RepeatedCondition
    now = [0.0]
    cond = RepeatedCondition(logging.getLogger("t"), 600.0, lambda: now[0], lambda: 0.0)
    with caplog.at_level("INFO", logger="t"):
        for i in range(21):                 # a bus-off cycle every 30 s for 10 min
            now[0] = i * 30.0
            cond.occurred("bus-off")
        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 2 and errors[0].getMessage() == "bus-off"
        assert "still bus-off (21 occurrences since" in errors[1].getMessage()
        cond.cleared("healthy")
        cond.cleared("healthy")             # only once
        assert [r.getMessage() for r in caplog.records if r.levelname == "INFO"] == ["healthy"]
        cond.occurred("bus-off")            # re-armed: logged again at ERROR
        assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 3


# --- SOC directive ------------------------------------------------

class RecordingSoc:
    """Stands in for SocController: records its arguments, returns a fixed directive."""

    def __init__(self, directive):
        self.directive = directive
        self.calls = []

    def evaluate(self, now, window, inputs, settings, cap):
        self.calls.append((window, inputs, settings, cap))
        return self.directive


def soc_rig(directive):
    from flatpack2.soc import SocInputs, SocSettings
    r = WindowRig(wall=NOON)
    r.soc = RecordingSoc(directive)
    r.settings = SocSettings(scheduled_mode=1)
    r.driver.soc = r.soc
    r.driver.soc_inputs = lambda: SocInputs(soc=50.0, battery_current_a=1.0)
    r.driver.soc_settings = lambda: r.settings
    return r


def test_feature_off_publishes_no_directive():
    r = WindowRig(wall=IN_WINDOW)
    r.run(5.0)
    assert r.driver.soc_directive is None
    assert all(p[4] is None for p in r.published)


def test_soc_directive_flows_to_decision_and_publisher():
    from flatpack2.soc import SocDirective
    d = SocDirective("charge", 2, "below_target")
    r = soc_rig(d)                                 # window closed (NOON)
    r.run(15.0)
    assert r.driver.soc_directive is d
    assert r.driver.decision.source == "dvcc" and not r.units[0].parked
    assert r.published[-1][4] is d
    window, inputs, settings, cap = r.soc.calls[-1]
    assert window is r.driver.window_state and settings is r.settings
    assert cap == 30.0                             # the DVCC current the rig writes


def test_soc_park_directive_parks_an_open_window():
    from flatpack2.soc import SocDirective
    r = soc_rig(SocDirective("park", 1, "target_reached"))
    r.wall = IN_WINDOW
    r.run(15.0)
    assert r.driver.decision.source == "target_reached" and r.driver.decision.park


def test_eltek_current_is_filled_from_the_shelf():
    from flatpack2.soc import SocDirective
    r = soc_rig(SocDirective("charge", 2, "below_target"))
    r.run(20.0)
    inputs = r.soc.calls[-1][1]
    assert inputs.soc == 50.0 and inputs.battery_current_a == 1.0   # the rest passes through
    assert inputs.eltek_current_a == pytest.approx(r.snap.total_current_a)
    assert inputs.eltek_current_a > 1.0
