"""24 h end-to-end: Driver + ControlPolicy + WindowController + simulator + fake wall clock.

The wall clock follows simulated time. Steps are fine (0.1 s, like the mainloop)
for a minute around each window boundary and coarse (2 s) in between, so a
whole day runs in a few seconds. Park keepalives (3.5 s) and logins (5 s) stay
well inside the simulator's 5 s park / 15 s login timeouts at 2 s steps.
"""
from datetime import datetime, timedelta

import pytest
from flatpack2.control import ControlPolicy, Limits
from flatpack2.driver import Driver
from flatpack2.shelf import ShelfConfig, ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.store import UnitStore
from flatpack2.transport import LoopbackPair
from flatpack2.window import ScheduleSlot, WindowController

START = datetime(2026, 12, 17, 20, 0)          # evening, window closed
OPEN_H, CLOSE_H = 1, 7                         # 01:00 .. 07:00 daily
FINE_S, COARSE_S = 0.1, 2.0
FINE_AROUND_S = 90.0
STARTUP_GRACE_S = 60.0


class DayRig:
    def __init__(self, n_units=2, failsafe_v=43.7, start=START, dvcc=(53.0, 30.0),
                 park_on_zero=False):
        self.pair = LoopbackPair()
        self.units = make_units(n_units)
        self.battery = BatteryModel(ocv=51.0, r_int=0.01)
        self.sim = SimulatedShelf(self.pair.simulator, self.units, self.battery)
        self.policy = ControlPolicy(Limits(park_on_zero_current=park_on_zero))
        self.shelf = ShelfManager(ShelfConfig(failsafe_v=failsafe_v), UnitStore())
        self.driver = Driver(
            self.pair.driver, self.shelf, self.policy, lambda *a: None,
            window=WindowController(), wall_clock=lambda: self.wall)
        self.driver.set_schedule([ScheduleSlot(7, OPEN_H * 3600, (CLOSE_H - OPEN_H) * 3600)])
        self.now = 0.0
        self.wall = start
        self.dvcc = dvcc                 # (V, A) rewritten every tick, or None: DVCC silent
        self.sources = []                # decision source at every tick
        self.driver_running = True
        self.charging_seen = []          # (wall, total current) samples while charging
        self.violations = []

    def _near_boundary(self):
        day = self.wall.replace(hour=0, minute=0, second=0, microsecond=0)
        for h in (OPEN_H, CLOSE_H):
            for d in (-1, 0, 1):
                b = day + timedelta(days=d, hours=h)
                if 0 <= (self.wall - b).total_seconds() < FINE_AROUND_S:
                    return True
        return False

    def run_until(self, wall_target):
        while self.wall < wall_target:
            dt = FINE_S if (self._near_boundary() or not self.driver_running) else COARSE_S
            if self.driver_running and self.now < 120.0:
                dt = FINE_S                    # discovery and login at start
            self.sim.step(self.now)
            if self.driver_running:
                self.driver.on_readable(self.now)
                if self.dvcc is not None:
                    self.policy.update_link(self.dvcc[0], self.dvcc[1], self.now)
                self.driver.tick(self.now)
                self.sources.append(self.driver.decision.source)
            else:
                self.pair.driver.recv_all()
            self._check()
            self.now += dt
            self.wall += timedelta(seconds=dt)

    def _check(self):
        cur = self.battery.rectifier_a
        if self.now < STARTUP_GRACE_S:
            return        # units boot at their factory default until the driver finds them
        if cur > 0.5:
            day = self.wall.replace(hour=0, minute=0, second=0, microsecond=0)
            open_at = day + timedelta(hours=OPEN_H)
            close_at = day + timedelta(hours=CLOSE_H, seconds=5)   # park latency
            if not (open_at <= self.wall < close_at):
                self.violations.append((self.wall, cur))
            else:
                self.charging_seen.append(cur)


@pytest.fixture
def rig():
    r = DayRig()
    yield r
    r.pair.close()


@pytest.fixture
def charge_rig():
    r = DayRig(failsafe_v=52.0)
    yield r
    r.pair.close()


def test_daily_window_cycle_makes_no_eeprom_writes(rig):
    rig.run_until(START + timedelta(minutes=5))        # startup: closed, fail-safe written
    assert all(u.parked for u in rig.units)
    assert all(u.eeprom_default_v == pytest.approx(43.7) for u in rig.units)
    base = rig.shelf.snapshot(rig.now).lifetime_writes
    assert base == 1                                   # the commissioning write

    rig.run_until(datetime(2026, 12, 18, 3, 0))        # inside the window
    snap = rig.shelf.snapshot(rig.now)
    assert not any(u.parked for u in rig.units)
    assert snap.total_current_a > 10.0 and snap.lifetime_writes == base

    rig.run_until(START + timedelta(days=3))           # three more full daily cycles
    snap = rig.shelf.snapshot(rig.now)
    assert snap.lifetime_writes == base                  # ZERO writes across the window cycles
    assert not snap.write_blocked
    assert not rig.violations, rig.violations[:3]
    assert rig.charging_seen and max(rig.charging_seen) > 10.0
    assert all(u.parked for u in rig.units)
    assert all(u.eeprom_default_v == pytest.approx(43.7) for u in rig.units)


def test_driver_stopped_outside_window_settles_at_failsafe_off(rig):
    rig.run_until(START + timedelta(hours=1))
    rig.driver_running = False
    rig.run_until(rig.wall + timedelta(seconds=40))    # keepalive lapses, logins expire
    for u in rig.units:
        assert not u.logged_in
        assert u.target_v == pytest.approx(43.7)
    assert rig.battery.rectifier_a == pytest.approx(0.0, abs=0.1)


