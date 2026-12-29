"""The charge schedule source end to end: real Driver + SocController +
ScheduleRouter + ControlPolicy + ShelfManager + simulated shelf and DC bus.

Same rig style as test_e2e_soc.py (injected clocks, a 5 Ah battery so minutes move
the SOC by many percent). The ESS side is a plain list of slots, an ESS minimum SOC
(the battery model's ``min_soc``), a "keep charged" flag and an ESS presence flag;
the internal side is a ScheduleSettings. By default the ESS side says "charge
everything, keep the battery at 90 %" and the internal side says something else, so a
leak from one source into the other shows.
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
from flatpack2.schedule import (
    ACTIVE_DETECTING,
    ACTIVE_ESS,
    ACTIVE_INTERNAL,
    ESS_ABSENT_HOLD_S,
    SOURCE_AUTO,
    SOURCE_ESS,
    SOURCE_INTERNAL,
    ScheduleRouter,
    ScheduleSettings,
)
from flatpack2.shelf import ShelfConfig, ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.soc import SocController, SocSettings
from flatpack2.store import UnitStore
from flatpack2.transport import LoopbackPair
from flatpack2.window import (
    OVERRIDE_OFF,
    OVERRIDE_ON,
    REASON_SCHEDULE_CLOSED,
    ScheduleSlot,
    WindowController,
)
from test_e2e_soc import DVCC_A, MAX_A, OPEN_S, SETTLE_S, WALL_START

ALL_DAY = ScheduleSlot(7, 0, 86400, soc=100)             # the ESS side: always charging
OWN_OPEN = ScheduleSlot(7, OPEN_S, 6 * 3600, soc=60)     # open from 01:00, target 60 %
ESS_MIN_SOC = 90.0


class SchedRig:
    def __init__(self, source, own=(OWN_OPEN,), own_min_soc=0, ess=(ALL_DAY,), present=True,
                 soc=0.5, load_a=0.0, wall=WALL_START, settings=None,
                 ess_min=ESS_MIN_SOC):
        self.pair = LoopbackPair()
        self.battery = BatteryModel(ocv=51.0, r_int=0.01, load_a=load_a, capacity_ah=5.0,
                                    soc=soc, min_soc=ess_min)
        self.sim = SimulatedShelf(self.pair.simulator, make_units(2), self.battery)
        self.policy = ControlPolicy(Limits(max_current_a=MAX_A))
        self.settings = settings or SocSettings()
        self.sched = ScheduleSettings(source, tuple(own), own_min_soc)
        self.present = present
        self.keep_charged = False
        self.mode_on = True
        self.wall = wall
        self.router = ScheduleRouter(lambda: self.sched, lambda: self.present)
        self.router.set_ess_slots(None if ess is None else list(ess))
        self.driver = Driver(
            self.pair.driver, ShelfManager(ShelfConfig(failsafe_v=43.7), UnitStore()),
            self.policy, lambda *a: None, window=WindowController(),
            wall_clock=lambda: self.wall, soc=SocController(MAX_A),
            soc_inputs=lambda: dataclasses.replace(self.battery.inputs(),
                                                   keep_charged=self.keep_charged),
            soc_settings=lambda: self.settings, schedule=self.router,
            mode_on=lambda: self.mode_on)
        self.dvcc = (53.0, DVCC_A)
        self.now = 0.0
        self.battery.capacity_ah = None
        self.run(SETTLE_S)
        self.battery.capacity_ah = 5.0

    def run(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            dt = 0.1 if self.now < SETTLE_S else 0.25
            self.sim.step(self.now)
            self.driver.on_readable(self.now)
            if self.dvcc is not None:
                self.policy.update_link(self.dvcc[0], self.dvcc[1], self.now)
            self.driver.tick(self.now)
            self.now += dt
            self.wall += timedelta(seconds=dt)

    def run_until(self, predicate, limit_s=900.0):
        end = self.now + limit_s
        while not predicate() and self.now < end:
            self.run(1.0)
        assert predicate(), "condition not reached"

    @property
    def soc_pct(self):
        return self.battery.soc * 100.0

    @property
    def directive(self):
        return self.driver.soc_directive

    @property
    def parked(self):
        return self.driver.decision.park

    @property
    def charging(self):
        return not self.parked and self.battery.rectifier_a > 5.0

    @property
    def active(self):
        return self.router.active

    def assert_idle(self, seconds=30.0):
        self.run(seconds)
        assert self.parked and self.battery.rectifier_a == pytest.approx(0.0, abs=0.1)

    def close(self):
        self.pair.close()


@pytest.fixture
def make_rig():
    rigs = []

    def factory(*a, **kw):
        r = SchedRig(*a, **kw)
        rigs.append(r)
        return r

    yield factory
    for r in rigs:
        r.close()


# ---- the internal schedule on its own ---------------------------------------------

def test_internal_slot_charges_to_its_own_target_then_stops(make_rig):
    # ESS says: charge all day to 100 % and hold 90 %. None of that may matter.
    rig = make_rig(SOURCE_INTERNAL, soc=0.5)
    assert rig.active == ACTIVE_INTERNAL
    assert rig.directive.state == s.STATE_SCHEDULED_CHARGING and rig.charging
    assert rig.directive.target_soc == 60.0
    rig.run_until(lambda: rig.parked)
    assert rig.directive.state == s.STATE_PARKED
    assert rig.directive.reason == s.REASON_TARGET_REACHED
    assert 60.0 <= rig.soc_pct < 62.0
    rig.assert_idle(120.0)                              # still stopped, not recharged to 90/100
    assert rig.directive.min_soc is None


def test_the_same_setup_on_ess_follows_ess(make_rig):
    rig = make_rig(SOURCE_ESS, soc=0.7)                 # above the internal target
    assert rig.active == ACTIVE_ESS
    rig.run(60.0)
    assert rig.directive.state == s.STATE_MAINTENANCE_CHARGING and rig.charging
    assert rig.directive.min_soc == ESS_MIN_SOC


def test_internal_slot_closed_parks_even_when_ess_is_open(make_rig):
    rig = make_rig(SOURCE_INTERNAL, own=(ScheduleSlot(7, 3 * 3600, 3600, soc=60),), soc=0.5)
    assert rig.directive.reason == REASON_SCHEDULE_CLOSED
    rig.assert_idle()


def test_no_internal_slots_park_with_no_schedule(make_rig):
    rig = make_rig(SOURCE_INTERNAL, own=(), soc=0.5)
    assert rig.directive.reason == "no_schedule"
    rig.assert_idle()


def test_unreadable_internal_slots_park(make_rig):
    rig = make_rig(SOURCE_INTERNAL, soc=0.5)
    assert rig.charging
    rig.sched = dataclasses.replace(rig.sched, slots=None)
    rig.run(10.0)
    assert rig.directive.reason == "schedule_unavailable"
    rig.assert_idle()


def test_switching_the_source_at_runtime(make_rig):
    rig = make_rig(SOURCE_ESS, soc=0.7)
    assert rig.charging                                 # ESS: all day to 100 %
    rig.sched = dataclasses.replace(rig.sched, source=SOURCE_INTERNAL)
    rig.run(10.0)
    assert rig.directive.reason == s.REASON_TARGET_REACHED and rig.parked
    rig.sched = dataclasses.replace(rig.sched, source=SOURCE_ESS)
    rig.run(10.0)
    assert rig.charging


# ---- minimum SOC ---------------------------------------------------------------------

def test_internal_min_soc_recovers_outside_the_slots(make_rig):
    rig = make_rig(SOURCE_INTERNAL, own=(), own_min_soc=20, ess=(), soc=0.10, load_a=20.0)
    assert rig.directive.state == s.STATE_MIN_SOC_RECOVERY and rig.charging
    assert rig.directive.min_soc == 20.0
    rig.run_until(lambda: rig.parked)
    assert rig.directive.reason == s.REASON_MIN_SOC_RESTORED
    assert 19.0 < rig.soc_pct < 25.0                     # its own 20 %, not ESS's 90 %


def test_internal_min_soc_zero_does_not_recover(make_rig):
    # ESS wants 90 % and the battery is at 10 %: the internal 0 means "no protection".
    rig = make_rig(SOURCE_INTERNAL, own=(), own_min_soc=0, ess=(), soc=0.10, load_a=5.0)
    assert rig.directive.reason == "no_schedule"
    rig.assert_idle(60.0)
    assert rig.directive.min_soc is None


def test_ess_min_soc_is_ignored_on_internal_and_used_on_ess(make_rig):
    ess = make_rig(SOURCE_ESS, own=(), ess=(), soc=0.10)
    assert ess.directive.state == s.STATE_MIN_SOC_RECOVERY and ess.charging
    own = make_rig(SOURCE_INTERNAL, own=(), ess=(), soc=0.10)
    assert own.directive.reason == "no_schedule"
    own.assert_idle()


def test_internal_min_soc_never_lifts_the_slot_target_leak_from_ess(make_rig):
    # The target is raised to the minimum SOC in use; that must be the internal one.
    rig = make_rig(SOURCE_INTERNAL, own_min_soc=40, soc=0.3)
    assert rig.directive.target_soc == 60.0 and rig.directive.min_soc == 40.0
    rig.sched = dataclasses.replace(rig.sched, min_soc=0)
    rig.run(5.0)
    assert rig.directive.min_soc is None and rig.directive.target_soc == 60.0


# ---- midnight ---------------------------------------------------------------------------

def test_internal_slot_crossing_midnight(make_rig):
    # Friday (Victron day 5) 23:50 for 20 min: the window runs into Saturday.
    slot = ScheduleSlot(5, 23 * 3600 + 50 * 60, 1200, soc=100)
    rig = make_rig(SOURCE_INTERNAL, own=(slot,), soc=0.5,
                   wall=datetime(2026, 12, 18, 23, 55) - timedelta(seconds=SETTLE_S))
    assert rig.wall.day == 18 and rig.charging
    rig.run_until(lambda: rig.wall.day == 19)
    assert rig.directive.state == s.STATE_MAINTENANCE_CHARGING and rig.charging   # past 00:00
    rig.run_until(lambda: rig.parked)
    assert rig.directive.reason == REASON_SCHEDULE_CLOSED
    assert rig.wall >= datetime(2026, 12, 19, 0, 10)
    assert rig.wall < datetime(2026, 12, 19, 0, 12)


def test_internal_slot_of_another_weekday_is_closed(make_rig):
    slot = ScheduleSlot(6, 23 * 3600 + 50 * 60, 1200, soc=100)      # Saturday, today is Friday
    rig = make_rig(SOURCE_INTERNAL, own=(slot,), soc=0.5,
                   wall=datetime(2026, 12, 18, 23, 55) - timedelta(seconds=SETTLE_S))
    assert rig.directive.reason == REASON_SCHEDULE_CLOSED
    rig.assert_idle()


# ---- overrides and mode win ------------------------------------------------------------

def test_override_on_charges_with_the_internal_slot_closed(make_rig):
    rig = make_rig(SOURCE_INTERNAL, own=(), soc=0.5)
    rig.assert_idle()
    rig.driver.set_override(OVERRIDE_ON)
    rig.run(20.0)
    assert rig.directive.state == s.STATE_MANUAL_OVERRIDE and rig.charging


def test_override_on_charges_above_the_internal_target(make_rig):
    rig = make_rig(SOURCE_INTERNAL, soc=0.8)
    assert rig.parked
    rig.driver.set_override(OVERRIDE_ON)
    rig.run(20.0)
    assert rig.charging
    rig.driver.set_override(0)
    rig.run(20.0)
    assert rig.parked


def test_override_off_parks_inside_the_internal_slot(make_rig):
    rig = make_rig(SOURCE_INTERNAL, soc=0.3)
    assert rig.charging
    rig.driver.set_override(OVERRIDE_OFF)
    rig.run(20.0)
    assert rig.directive.reason == "override_off"
    rig.assert_idle()


def test_override_off_beats_the_internal_min_soc(make_rig):
    rig = make_rig(SOURCE_INTERNAL, own=(), own_min_soc=50, soc=0.2)
    assert rig.directive.state == s.STATE_MIN_SOC_RECOVERY
    rig.driver.set_override(OVERRIDE_OFF)
    rig.run(20.0)
    assert rig.directive.reason == "override_off"
    rig.assert_idle()


def test_mode_off_parks_inside_the_internal_slot(make_rig):
    rig = make_rig(SOURCE_INTERNAL, soc=0.3)
    assert rig.charging
    rig.mode_on = False
    rig.run(20.0)
    assert rig.directive.reason == "mode_off"
    rig.assert_idle()
    rig.mode_on = True
    rig.run(20.0)
    assert rig.charging


def test_mode_off_beats_an_override_on(make_rig):
    rig = make_rig(SOURCE_INTERNAL, soc=0.3)
    rig.driver.set_override(OVERRIDE_ON)
    rig.mode_on = False
    rig.run(20.0)
    assert rig.directive.reason == "mode_off"
    rig.assert_idle()


# ---- keep charged -------------------------------------------------------------------------

def test_ess_keep_charged_is_ignored_on_internal(make_rig):
    rig = make_rig(SOURCE_INTERNAL, own=(), ess=(), soc=0.5)
    rig.keep_charged = True
    rig.run(20.0)
    assert rig.directive.reason == "no_schedule"
    rig.assert_idle()


def test_ess_keep_charged_is_honoured_on_ess(make_rig):
    rig = make_rig(SOURCE_ESS, own=(), ess=(), soc=0.95, settings=SocSettings())
    rig.battery.min_soc = 0.0
    rig.run(20.0)
    assert rig.parked
    rig.keep_charged = True
    rig.run(20.0)
    assert rig.directive.reason == s.REASON_KEEP_CHARGED and rig.charging


def test_keep_charged_while_internal_slot_is_open_does_not_override_the_target(make_rig):
    rig = make_rig(SOURCE_INTERNAL, soc=0.8)            # above the internal 60 %: stopped
    rig.keep_charged = True
    rig.run(20.0)
    assert rig.directive.reason == s.REASON_TARGET_REACHED
    rig.assert_idle()


# ---- automatic -----------------------------------------------------------------------------

def test_automatic_follows_ess_while_it_is_there(make_rig):
    rig = make_rig(SOURCE_AUTO, own=(), ess=(ALL_DAY,), present=True, soc=0.5)
    assert rig.active == ACTIVE_ESS and rig.charging


def test_automatic_moves_to_internal_after_ess_is_gone_for_over_60_s_and_back(make_rig):
    rig = make_rig(SOURCE_AUTO, ess=(), present=True, soc=0.5, ess_min=0.0)     # ESS: schedule closed
    assert rig.active == ACTIVE_ESS
    assert rig.directive.reason == "no_schedule"
    rig.assert_idle(10.0)

    rig.present = False
    rig.run(ESS_ABSENT_HOLD_S - 10.0)
    assert rig.active == ACTIVE_ESS and rig.parked      # not yet
    rig.run(20.0)
    assert rig.active == ACTIVE_INTERNAL
    assert rig.directive.state == s.STATE_SCHEDULED_CHARGING and rig.charging

    rig.present = True                                  # ESS is back: at once
    rig.run(2.0)
    assert rig.active == ACTIVE_ESS and rig.parked
    rig.assert_idle(10.0)


def test_automatic_brief_ess_absence_changes_nothing(make_rig):
    rig = make_rig(SOURCE_AUTO, ess=(), present=True, soc=0.5, ess_min=0.0)
    for _ in range(3):
        rig.present = False
        rig.run(45.0)
        rig.present = None                              # the Multi restarting: unknown
        rig.run(20.0)
        assert rig.active == ACTIVE_ESS and rig.parked


def test_automatic_detecting_parks_even_with_an_open_internal_slot(make_rig):
    rig = make_rig(SOURCE_AUTO, present=None, soc=0.5)
    assert rig.active == ACTIVE_DETECTING
    assert rig.directive.reason == "schedule_unavailable"
    rig.assert_idle(ESS_ABSENT_HOLD_S + 60.0)           # unknown never times out into internal
    assert rig.active == ACTIVE_DETECTING


def test_automatic_detecting_then_absent_moves_to_internal(make_rig):
    rig = make_rig(SOURCE_AUTO, present=None, soc=0.5)
    rig.assert_idle(10.0)
    rig.present = False
    rig.run(ESS_ABSENT_HOLD_S - 5.0)
    assert rig.active == ACTIVE_DETECTING and rig.parked
    rig.run(10.0)
    assert rig.active == ACTIVE_INTERNAL and rig.charging


def test_automatic_detecting_then_present_takes_ess_at_once(make_rig):
    rig = make_rig(SOURCE_AUTO, present=None, soc=0.5)
    assert rig.parked
    rig.present = True
    rig.run(2.0)
    assert rig.active == ACTIVE_ESS and rig.charging    # ESS: all day


def test_automatic_override_on_works_while_detecting(make_rig):
    rig = make_rig(SOURCE_AUTO, present=None, soc=0.5)
    rig.assert_idle(5.0)
    rig.driver.set_override(OVERRIDE_ON)
    rig.run(20.0)
    assert rig.charging


# ---- DVCC -------------------------------------------------------------------------------------

def test_dvcc_loss_still_parks_on_internal(make_rig):
    rig = make_rig(SOURCE_INTERNAL, soc=0.3)
    assert rig.charging
    rig.dvcc = None                                     # the BMS/DVCC stops writing
    rig.run(100.0)                                      # link timeout is 90 s
    assert not rig.policy.link_active(rig.now)
    assert rig.parked and rig.driver.decision.current_a == 0.0
    rig.assert_idle(10.0)
    rig.dvcc = (53.0, DVCC_A)                           # and it recovers
    rig.run(30.0)
    assert rig.charging


def test_dvcc_limit_still_caps_the_internal_schedule(make_rig):
    rig = make_rig(SOURCE_INTERNAL, soc=0.3)
    rig.dvcc = (53.0, 8.0)
    rig.run(30.0)
    assert rig.driver.decision.current_a == pytest.approx(8.0)
    assert rig.battery.rectifier_a <= 8.2
