"""SOC-aware control end to end: real Driver + SocController + ControlPolicy +
ShelfManager + simulated shelf and DC bus (battery, load, PV, Quattro).

Everything runs on injected clocks. The battery is small (5 Ah) so a few minutes
of simulated time move the SOC by many percent. The window is a daily slot at
01:00; "closed" is an empty schedule. Steps are 0.1 s while the units are
discovered and 0.25 s afterwards (keepalives are 3.5 s, the park timeout 5 s).
"""
import dataclasses
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2"))

from flatpack2 import soc as s
from flatpack2.control import ControlPolicy, Limits
from flatpack2.driver import Driver
from flatpack2.shelf import ShelfConfig, ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.soc import SocController, SocSettings
from flatpack2.store import UnitStore
from flatpack2.transport import LoopbackPair
from flatpack2.window import ScheduleSlot, WindowController

WALL_START = datetime(2026, 12, 18, 1, 0)       # the slot opens at 01:00
OPEN_S = 3600
MAX_A = 25.0                                    # config clamp, below DVCC's 30 A
DVCC_A = 30.0
SETTLE_S = 120.0                                # discovery, login, walk-in


class SocRig:
    def __init__(self, soc=0.5, load_a=0.0, min_soc=10.0, target=80, duration_s=6 * 3600,
                 settings=None, soc_on=True, closed=False, capacity_ah=5.0):
        self.pair = LoopbackPair()
        self.battery = BatteryModel(ocv=51.0, r_int=0.01, load_a=load_a,
                                    capacity_ah=capacity_ah, soc=soc, min_soc=min_soc)
        self.sim = SimulatedShelf(self.pair.simulator, make_units(2), self.battery)
        self.policy = ControlPolicy(Limits(max_current_a=MAX_A))
        self.settings = settings or SocSettings()
        self.soc_inputs = self.battery.inputs
        self.wall = WALL_START
        kwargs = {}
        if soc_on:
            kwargs = dict(soc=SocController(MAX_A), soc_inputs=lambda: self.soc_inputs(),
                          soc_settings=lambda: self.settings)
        self.driver = Driver(
            self.pair.driver, ShelfManager(ShelfConfig(failsafe_v=43.7), UnitStore()),
            self.policy, lambda *a: None, window=WindowController(),
            wall_clock=lambda: self.wall, **kwargs)
        self.driver.set_schedule([] if closed else
                                 [ScheduleSlot(7, OPEN_S, duration_s, soc=target)])
        self.dvcc = (53.0, DVCC_A)
        self.now = 0.0
        self.max_cmd_a = 0.0
        self.max_bus_a = 0.0
        self.battery.capacity_ah = None        # the SOC holds still while units log in
        self.run(SETTLE_S)
        self.battery.capacity_ah = capacity_ah

    def run(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            dt = 0.1 if self.now < SETTLE_S else 0.25
            self.sim.step(self.now)
            self.driver.on_readable(self.now)
            self.policy.update_link(self.dvcc[0], self.dvcc[1], self.now)
            self.driver.tick(self.now)
            if self.now >= SETTLE_S:       # before that the units run at factory defaults
                self.max_cmd_a = max(self.max_cmd_a, self.driver.decision.current_a)
                self.max_bus_a = max(self.max_bus_a, self.battery.rectifier_a)
            self.now += dt
            self.wall += timedelta(seconds=dt)

    def run_until(self, predicate, limit_s=900.0):
        end = self.now + limit_s
        while not predicate() and self.now < end:
            self.run(1.0)
        assert predicate(), "condition not reached"

    def average(self, attr, seconds=30.0):
        """Mean of a battery attribute over the next ``seconds``."""
        n, total, end = 0, 0.0, self.now + seconds
        while self.now < end - 1e-9:
            self.run(1.0)
            total += getattr(self.battery, attr)
            n += 1
        return total / n

    @property
    def soc_pct(self):
        return self.battery.soc * 100.0

    @property
    def directive(self):
        return self.driver.soc_directive

    @property
    def parked(self):
        return self.driver.decision.park

    def close(self):
        self.pair.close()


@pytest.fixture
def make_rig():
    rigs = []

    def factory(**kw):
        r = SocRig(**kw)
        rigs.append(r)
        return r

    yield factory
    for r in rigs:
        r.close()


def assert_dvcc_respected(rig):
    cap = min(DVCC_A, MAX_A)
    assert rig.max_cmd_a <= cap + 1e-6                   # what is commanded
    assert rig.max_bus_a <= cap + 0.2                    # what the simulated units deliver


# ---- scheduled window ---------------------------------------------------------

def test_stop_mode_charges_to_target_then_parks(make_rig):
    rig = make_rig(soc=0.70, target=80)
    assert rig.directive.state == s.STATE_SCHEDULED_CHARGING
    assert rig.battery.rectifier_a > 10.0 and not rig.parked
    rig.run_until(lambda: rig.parked)
    assert rig.directive.state == s.STATE_PARKED
    assert rig.directive.reason == s.REASON_TARGET_REACHED
    assert 80.0 <= rig.soc_pct < 82.0
    rig.run(60.0)
    assert rig.parked and rig.battery.rectifier_a == pytest.approx(0.0, abs=0.1)
    assert_dvcc_respected(rig)


def test_stop_mode_resumes_below_target_minus_hysteresis(make_rig):
    rig = make_rig(soc=0.80, target=80, load_a=20.0)     # at target: parked, load drains
    rig.run_until(lambda: rig.directive.state == s.STATE_PARKED)
    rig.run_until(lambda: rig.directive.state == s.STATE_SCHEDULED_CHARGING)
    assert rig.soc_pct <= 75.0 + 0.5                     # default 5 % hysteresis


def test_maintain_holds_net_zero_against_a_dc_load(make_rig):
    rig = make_rig(soc=0.795, target=80, load_a=10.0,
                   settings=SocSettings(scheduled_mode=s.MODE_MAINTAIN))
    rig.run_until(lambda: rig.directive.state == s.STATE_MAX_SOC_MAINTENANCE)
    rig.run(240.0)                                       # let the regulator settle
    assert rig.average("rectifier_a", 60.0) == pytest.approx(10.0, abs=1.0)
    assert abs(rig.battery.battery_a) < 1.5
    assert not rig.parked
    assert_dvcc_respected(rig)


def test_maintain_covers_an_inverter_draw(make_rig):
    # The inverter draws 10 A from the bus on top of the 10 A DC load: holding
    # battery current at zero means the rectifiers supply both.
    rig = make_rig(soc=0.795, target=80, load_a=10.0, capacity_ah=50.0,   # rides out the draw
                   settings=SocSettings(scheduled_mode=s.MODE_MAINTAIN))
    rig.run_until(lambda: rig.directive.state == s.STATE_MAX_SOC_MAINTENANCE)
    rig.battery.vebus_a = -10.0
    rig.run(300.0)
    assert rig.average("rectifier_a", 60.0) == pytest.approx(20.0, abs=1.5)
    assert rig.directive.net_current_a == pytest.approx(0.0, abs=1.5)
    assert_dvcc_respected(rig)


def test_maintain_parks_when_pv_covers_the_load_and_resumes_after(make_rig):
    rig = make_rig(soc=0.795, target=80, load_a=10.0,
                   settings=SocSettings(scheduled_mode=s.MODE_MAINTAIN))
    rig.run_until(lambda: rig.directive.state == s.STATE_MAX_SOC_MAINTENANCE)
    rig.run(120.0)
    rig.battery.pv_a = 15.0                              # PV now covers the load
    rig.run_until(lambda: rig.directive.reason == s.REASON_MAINTAIN_IDLE)
    assert rig.parked
    rig.run(30.0)
    assert rig.battery.rectifier_a == pytest.approx(0.0, abs=0.1)
    assert rig.battery.battery_a > 4.0                   # the PV surplus charges the battery
    rig.battery.pv_a = 0.0                               # cloud: the battery now discharges
    rig.run_until(lambda: rig.directive.reason == s.REASON_MAINTAIN_DC_LOADS)
    assert not rig.parked
    rig.run(240.0)
    assert rig.average("rectifier_a", 60.0) == pytest.approx(10.0, abs=1.5)
    assert_dvcc_respected(rig)


def test_full_target_keeps_charging_until_the_window_ends(make_rig):
    rig = make_rig(soc=0.95, target=100, duration_s=300,
                   settings=SocSettings(scheduled_mode=s.MODE_MAINTAIN))
    rig.run_until(lambda: rig.soc_pct >= 100.0)
    rig.run(60.0)                                        # full, but never parked
    assert rig.directive.state == s.STATE_MAINTENANCE_CHARGING
    assert not rig.parked and rig.battery.rectifier_a > 10.0
    rig.run_until(lambda: rig.parked)                    # the window ends
    assert rig.directive.state == s.STATE_PARKED
    assert rig.directive.reason == "schedule_closed"
    assert rig.wall >= WALL_START + timedelta(seconds=300)


# ---- minimum SOC ----------------------------------------------------------------

def test_min_soc_recovery_then_stop_parks(make_rig):
    rig = make_rig(soc=0.10, min_soc=20.0, closed=True, load_a=20.0)
    assert rig.directive.state == s.STATE_MIN_SOC_RECOVERY and not rig.parked
    rig.run_until(lambda: rig.directive.state == s.STATE_PARKED)
    assert rig.directive.reason == s.REASON_MIN_SOC_RESTORED
    assert rig.soc_pct > 19.0                            # restored at 20 %, then drained a little
    assert rig.battery.rectifier_a == pytest.approx(0.0, abs=0.1)
    # The load keeps draining: recovery starts again below min - hysteresis (3 %).
    rig.run_until(lambda: rig.directive.state == s.STATE_MIN_SOC_RECOVERY)
    assert rig.soc_pct <= 17.0 + 0.5
    assert_dvcc_respected(rig)


def test_min_soc_recovery_then_maintain_holds_the_load(make_rig):
    rig = make_rig(soc=0.10, min_soc=20.0, closed=True, load_a=10.0,
                   settings=SocSettings(min_soc_mode=s.MODE_MAINTAIN))
    assert rig.directive.state == s.STATE_MIN_SOC_RECOVERY
    rig.run_until(lambda: rig.directive.state == s.STATE_MIN_SOC_MAINTENANCE)
    rig.run(240.0)
    assert rig.average("rectifier_a", 60.0) == pytest.approx(10.0, abs=1.0)
    assert 19.0 < rig.soc_pct < 23.0 and not rig.parked
    assert_dvcc_respected(rig)


def test_a_scheduled_window_ends_min_soc_recovery(make_rig):
    rig = make_rig(soc=0.10, min_soc=20.0, closed=True)
    assert rig.directive.state == s.STATE_MIN_SOC_RECOVERY
    rig.driver.set_schedule([ScheduleSlot(7, OPEN_S, 6 * 3600, soc=60)])
    rig.run(5.0)
    assert rig.directive.state == s.STATE_SCHEDULED_CHARGING


# ---- fail-safe, feature off, DVCC -------------------------------------------------

@pytest.mark.parametrize("bad", [None, float("nan"), 120.0])
def test_invalid_soc_falls_back_to_the_legacy_window(make_rig, bad):
    rig = make_rig(soc=0.95, target=80)                  # above target: would park
    assert rig.directive.state == s.STATE_PARKED
    rig.soc_inputs = lambda: dataclasses.replace(rig.battery.inputs(), soc=bad)
    rig.run(10.0)
    assert rig.directive.state == s.STATE_FAIL_SAFE
    assert rig.directive.reason == s.REASON_SOC_INVALID
    assert not rig.parked and rig.battery.rectifier_a > 10.0     # window open: charges
    rig.driver.set_schedule([])
    rig.run(15.0)
    assert rig.directive.state == s.STATE_FAIL_SAFE and rig.parked      # window closed: parks


def test_invalid_battery_current_still_charges_the_window(make_rig):
    rig = make_rig(soc=0.5, target=80)
    rig.soc_inputs = lambda: dataclasses.replace(rig.battery.inputs(), battery_current_a=None)
    rig.run(30.0)
    assert rig.directive.state == s.STATE_SCHEDULED_CHARGING and not rig.parked


def test_invalid_battery_current_maintain_behaves_as_stop(make_rig):
    rig = make_rig(soc=0.82, target=80, settings=SocSettings(scheduled_mode=1))
    rig.soc_inputs = lambda: dataclasses.replace(rig.battery.inputs(), battery_current_a=None)
    rig.run(10.0)
    assert rig.directive.reason == s.REASON_CURRENT_INVALID and rig.parked    # at target


def test_frozen_battery_current_cannot_push_the_soc_above_the_band(make_rig):
    rig = make_rig(soc=0.80, target=80, settings=SocSettings(scheduled_mode=s.MODE_MAINTAIN))
    rig.run_until(lambda: rig.directive.state == s.STATE_MAX_SOC_MAINTENANCE)
    rig.soc_inputs = lambda: dataclasses.replace(rig.battery.inputs(), battery_current_a=-10.0)
    peak = 0.0
    for _ in range(60):                                  # the real load is gone, the reading is not
        rig.run(5.0)
        peak = max(peak, rig.soc_pct)
    assert rig.max_cmd_a > 5.0                           # the regulator did ramp up
    assert peak < 85.0 + 0.5                             # target + the 5 % band
    assert rig.directive.reason == s.REASON_SOC_ABOVE_BAND and rig.parked


def test_soc_lost_during_min_soc_maintenance_parks(make_rig):
    rig = make_rig(soc=0.21, min_soc=20.0, closed=True, load_a=5.0,
                   settings=SocSettings(min_soc_mode=s.MODE_MAINTAIN))
    rig.run_until(lambda: rig.directive.state == s.STATE_MIN_SOC_MAINTENANCE)
    rig.soc_inputs = lambda: dataclasses.replace(rig.battery.inputs(), soc=None)
    rig.run(15.0)
    assert rig.directive.state == s.STATE_FAIL_SAFE and rig.parked


def test_soc_lost_mid_partial_window_keeps_charging(make_rig):
    rig = make_rig(soc=0.50, target=80)
    rig.soc_inputs = lambda: dataclasses.replace(rig.battery.inputs(), soc=None)
    rig.run(30.0)
    assert rig.directive.state == s.STATE_FAIL_SAFE
    assert not rig.parked and rig.battery.rectifier_a > 10.0


def test_keep_charged_charges_with_the_window_closed(make_rig):
    rig = make_rig(soc=0.5, closed=True)
    rig.soc_inputs = lambda: dataclasses.replace(rig.battery.inputs(), keep_charged=True)
    rig.run(30.0)
    assert rig.directive.reason == s.REASON_KEEP_CHARGED and not rig.parked
    assert rig.battery.rectifier_a > 1.0
    assert rig.max_cmd_a <= DVCC_A


def test_feature_off_charges_the_whole_window_regardless_of_soc(make_rig):
    rig = make_rig(soc=0.95, target=80, soc_on=False)
    assert rig.directive is None
    rig.run(120.0)
    assert not rig.parked and rig.battery.rectifier_a > 10.0
    assert rig.driver.decision.source == "dvcc"
    assert_dvcc_respected(rig)


def test_feature_off_closed_window_parks_regardless_of_min_soc(make_rig):
    rig = make_rig(soc=0.05, min_soc=20.0, closed=True, soc_on=False)
    rig.run(30.0)
    assert rig.directive is None and rig.parked
    assert rig.battery.rectifier_a == pytest.approx(0.0, abs=0.1)


def test_never_commands_more_than_dvcc_or_config_allow(make_rig):
    rig = make_rig(soc=0.50, target=100, load_a=10.0)
    rig.run(30.0)
    assert rig.max_cmd_a == pytest.approx(MAX_A)         # config clamp, DVCC offers 30 A
    rig.dvcc = (53.0, 12.0)                              # the BMS asks for less
    rig.run(20.0)
    assert rig.driver.decision.current_a == pytest.approx(12.0)
    assert rig.battery.rectifier_a <= 12.0 + 0.2
    rig.settings = SocSettings(scheduled_mode=s.MODE_MAINTAIN)
    rig.driver.set_schedule([ScheduleSlot(7, OPEN_S, 6 * 3600, soc=40)])   # now above target
    rig.battery.load_a = 20.0                            # wants more than DVCC allows
    rig.run(240.0)
    assert rig.directive.state == s.STATE_MAX_SOC_MAINTENANCE
    assert rig.driver.decision.current_a <= 12.0 + 1e-6
    assert rig.battery.rectifier_a <= 12.0 + 0.2
    rig.dvcc = (53.0, 0.0)                               # BMS full: nothing allowed
    rig.run(30.0)
    assert rig.driver.decision.current_a == pytest.approx(0.0)
    assert rig.battery.rectifier_a <= 0.3