def test_driver_stopped_outside_window_settles_at_failsafe_charge(charge_rig):
    rig = charge_rig
    rig.run_until(START + timedelta(hours=1))
    assert all(u.eeprom_default_v == pytest.approx(52.0) for u in rig.units)
    rig.driver_running = False
    rig.run_until(rig.wall + timedelta(seconds=40))
    for u in rig.units:
        assert not u.logged_in
        assert u.target_v == pytest.approx(52.0)


IN_WINDOW_START = datetime(2026, 12, 18, 2, 0)        # inside 01:00 .. 07:00


def _charging(rig):
    return rig.battery.rectifier_a > 5.0


def test_schedule_unavailable_mid_window_parks_and_an_override_unparks_it():
    rig = DayRig(start=IN_WINDOW_START)
    rig.run_until(IN_WINDOW_START + timedelta(minutes=3))
    assert _charging(rig) and not any(u.parked for u in rig.units)
    writes = rig.shelf.snapshot(rig.now).lifetime_writes

    rig.driver.set_schedule(None)                  # localsettings restarted / unreadable
    rig.run_until(rig.wall + timedelta(seconds=15))
    assert rig.driver.decision.source == "schedule_unavailable" and rig.driver.decision.park
    assert all(u.parked for u in rig.units) and not _charging(rig)

    rig.driver.set_override(1)                     # force on beats the unknown schedule
    rig.run_until(rig.wall + timedelta(seconds=20))
    assert rig.driver.decision.source == "dvcc" and _charging(rig)
    assert not any(u.parked for u in rig.units)

    rig.driver.set_override(0)                     # back to auto: still unknown, parks again
    rig.run_until(rig.wall + timedelta(seconds=15))
    assert rig.driver.decision.source == "schedule_unavailable" and not _charging(rig)

    rig.driver.set_schedule([ScheduleSlot(7, OPEN_H * 3600, (CLOSE_H - OPEN_H) * 3600)])
    rig.run_until(rig.wall + timedelta(seconds=20))     # schedule is back: open window
    assert _charging(rig) and rig.driver.decision.source == "dvcc"
    assert rig.shelf.snapshot(rig.now).lifetime_writes == writes      # never an EEPROM write
    rig.pair.close()


def test_override_off_and_no_schedule_default_park_inside_open_hours():
    rig = DayRig(start=IN_WINDOW_START)
    rig.driver.set_schedule([])                    # read fine, nothing enabled: default 'off'
    rig.run_until(IN_WINDOW_START + timedelta(seconds=30))
    assert rig.driver.decision.source == "no_schedule" and not _charging(rig)
    rig.driver.set_override(1)
    rig.run_until(rig.wall + timedelta(seconds=20))
    assert _charging(rig)
    rig.pair.close()


def test_no_dvcc_parks_until_the_link_comes_up():
    rig = DayRig(start=IN_WINDOW_START, dvcc=None)      # window open, DVCC silent
    rig.run_until(IN_WINDOW_START + timedelta(seconds=40))
    assert rig.driver.decision.source == "startup" and rig.driver.decision.park
    assert all(u.parked for u in rig.units)
    assert not _charging(rig)
    rig.run_until(IN_WINDOW_START + timedelta(seconds=70))    # grace over: the fault shows
    assert rig.driver.decision.source == "dvcc_lost" and rig.driver.decision.error_code != 0
    rig.dvcc = (53.0, 30.0)                              # the BMS link comes up
    rig.run_until(rig.wall + timedelta(seconds=20))
    assert rig.driver.decision.source == "dvcc" and _charging(rig)
    assert not any(u.parked for u in rig.units)
    rig.pair.close()


def test_bms_limit_of_zero_keeps_the_rectifiers_in_regulation_by_default():
    rig = DayRig(start=IN_WINDOW_START, dvcc=(53.0, 30.0))
    rig.run_until(IN_WINDOW_START + timedelta(seconds=30))
    rig.dvcc = (53.0, 0.0)                               # Pylontech: full / balancing
    rig.run_until(rig.wall + timedelta(minutes=3))
    assert rig.driver.decision.source == "dvcc" and not rig.driver.decision.park
    assert not any(u.parked for u in rig.units)
    assert all(u.limit_a == pytest.approx(0.1) and u.target_v == pytest.approx(53.0)
               for u in rig.units)                       # the protocol's 0.1 A floor
    rig.dvcc = (53.0, 20.0)
    rig.run_until(rig.wall + timedelta(seconds=15))
    assert _charging(rig)
    rig.pair.close()


def test_zero_current_hysteresis_does_not_flap_end_to_end():
    rig = DayRig(start=IN_WINDOW_START, dvcc=(53.0, 30.0), park_on_zero=True)
    rig.run_until(IN_WINDOW_START + timedelta(seconds=30))
    assert _charging(rig)
    start = len(rig.sources)
    rig.dvcc = (53.0, 0.3)                               # BMS asks for ~nothing
    rig.run_until(rig.wall + timedelta(seconds=25))
    assert rig.driver.decision.source == "zero_current" and not _charging(rig)
    for i in range(60):                                  # 60 s of 0.4 A / 0.9 A jitter
        rig.dvcc = (53.0, 0.4 if i % 2 == 0 else 0.9)
        rig.run_until(rig.wall + timedelta(seconds=1))
        assert rig.driver.decision.source == "zero_current"
    rig.dvcc = (53.0, 20.0)
    rig.run_until(rig.wall + timedelta(seconds=15))
    assert rig.driver.decision.source == "dvcc" and _charging(rig)
    seq = rig.sources[start:]
    changes = sum(1 for a, b in zip(seq, seq[1:]) if a != b)
    assert changes == 2, changes                         # dvcc -> zero_current -> dvcc, once each
    rig.pair.close()
