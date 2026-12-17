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
from flatpack2.shelf import IdStore, ShelfConfig, ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.transport import LoopbackPair
from flatpack2.window import ScheduleSlot, WindowConfig, WindowController

START = datetime(2026, 12, 17, 20, 0)          # evening, window closed
OPEN_H, CLOSE_H = 1, 7                         # 01:00 .. 07:00 daily
FINE_S, COARSE_S = 0.1, 2.0
FINE_AROUND_S = 90.0
STARTUP_GRACE_S = 60.0


class DayRig:
    def __init__(self, n_units=2, failsafe_v=43.5):
        self.pair = LoopbackPair()
        self.units = make_units(n_units)
        self.battery = BatteryModel(ocv=51.0, r_int=0.01)
        self.sim = SimulatedShelf(self.pair.simulator, self.units, self.battery)
        self.policy = ControlPolicy(Limits())
        self.shelf = ShelfManager(ShelfConfig(), IdStore.in_memory(),
                                  wall_clock=lambda: self.wall.timestamp())
        self.driver = Driver(
            self.pair.driver, self.shelf, self.policy, lambda *a: None,
            window=WindowController(WindowConfig()), wall_clock=lambda: self.wall,
            failsafe_v=failsafe_v)
        self.driver.set_schedule([ScheduleSlot(7, OPEN_H * 3600, (CLOSE_H - OPEN_H) * 3600)])
        self.now = 0.0
        self.wall = START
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
                self.policy.update_link(53.0, 30.0, self.now)
                self.driver.tick(self.now)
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
    assert all(u.eeprom_default_v == pytest.approx(43.5) for u in rig.units)
    base = rig.shelf.snapshot(rig.now).eeprom_writes
    assert base == 1                                   # the commissioning write

    rig.run_until(datetime(2026, 12, 18, 3, 0))        # inside the window
    snap = rig.shelf.snapshot(rig.now)
    assert not any(u.parked for u in rig.units)
    assert snap.total_current_a > 10.0 and snap.eeprom_writes == base

    rig.run_until(START + timedelta(days=3))           # three more full daily cycles
    snap = rig.shelf.snapshot(rig.now)
    assert snap.eeprom_writes == base                  # ZERO writes across the window cycles
    assert not snap.eeprom_budget_exceeded
    assert not rig.violations, rig.violations[:3]
    assert rig.charging_seen and max(rig.charging_seen) > 10.0
    assert all(u.parked for u in rig.units)
    assert all(u.eeprom_default_v == pytest.approx(43.5) for u in rig.units)


def test_driver_stopped_outside_window_settles_at_failsafe_off(rig):
    rig.run_until(START + timedelta(hours=1))
    rig.driver_running = False
    rig.run_until(rig.wall + timedelta(seconds=40))    # keepalive lapses, logins expire
    for u in rig.units:
        assert not u.logged_in
        assert u.target_v == pytest.approx(43.5)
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
