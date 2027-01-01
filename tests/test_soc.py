"""Tests for flatpack2.soc: precedence, latches, regulator, hypothesis invariants."""
import math
import os
import random
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2"))

from flatpack2 import soc as s
from flatpack2 import window as w
from flatpack2.soc import SocController, SocInputs, SocSettings


def win(open_, reason, target=None):
    return w.WindowState(open_, reason, target_soc=target)


def sched(target=80):
    return win(True, w.REASON_SCHEDULE_OPEN, target)


def closed(reason=w.REASON_SCHEDULE_CLOSED):
    return win(False, reason)


def inp(soc=50.0, batt=0.0, min_soc=20.0, eltek=0.0, keep=False):
    return SocInputs(soc, batt, min_soc, eltek, keep)


STOP = SocSettings()
MAINT = SocSettings(scheduled_mode=1, min_soc_mode=1)
CAP = 40.0


def ev(ctl, window, inputs, settings_=STOP, now=0.0, cap=CAP):
    return ctl.evaluate(now, window, inputs, settings_, cap)


def test_window_state_without_target_defaults_to_full_charge():
    ws = w.WindowState(True, w.REASON_SCHEDULE_OPEN)
    d = ev(SocController(), ws, inp(soc=99.0))
    assert d.state == s.STATE_MAINTENANCE_CHARGING


# ---- settings ---------------------------------------------------------------

def test_settings_defaults_are_sane():
    assert SocSettings().sanitised() == SocSettings()


def test_settings_sanitised_clamps():
    x = SocSettings(scheduled_mode=7, min_soc_mode=True, scheduled_hysteresis=0.0,
                    min_soc_hysteresis=99, min_soc_exit_margin=float("nan")).sanitised()
    assert (x.scheduled_mode, x.min_soc_mode) == (0, 0)
    assert x.scheduled_hysteresis == s.HYSTERESIS_MIN
    assert x.min_soc_hysteresis == s.HYSTERESIS_MAX
    assert x.min_soc_exit_margin == s.DEFAULT_MIN_SOC_EXIT_MARGIN
    y = SocSettings(scheduled_mode=None, scheduled_hysteresis=None).sanitised()  # type: ignore
    assert y.scheduled_mode == 0 and y.scheduled_hysteresis == s.DEFAULT_SCHEDULED_HYSTERESIS


# ---- precedence -------------------------------------------------------------

@pytest.mark.parametrize("reason", [w.REASON_MODE_OFF, w.REASON_OVERRIDE_OFF])
def test_p1_off_is_legacy_parked_even_with_bad_data(reason):
    d = ev(SocController(), closed(reason), inp(soc=None, batt=None, min_soc=90.0), MAINT)
    assert (d.action, d.state, d.reason) == (s.ACTION_LEGACY, s.STATE_PARKED, reason)


def test_p1_beats_min_soc_recovery():
    d = ev(SocController(), closed(w.REASON_OVERRIDE_OFF), inp(soc=5.0, min_soc=30.0), MAINT)
    assert d.action == s.ACTION_LEGACY


def test_p2_override_on():
    d = ev(SocController(), win(True, w.REASON_OVERRIDE_ON), inp(soc=100.0), MAINT)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_LEGACY, s.STATE_MANUAL_OVERRIDE, w.REASON_OVERRIDE_ON)


def test_p2_override_beats_invalid_soc():
    d = ev(SocController(), win(True, w.REASON_OVERRIDE_ON), inp(soc=None))
    assert d.state == s.STATE_MANUAL_OVERRIDE


def test_p3_failsafe_soc_invalid():
    d = ev(SocController(), sched(), inp(soc=float("nan")))
    assert (d.action, d.state, d.reason) == (
        s.ACTION_LEGACY, s.STATE_FAIL_SAFE, s.REASON_SOC_INVALID)
    assert d.current_a is None and not d.maintaining


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), -1.0, 100.5, True, "50"])
def test_p3_soc_invalid_values(bad):
    d = ev(SocController(), sched(), inp(soc=bad))
    assert d.state == s.STATE_FAIL_SAFE and d.soc is None


BAD_CURRENT = [None, float("nan"), float("-inf"), 1000.1, -2000.0, False]


@pytest.mark.parametrize("bad", BAD_CURRENT)
def test_p3_invalid_current_maintain_behaves_as_stop(bad):
    # max-SOC maintain: park, resume charging below target - hysteresis (5 %)
    ctl = SocController()
    d = ev(ctl, sched(80), inp(soc=80.0, batt=bad), MAINT)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_PARK, s.STATE_MAX_SOC_MAINTENANCE, s.REASON_CURRENT_INVALID)
    assert d.net_current_a is None and not d.maintaining
    assert ev(ctl, sched(80), inp(soc=76.0, batt=bad), MAINT, now=1.0).action == s.ACTION_PARK
    d = ev(ctl, sched(80), inp(soc=75.0, batt=bad), MAINT, now=2.0)
    assert (d.action, d.state) == (s.ACTION_CHARGE, s.STATE_SCHEDULED_CHARGING)
    # min-SOC maintain: park, recovery restarts below minimum - hysteresis (3 %)
    ctl = SocController()
    ev(ctl, closed(), inp(soc=10.0, min_soc=20.0, batt=bad), MAINT)
    d = ev(ctl, closed(), inp(soc=20.0, min_soc=20.0, batt=bad), MAINT, now=1.0)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_PARK, s.STATE_MIN_SOC_MAINTENANCE, s.REASON_CURRENT_INVALID)
    d = ev(ctl, closed(), inp(soc=16.0, min_soc=20.0, batt=bad), MAINT, now=2.0)
    assert (d.action, d.state) == (s.ACTION_CHARGE, s.STATE_MIN_SOC_RECOVERY)


@pytest.mark.parametrize("bad", BAD_CURRENT)
def test_p3_invalid_current_still_charges_and_parks(bad):
    assert ev(SocController(), sched(80), inp(soc=50.0, batt=bad)).state == \
        s.STATE_SCHEDULED_CHARGING
    assert ev(SocController(), sched(100), inp(soc=99.0, batt=bad)).state == \
        s.STATE_MAINTENANCE_CHARGING
    ctl = SocController()
    d = ev(ctl, closed(), inp(soc=10.0, min_soc=20.0, batt=bad), MAINT)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_CHARGE, s.STATE_MIN_SOC_RECOVERY, s.REASON_MIN_SOC_RECOVERY)
    assert ev(SocController(), sched(80), inp(soc=90.0, batt=bad), STOP).reason == \
        s.REASON_TARGET_REACHED
    assert ev(SocController(), closed(), inp(soc=50.0, batt=bad)).action == s.ACTION_PARK


def test_p3_soc_lost_mid_partial_window_charges_for_the_window():
    ctl = SocController()
    assert ev(ctl, sched(80), inp(soc=70.0)).state == s.STATE_SCHEDULED_CHARGING
    d = ev(ctl, sched(80), inp(soc=None), now=1.0)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_LEGACY, s.STATE_FAIL_SAFE, s.REASON_SOC_INVALID)
    assert d.target_soc == 80.0                  # the window stays open: legacy charges


def test_p3_soc_lost_during_min_soc_maintenance_parks():
    ctl = SocController()
    assert ev(ctl, closed(), inp(soc=21.0, min_soc=20.0), MAINT).maintaining
    d = ev(ctl, closed(), inp(soc=None, min_soc=20.0), MAINT, now=1.0)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_LEGACY, s.STATE_FAIL_SAFE, s.REASON_SOC_INVALID)
    assert not d.maintaining and not ctl._reg.active    # window closed: legacy parks


def test_p3_failsafe_on_closed_window_too():
    assert ev(SocController(), closed(), inp(soc=None)).state == s.STATE_FAIL_SAFE


def test_p3_nonfinite_time_maintain_holds_by_soc():
    d = ev(SocController(), sched(80), inp(soc=82.0), MAINT, now=float("nan"))
    assert (d.action, d.reason) == (s.ACTION_PARK, s.REASON_CURRENT_INVALID)
    d = ev(SocController(), sched(80), inp(soc=50.0), MAINT, now=float("nan"))
    assert d.action == s.ACTION_CHARGE


# ---- ESS keep batteries charged ---------------------------------------------

@pytest.mark.parametrize("window", [sched(80), closed(), closed(w.REASON_NO_SCHEDULE)])
@pytest.mark.parametrize("soc", [None, 5.0, 100.0])
def test_keep_charged_charges_any_time_without_soc(window, soc):
    d = ev(SocController(), window, inp(soc=soc, batt=None, keep=True), MAINT)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_CHARGE, s.STATE_MAINTENANCE_CHARGING, s.REASON_KEEP_CHARGED)


@pytest.mark.parametrize("reason", [w.REASON_MODE_OFF, w.REASON_OVERRIDE_OFF])
def test_keep_charged_loses_to_mode_off_and_override_off(reason):
    d = ev(SocController(), closed(reason), inp(keep=True), MAINT)
    assert (d.action, d.state, d.reason) == (s.ACTION_LEGACY, s.STATE_PARKED, reason)


def test_keep_charged_loses_to_override_on():
    d = ev(SocController(), win(True, w.REASON_OVERRIDE_ON), inp(keep=True), MAINT)
    assert d.state == s.STATE_MANUAL_OVERRIDE


def test_keep_charged_resets_regulator():
    ctl = SocController()
    assert ev(ctl, sched(80), inp(soc=82.0, batt=5.0), MAINT).action == s.ACTION_MAINTAIN
    ev(ctl, sched(80), inp(soc=82.0, keep=True), MAINT, now=1.0)
    assert not ctl._reg.active


def test_failsafe_resets_regulator():
    ctl = SocController()
    assert ev(ctl, sched(80), inp(soc=82.0, batt=5.0), MAINT).action == s.ACTION_MAINTAIN
    assert ctl._reg.active
    ev(ctl, sched(80), inp(soc=None), MAINT, now=1.0)
    assert not ctl._reg.active


def test_net_current_is_the_battery_current():
    assert ev(SocController(), sched(), inp(batt=3.0)).net_current_a == 3.0
    assert ev(SocController(), sched(), inp(batt=-2.0)).net_current_a == -2.0
    assert ev(SocController(), sched(), inp(batt=None)).net_current_a is None


# ---- scheduled window -------------------------------------------------------

def test_p4_below_target_charges():
    d = ev(SocController(), sched(80), inp(soc=50.0))
    assert (d.action, d.state, d.reason) == (
        s.ACTION_CHARGE, s.STATE_SCHEDULED_CHARGING, s.REASON_BELOW_TARGET)
    assert d.target_soc == 80 and d.current_a is None and not d.maintaining
    assert d.target_net_current_a is None


@pytest.mark.parametrize("target", [100, None, 150, float("nan")])
def test_p4_full_target_never_reached(target):
    ctl = SocController()
    for soc in (50.0, 99.0, 100.0):
        d = ev(ctl, sched(target), inp(soc=soc), MAINT)
        assert (d.action, d.state, d.reason) == (
            s.ACTION_CHARGE, s.STATE_MAINTENANCE_CHARGING, s.REASON_FULL_CHARGE)


def test_p4_reached_stop_parks():
    d = ev(SocController(), sched(80), inp(soc=80.0), STOP)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_PARK, s.STATE_PARKED, s.REASON_TARGET_REACHED)
    assert d.current_a is None


def test_p4_reached_maintain_regulates():
    d = ev(SocController(), sched(80), inp(soc=82.0, batt=0.0, eltek=7.0), MAINT)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_MAINTAIN, s.STATE_MAX_SOC_MAINTENANCE, s.REASON_MAINTAIN_DC_LOADS)
    assert d.maintaining and d.target_net_current_a == 0.0
    assert d.current_a == 7.0           # entry: measured output


def test_p4_hysteresis_scheduled():
    ctl = SocController()
    assert ev(ctl, sched(80), inp(soc=79.0)).state == s.STATE_SCHEDULED_CHARGING
    assert ev(ctl, sched(80), inp(soc=80.0)).reason == s.REASON_TARGET_REACHED
    for soc in (79.0, 77.0, 76.0):          # stays reached through the band
        assert ev(ctl, sched(80), inp(soc=soc)).reason == s.REASON_TARGET_REACHED
    assert ev(ctl, sched(80), inp(soc=75.0)).state == s.STATE_SCHEDULED_CHARGING
    assert ev(ctl, sched(80), inp(soc=79.0)).state == s.STATE_SCHEDULED_CHARGING
    assert ev(ctl, sched(80), inp(soc=80.0)).reason == s.REASON_TARGET_REACHED


def test_p4_custom_hysteresis():
    ctl = SocController()
    cfg = SocSettings(scheduled_hysteresis=2.0)
    ev(ctl, sched(80), inp(soc=80.0), cfg)
    assert ev(ctl, sched(80), inp(soc=79.0), cfg).reason == s.REASON_TARGET_REACHED
    assert ev(ctl, sched(80), inp(soc=78.0), cfg).state == s.STATE_SCHEDULED_CHARGING


def test_p4_maintain_above_the_band_parks_and_resumes_inside_it():
    ctl = SocController()
    d = ev(ctl, sched(80), inp(soc=80.0), MAINT, now=0.0)
    assert d.action == s.ACTION_MAINTAIN
    d = ev(ctl, sched(80), inp(soc=85.0), MAINT, now=1.0)          # target + 5 %
    assert (d.action, d.state, d.reason) == (
        s.ACTION_PARK, s.STATE_MAX_SOC_MAINTENANCE, s.REASON_SOC_ABOVE_BAND)
    assert not d.maintaining and not ctl._reg.active
    d = ev(ctl, sched(80), inp(soc=100.0), MAINT, now=2.0)
    assert d.reason == s.REASON_SOC_ABOVE_BAND
    d = ev(ctl, sched(80), inp(soc=84.9), MAINT, now=3.0)           # back inside the band
    assert d.action == s.ACTION_MAINTAIN
    d = ev(ctl, sched(80), inp(soc=76.0), MAINT, now=4.0)
    assert d.action == s.ACTION_MAINTAIN
    assert ev(ctl, sched(80), inp(soc=75.0), MAINT, now=5.0).state == s.STATE_SCHEDULED_CHARGING


def test_p4_band_follows_the_scheduled_hysteresis():
    cfg = SocSettings(scheduled_mode=1, scheduled_hysteresis=2.0)
    ctl = SocController()
    ev(ctl, sched(80), inp(soc=80.0), cfg)
    assert ev(ctl, sched(80), inp(soc=81.9), cfg, now=1.0).action == s.ACTION_MAINTAIN
    assert ev(ctl, sched(80), inp(soc=82.0), cfg, now=2.0).reason == s.REASON_SOC_ABOVE_BAND


def test_p4_stop_mode_has_no_band():
    d = ev(SocController(), sched(80), inp(soc=99.0), STOP)
    assert d.reason == s.REASON_TARGET_REACHED


def test_p4_frozen_battery_current_cannot_push_soc_above_the_band():
    """The battery current reads -10 A for ever although the real load is gone:
    the regulator keeps raising the command, the SOC rises, and the band parks."""
    capacity_ah, load_a, dt = 20.0, 0.0, 0.1
    soc, eltek, now = 80.0, 0.0, 0.0
    ctl = SocController()
    peak_cmd, peak_soc = 0.0, soc
    for _ in range(int(3600 / dt)):
        d = ctl.evaluate(now, sched(80), inp(soc=soc, batt=-10.0, eltek=eltek), MAINT, CAP)
        eltek = d.current_a if d.action == s.ACTION_MAINTAIN else 0.0
        soc += (eltek - load_a) * dt / 3600.0 / capacity_ah * 100.0
        peak_cmd, peak_soc = max(peak_cmd, eltek), max(peak_soc, soc)
        now += dt
    assert peak_cmd > 5.0                       # the regulator did ramp up
    assert peak_soc < 80.0 + 5.0 + 0.1          # but the SOC stopped at the band
    assert d.reason == s.REASON_SOC_ABOVE_BAND and eltek == 0.0


def test_p4_window_reopen_clears_latch():
    ctl = SocController()
    assert ev(ctl, sched(80), inp(soc=80.0)).reason == s.REASON_TARGET_REACHED
    ev(ctl, closed(), inp(soc=78.0, min_soc=10.0))      # inside hysteresis band
    assert ev(ctl, sched(80), inp(soc=78.0)).state == s.STATE_SCHEDULED_CHARGING


def test_p4_window_reopen_at_target_relatches_immediately():
    ctl = SocController()
    ev(ctl, sched(80), inp(soc=80.0))
    ev(ctl, closed(), inp(soc=82.0, min_soc=10.0))
    assert ev(ctl, sched(80), inp(soc=82.0)).reason == s.REASON_TARGET_REACHED


def test_p4_window_via_override_gap_clears_latch():
    ctl = SocController()
    ev(ctl, sched(80), inp(soc=80.0))
    ev(ctl, win(True, w.REASON_OVERRIDE_ON), inp(soc=78.0))
    assert ev(ctl, sched(80), inp(soc=78.0)).state == s.STATE_SCHEDULED_CHARGING


def test_p4_target_change_clears_latch():
    ctl = SocController()
    assert ev(ctl, sched(80), inp(soc=80.0)).reason == s.REASON_TARGET_REACHED
    assert ev(ctl, sched(90), inp(soc=80.0)).state == s.STATE_SCHEDULED_CHARGING
    assert ev(ctl, sched(90), inp(soc=90.0)).reason == s.REASON_TARGET_REACHED
    assert ev(ctl, sched(100), inp(soc=90.0)).state == s.STATE_MAINTENANCE_CHARGING
    assert ev(ctl, sched(70), inp(soc=90.0)).reason == s.REASON_TARGET_REACHED


def test_p4_leaving_maintain_resets_regulator():
    ctl = SocController()
    ev(ctl, sched(80), inp(soc=82.0, eltek=5.0), MAINT)
    assert ctl._reg.active
    ev(ctl, sched(80), inp(soc=60.0), MAINT, now=1.0)
    assert not ctl._reg.active


# ---- min SOC ----------------------------------------------------------------

CLOSED_REASONS = [w.REASON_SCHEDULE_CLOSED, w.REASON_NO_SCHEDULE, w.REASON_CLOCK_INVALID,
                  w.REASON_SCHEDULE_UNAVAILABLE]


@pytest.mark.parametrize("reason", CLOSED_REASONS)
def test_p5_recovery_triggers_only_below_min_minus_hysteresis(reason):
    ctl = SocController()
    d = ev(ctl, closed(reason), inp(soc=17.0, min_soc=20.0))      # == min - hyst: no
    assert (d.action, d.reason) == (s.ACTION_PARK, reason)
    d = ev(ctl, closed(reason), inp(soc=16.9, min_soc=20.0))
    assert (d.action, d.state, d.reason) == (
        s.ACTION_CHARGE, s.STATE_MIN_SOC_RECOVERY, s.REASON_MIN_SOC_RECOVERY)
    assert d.min_soc == 20.0


def test_p5_recovery_continues_until_min():
    ctl = SocController()
    ev(ctl, closed(), inp(soc=10.0, min_soc=20.0))
    for soc in (15.0, 19.0, 19.9):
        assert ev(ctl, closed(), inp(soc=soc, min_soc=20.0)).state == s.STATE_MIN_SOC_RECOVERY
    d = ev(ctl, closed(), inp(soc=20.0, min_soc=20.0))
    assert (d.action, d.state, d.reason) == (
        s.ACTION_PARK, s.STATE_PARKED, s.REASON_MIN_SOC_RESTORED)


def test_p5_restored_stop_rearms_only_below_hysteresis():
    ctl = SocController()
    ev(ctl, closed(), inp(soc=10.0, min_soc=20.0))
    ev(ctl, closed(), inp(soc=20.0, min_soc=20.0))
    for soc in (19.0, 18.0, 17.0):                   # inside the band: no recovery
        assert ev(ctl, closed(), inp(soc=soc, min_soc=20.0)).action == s.ACTION_PARK
    assert ev(ctl, closed(), inp(soc=16.0, min_soc=20.0)).state == s.STATE_MIN_SOC_RECOVERY


@pytest.mark.parametrize("soc,state,reason", [
    (19.9, s.STATE_MIN_SOC_RECOVERY, s.REASON_MIN_SOC_RECOVERY),
    (20.0, s.STATE_MIN_SOC_MAINTENANCE, s.REASON_MAINTAIN_DC_LOADS),
    (22.9, s.STATE_MIN_SOC_MAINTENANCE, s.REASON_MAINTAIN_DC_LOADS),
    (23.0, s.STATE_PARKED, w.REASON_SCHEDULE_CLOSED),
    (80.0, s.STATE_PARKED, w.REASON_SCHEDULE_CLOSED),
])
def test_p5_maintain_works_on_a_fresh_controller(soc, state, reason):
    d = ev(SocController(), closed(), inp(soc=soc, min_soc=20.0, eltek=4.0), MAINT)
    assert (d.state, d.reason) == (state, reason)
    assert d.maintaining == (state == s.STATE_MIN_SOC_MAINTENANCE)
    if d.maintaining:
        assert d.current_a == 4.0 and d.action == s.ACTION_MAINTAIN


def test_p5_maintain_falling_from_above_enters_maintenance_at_min_without_a_dip():
    ctl = SocController()
    seen = []
    for i, soc in enumerate((30.0, 23.0, 22.0, 21.0, 20.0, 19.9)):
        seen.append(ev(ctl, closed(), inp(soc=soc, min_soc=20.0), MAINT, now=float(i)).state)
    assert seen == [s.STATE_PARKED] * 2 + [s.STATE_MIN_SOC_MAINTENANCE] * 3 + [
        s.STATE_MIN_SOC_RECOVERY]
    # no entry hysteresis: recovery starts the moment SOC is below the minimum
    assert ev(ctl, closed(), inp(soc=19.9, min_soc=20.0), MAINT, now=9.0).action == s.ACTION_CHARGE


def test_p5_maintain_soc_flicker_does_not_cycle_the_shelf():
    """Seen live: minimum 15, margin 3, SOC flickering 17/18 every few seconds."""
    ctl = SocController()
    assert ev(ctl, closed(), inp(soc=18.0, min_soc=15.0), MAINT).action == s.ACTION_PARK
    for i in range(1, 40):
        d = ev(ctl, closed(), inp(soc=18.0 - i % 2, batt=-5.0, min_soc=15.0), MAINT, now=i * 6.0)
        assert d.state == s.STATE_MIN_SOC_MAINTENANCE and d.action == s.ACTION_MAINTAIN


def test_p5_maintain_holds_to_margin_plus_hysteresis_then_reenters_at_margin():
    ctl = SocController()
    seen = [ev(ctl, closed(), inp(soc=soc, min_soc=20.0), MAINT, now=float(i)).maintaining
            for i, soc in enumerate((22.0, 23.0, 25.9, 26.0, 25.0, 23.0, 22.9))]
    assert seen == [True, True, True, False, False, False, True]


def test_p5_maintain_hold_uses_the_configured_hysteresis():
    ctl = SocController()
    cfg = SocSettings(min_soc_mode=1, min_soc_hysteresis=1.0)
    assert ev(ctl, closed(), inp(soc=22.0, min_soc=20.0), cfg).maintaining
    assert ev(ctl, closed(), inp(soc=23.9, min_soc=20.0), cfg, now=1.0).maintaining
    assert not ev(ctl, closed(), inp(soc=24.0, min_soc=20.0), cfg, now=2.0).maintaining


def test_p5_maintain_hold_releases_at_full():
    ctl = SocController()
    assert ev(ctl, closed(), inp(soc=97.0, min_soc=95.0), MAINT).maintaining
    assert ev(ctl, closed(), inp(soc=99.0, min_soc=95.0), MAINT, now=1.0).maintaining
    assert not ev(ctl, closed(), inp(soc=100.0, min_soc=95.0), MAINT, now=2.0).maintaining


@pytest.mark.parametrize("window,inputs,cfg", [
    (closed(), inp(soc=24.0, min_soc=19.0), MAINT),                 # minimum lowered
    (closed(), inp(soc=24.0, min_soc=None), MAINT),
    (closed(), inp(soc=None, min_soc=20.0), MAINT),
    (closed(), inp(soc=24.0, min_soc=20.0), STOP),
    (closed(w.REASON_OVERRIDE_OFF), inp(soc=24.0, min_soc=20.0), MAINT),
    (sched(80), inp(soc=24.0, min_soc=20.0), MAINT),
])
def test_p5_maintain_hold_ends_when_anything_else_takes_over(window, inputs, cfg):
    ctl = SocController()
    assert ev(ctl, closed(), inp(soc=22.0, min_soc=20.0), MAINT).maintaining
    assert ev(ctl, closed(), inp(soc=24.0, min_soc=20.0), MAINT, now=1.0).maintaining
    ev(ctl, window, inputs, cfg, now=2.0)
    assert ev(ctl, closed(), inp(soc=24.0, min_soc=20.0), MAINT, now=3.0).action == s.ACTION_PARK


def test_p5_maintain_leaves_no_stop_latch_behind():
    ctl = SocController()
    ev(ctl, closed(), inp(soc=10.0, min_soc=20.0), STOP)
    ev(ctl, closed(), inp(soc=20.0, min_soc=20.0), STOP, now=1.0)       # Stop: restored
    ev(ctl, closed(), inp(soc=30.0, min_soc=20.0), MAINT, now=2.0)
    assert ev(ctl, closed(), inp(soc=19.0, min_soc=20.0), STOP, now=3.0).action == s.ACTION_PARK


def test_p5_stop_keeps_its_hysteresis():
    ctl = SocController()
    assert ev(ctl, closed(), inp(soc=19.0, min_soc=20.0), STOP).action == s.ACTION_PARK
    assert ev(ctl, closed(), inp(soc=16.9, min_soc=20.0), STOP).state == s.STATE_MIN_SOC_RECOVERY
    assert ev(ctl, closed(), inp(soc=19.9, min_soc=20.0), STOP).state == s.STATE_MIN_SOC_RECOVERY
    assert ev(ctl, closed(), inp(soc=20.0, min_soc=20.0), STOP).reason == s.REASON_MIN_SOC_RESTORED
    assert ev(ctl, closed(), inp(soc=22.9, min_soc=20.0), STOP).reason == s.REASON_MIN_SOC_RESTORED
    assert ev(ctl, closed(), inp(soc=23.0, min_soc=20.0), STOP).reason == w.REASON_SCHEDULE_CLOSED


def test_p5_custom_margin_and_hysteresis():
    stop = SocSettings(min_soc_hysteresis=10.0)
    assert ev(SocController(), closed(), inp(soc=11.0, min_soc=20.0), stop).action == s.ACTION_PARK
    assert ev(SocController(), closed(), inp(soc=9.0, min_soc=20.0), stop).state == \
        s.STATE_MIN_SOC_RECOVERY
    cfg = SocSettings(min_soc_mode=1, min_soc_exit_margin=1.0)
    assert ev(SocController(), closed(), inp(soc=20.9, min_soc=20.0), cfg).maintaining
    assert ev(SocController(), closed(), inp(soc=21.0, min_soc=20.0), cfg).action == s.ACTION_PARK


def test_p5_window_opening_takes_priority_and_clears_phase():
    ctl = SocController()
    ev(ctl, closed(), inp(soc=10.0, min_soc=20.0))
    d = ev(ctl, sched(80), inp(soc=10.0, min_soc=20.0), now=1.0)
    assert d.state == s.STATE_SCHEDULED_CHARGING
    assert ctl._min_phase == 0


def test_p5_open_window_below_min_aims_at_min():
    ctl = SocController()
    d = ev(ctl, sched(20), inp(soc=25.0, min_soc=30.0), STOP)
    assert (d.state, d.reason, d.target_soc) == (
        s.STATE_SCHEDULED_CHARGING, s.REASON_BELOW_TARGET, 30.0)
    d = ev(ctl, sched(20), inp(soc=30.0, min_soc=30.0), STOP, now=1.0)
    assert d.reason == s.REASON_TARGET_REACHED and d.target_soc == 30.0
    # a higher slot target still wins, and an unknown minimum changes nothing
    assert ev(SocController(), sched(50), inp(soc=40.0, min_soc=30.0)).target_soc == 50.0
    assert ev(SocController(), sched(20), inp(soc=25.0, min_soc=None)).reason == \
        s.REASON_TARGET_REACHED


def test_p5_min_soc_changing_mid_window_moves_the_target():
    ctl = SocController()
    assert ev(ctl, sched(20), inp(soc=35.0, min_soc=30.0)).reason == s.REASON_TARGET_REACHED
    d = ev(ctl, sched(20), inp(soc=35.0, min_soc=40.0), now=1.0)    # BatteryLife raised it
    assert (d.state, d.target_soc) == (s.STATE_SCHEDULED_CHARGING, 40.0)
    d = ev(ctl, sched(20), inp(soc=35.0, min_soc=25.0), now=2.0)    # and lowered it again
    assert (d.reason, d.target_soc) == (s.REASON_TARGET_REACHED, 25.0)


def test_p5_minimum_of_100_is_a_full_charge_window():
    d = ev(SocController(), sched(50), inp(soc=90.0, min_soc=100.0))
    assert d.reason == s.REASON_FULL_CHARGE


@pytest.mark.parametrize("bad", [None, float("nan"), -5.0, 101.0, True])
def test_p5_invalid_min_soc_just_parks(bad):
    d = ev(SocController(), closed(), inp(soc=1.0, min_soc=bad), MAINT)
    assert (d.action, d.state, d.reason) == (
        s.ACTION_PARK, s.STATE_PARKED, w.REASON_SCHEDULE_CLOSED)
    assert d.min_soc is None


def test_p6_parked_for_window_reason():
    for reason in CLOSED_REASONS:
        d = ev(SocController(), closed(reason), inp(soc=50.0, min_soc=20.0), MAINT)
        assert (d.action, d.state, d.reason) == (s.ACTION_PARK, s.STATE_PARKED, reason)
        assert d.current_a is None and not d.maintaining


# ---- regulator (unit) -------------------------------------------------------

def run_reg(reg, t0, t1, net, cap=40.0, eltek=0.0, dt=0.1):
    t, out = t0, (0.0, False)
    while t <= t1 + 1e-9:
        out = reg.step(t, net, cap, eltek)
        t += dt
    return out


def test_reg_entry_uses_eltek_output_clamped():
    assert s.NetCurrentRegulator().step(0.0, 0.0, 40.0, 12.0)[0] == 12.0
    assert s.NetCurrentRegulator().step(0.0, 0.0, 10.0, 12.0)[0] == 10.0
    assert s.NetCurrentRegulator().step(0.0, 0.0, 10.0, 0.0)[0] == 0.0


def test_reg_updates_only_every_update_period():
    reg = s.NetCurrentRegulator()
    reg.step(0.0, 10.0, 40.0, 10.0)
    cmds = {reg.step(t / 10.0, 10.0, 40.0, 10.0)[0] for t in range(1, 20)}
    assert cmds == {10.0}
    assert reg.step(s.UPDATE_PERIOD_S, 10.0, 40.0, 10.0)[0] < 10.0


def test_reg_symmetric_slew_limit():
    for net, eltek, sign in ((-500.0, 0.0, 1), (500.0, 50.0, -1)):
        reg = s.NetCurrentRegulator()
        reg.step(0.0, net, 100.0, eltek)
        prev, t = eltek, 0.0
        for _ in range(10):
            t += s.UPDATE_PERIOD_S
            c = reg.step(t, net, 100.0, eltek)[0]
            assert 0 <= sign * (c - prev) <= reg.slew_a_per_s * s.UPDATE_PERIOD_S + 1e-9
            prev = c
        assert prev != eltek


def test_reg_idles_after_hold_and_releases():
    reg = s.NetCurrentRegulator()
    reg.step(0.0, 5.0, 40.0, 0.0)
    assert not run_reg(reg, 0.1, s.HOLD_S - 1.0, 5.0)[1]
    cmd, idle = run_reg(reg, s.HOLD_S - 0.9, s.HOLD_S + 2.0, 5.0)
    assert idle and cmd == 0.0
    # net -6 A: the filter takes a while to cross -1 A, then the hold must elapse
    t0 = 40.0
    assert run_reg(reg, t0, t0 + 5.0, -6.0)[1]
    run_reg(reg, t0 + 5.1, t0 + 100.0, 3.0)                 # recovery resets the timer
    assert run_reg(reg, t0 + 100.1, t0 + 105.0, -6.0)[1]
    cmd, idle = run_reg(reg, t0 + 105.1, t0 + 105.1 + 60.0, -6.0)
    assert not idle and cmd > 0.0


def idle_reg(cap=40.0, max_current_a=None):
    reg = s.NetCurrentRegulator(max_current_a)
    reg.step(0.0, 5.0, cap, 0.0)
    run_reg(reg, 0.1, 35.0, 5.0, cap=cap)
    assert reg.idle
    return reg


@pytest.mark.parametrize("load,releases", [(0.3, False), (0.6, True), (0.8, True)])
def test_reg_release_threshold(load, releases):
    reg = idle_reg()
    assert run_reg(reg, 35.1, 300.0, -load)[1] is not releases


def test_reg_wake_ramps_from_zero_at_the_rate_limit():
    reg = idle_reg()
    t, cmds, released = 35.1, [], False
    while t < 120.0:
        cmd, idle = reg.step(t, -30.0, 40.0, 0.0)       # a large load step
        if not idle:
            released = True
            cmds.append(cmd)
        t += 0.1
    assert released and cmds[0] == 0.0
    steps = [b - a for a, b in zip(cmds, cmds[1:]) if b != a]
    limit = reg.slew_a_per_s * (s.UPDATE_PERIOD_S + 0.1)    # one 0.1 s tick of update jitter
    assert steps and max(steps) <= limit + 1e-9
    assert min(steps[:-1]) >= reg.slew_a_per_s * s.UPDATE_PERIOD_S - 1e-9   # the limit binds
    assert cmds[-1] == pytest.approx(40.0)              # reaches the cap, never beyond
    assert max(cmds) <= 40.0


def test_reg_cap_drop_applies_at_once_while_ramping_after_a_wake():
    reg = idle_reg()
    t = 35.1
    while reg.step(t, -30.0, 40.0, 0.0)[1]:
        t += 0.1
    run_reg(reg, t, t + 8.0, -30.0)
    assert reg.cmd > 5.0
    assert reg.step(t + 8.1, -30.0, 3.0, 0.0)[0] == 3.0


@pytest.mark.parametrize("max_a,slew", [(None, 2.0), (-5.0, 2.0), (float("nan"), 2.0),
                                        (40.0, 2.0), (100.0, 5.0), (400.0, 20.0)])
def test_reg_slew_scales_with_the_configured_maximum(max_a, slew):
    assert s.NetCurrentRegulator(max_a).slew_a_per_s == slew
    assert SocController(max_a)._reg.slew_a_per_s == slew
    reg = s.NetCurrentRegulator(max_a)
    reg.step(0.0, -500.0, 1000.0, 0.0)
    assert reg.step(s.UPDATE_PERIOD_S, -500.0, 1000.0, 0.0)[0] == pytest.approx(
        slew * s.UPDATE_PERIOD_S)


def test_reg_cap_drop_is_immediate_and_zero_cap_cannot_command():
    reg = s.NetCurrentRegulator()
    reg.step(0.0, -5.0, 40.0, 20.0)
    assert reg.step(0.1, -5.0, 8.0, 20.0)[0] == 8.0
    assert reg.step(0.2, -5.0, 0.0, 20.0)[0] == 0.0
    assert run_reg(reg, 0.3, 200.0, -5.0, cap=0.0) == (0.0, False)   # net < 0: never idles


# ---- regulator closed loop --------------------------------------------------

class Plant:
    """DC bus: battery = eltek + PV - load; eltek follows the command with 1 s lag."""

    def __init__(self, load, pv=0.0, noise=0.0, seed=1):
        self.load, self.pv, self.noise = load, pv, noise
        self.eltek = 0.0
        self._pending = [0.0] * 10                # 10 ticks of 0.1 s = 1 s
        self._rng = random.Random(seed)

    @property
    def battery(self):
        return self.eltek + self.pv - self.load + self._rng.uniform(-self.noise, self.noise)

    def command(self, amps):
        self._pending.append(amps)
        self.eltek = self._pending.pop(0)


def closed_loop(plant, seconds, cap=60.0, t0=0.0, ctl=None):
    ctl = ctl or SocController()
    t, trace, last = t0, [], None
    while t < t0 + seconds:
        d = ctl.evaluate(t, sched(80), inp(soc=82.0, batt=plant.battery, eltek=plant.eltek),
                         MAINT, cap)
        plant.command(d.current_a if d.action == s.ACTION_MAINTAIN else 0.0)
        trace.append((t, plant.eltek))
        last = d
        t += 0.1
    return ctl, trace, last


def settled_net(plant):
    plant.noise = 0.0
    return plant.eltek + plant.pv - plant.load


def test_loop_converges_to_zero_net_current():
    p = Plant(load=15.0)
    _, _, last = closed_loop(p, 400.0)
    assert abs(settled_net(p)) <= 1.0 and abs(p.eltek - 15.0) <= 1.0
    assert last.state == s.STATE_MAX_SOC_MAINTENANCE


def test_loop_load_step_tracking():
    p = Plant(load=5.0)
    ctl, _, _ = closed_loop(p, 300.0)
    p.load = 25.0
    ctl, _, _ = closed_loop(p, 400.0, t0=300.0, ctl=ctl)
    assert abs(settled_net(p)) <= 1.0
    p.load = 8.0
    closed_loop(p, 400.0, t0=700.0, ctl=ctl)
    assert abs(settled_net(p)) <= 1.0


def test_loop_backs_off_for_pv_then_idles_then_releases():
    p = Plant(load=10.0)
    ctl, _, _ = closed_loop(p, 300.0)
    assert abs(p.eltek - 10.0) <= 1.0
    p.pv = 14.0                                    # PV exceeds the load
    ctl, _, last = closed_loop(p, 400.0, t0=300.0, ctl=ctl)
    assert (last.action, last.reason) == (s.ACTION_PARK, s.REASON_MAINTAIN_IDLE)
    assert last.state == s.STATE_MAX_SOC_MAINTENANCE and last.maintaining
    assert last.current_a == 0.0 and p.eltek == 0.0
    p.pv = 0.0                                     # cloud
    _, _, last = closed_loop(p, 500.0, t0=700.0, ctl=ctl)
    assert last.action == s.ACTION_MAINTAIN
    assert abs(settled_net(p)) <= 1.0 and abs(p.eltek - 10.0) <= 1.0


def test_loop_partial_pv_reduces_eltek_share():
    p = Plant(load=20.0, pv=12.0)
    _, _, last = closed_loop(p, 500.0)
    assert abs(p.eltek - 8.0) <= 1.0 and abs(settled_net(p)) <= 1.0
    assert last.action == s.ACTION_MAINTAIN


def test_loop_respects_cap_and_battery_covers_rest():
    p = Plant(load=30.0)
    _, trace, last = closed_loop(p, 500.0, cap=12.0)
    assert all(e <= 12.0 + 1e-9 for t, e in trace)
    assert abs(p.eltek - 12.0) <= 1e-6
    assert settled_net(p) == pytest.approx(-18.0)  # battery discharges for the excess
    assert last.action == s.ACTION_MAINTAIN


def test_loop_cap_none_cannot_command():
    p = Plant(load=10.0)
    _, trace, last = closed_loop(p, 100.0, cap=None)
    assert all(e == 0.0 for t, e in trace) and last.current_a == 0.0


def test_loop_no_oscillation_under_noisy_stepping_load():
    """Noisy +/-3 A measurement, load steps 10 -> 25 -> 12 A: the output ramps
    gently, overshoots by a bounded amount and does not hunt once settled."""
    p = Plant(load=10.0, noise=3.0)
    ctl, tr1, _ = closed_loop(p, 300.0)
    p.load = 25.0
    ctl, tr2, _ = closed_loop(p, 400.0, t0=300.0, ctl=ctl)
    p.load = 12.0
    ctl, tr3, _ = closed_loop(p, 400.0, t0=700.0, ctl=ctl)
    for trace, hi in ((tr1, 10.0), (tr2, 25.0), (tr3, 12.0)):
        cmds = [e for t, e in trace]
        assert max(cmds) <= 1.5 * max(hi, cmds[0]) + 2.0      # bounded overshoot (accepted)
        settled = cmds[-1500:]                                # last 150 s
        assert max(settled) - min(settled) <= 2.0             # no hunting
        assert abs(sum(settled) / len(settled) - hi) <= 1.0
    # the command never moves faster than the slew limit (plus the 1 s plant lag)
    allc = [e for tr in (tr1, tr2, tr3) for t, e in tr]
    assert max(abs(b - a) for a, b in zip(allc, allc[1:])) <= s.SLEW_MIN_A_PER_S * 0.1 * 25 + 1e-9
    # direction changes are rare once settled (no dithering)
    tail = [e for t, e in tr3][-1500:]
    steps = [b - a for a, b in zip(tail, tail[1:]) if b != a]
    flips = sum(1 for a, b in zip(steps, steps[1:]) if a * b < 0)
    assert flips <= 12


def test_inverter_draw_is_covered():
    """An inverter discharging shows up as battery discharge: maintain supplies it."""
    ctl = SocController()
    d = None
    for i in range(200):
        d = ev(ctl, sched(80), inp(soc=82.0, batt=-12.0), MAINT, now=i / 10.0)
    assert d.net_current_a == -12.0 and d.current_a > 0.0


# ---- invariants -------------------------------------------------------------

weird = st.one_of(st.none(), st.booleans(), st.floats(allow_nan=True, allow_infinity=True),
                  st.integers(-10**6, 10**6), st.text(max_size=3))
reasons = st.sampled_from([w.REASON_MODE_OFF, w.REASON_OVERRIDE_ON, w.REASON_OVERRIDE_OFF,
                           w.REASON_SCHEDULE_OPEN, w.REASON_SCHEDULE_CLOSED,
                           w.REASON_NO_SCHEDULE, w.REASON_SCHEDULE_UNAVAILABLE,
                           w.REASON_CLOCK_INVALID])
step_st = st.tuples(
    st.floats(0.0, 20.0), reasons, st.one_of(weird, st.integers(0, 100)),
    weird, weird, weird, weird, weird, weird, weird, weird, weird, weird)


def _check(d, cap):
    for name in ("current_a", "target_soc", "min_soc", "soc", "net_current_a",
                 "target_net_current_a"):
        v = getattr(d, name)
        assert v is None or math.isfinite(v)
    assert d.action in (s.ACTION_LEGACY, s.ACTION_CHARGE, s.ACTION_MAINTAIN, s.ACTION_PARK)
    assert 0 <= d.state <= 8
    if d.current_a is not None:
        assert 0.0 <= d.current_a <= s._non_negative(cap)
    if d.action == s.ACTION_MAINTAIN:
        assert d.current_a is not None and d.maintaining
    assert (d.target_net_current_a == 0.0) == d.maintaining
    assert d.soc is None or 0 <= d.soc <= 100


@settings(max_examples=300, deadline=None)
@given(st.lists(step_st, min_size=1, max_size=40))
def test_invariants_random_inputs(steps):
    ctl = SocController()
    now = 0.0
    for (dt, reason, target, soc, batt, mn, elt, cap, sm, mm, sh, mh, em) in steps:
        now += dt
        ws = win(reason in (w.REASON_SCHEDULE_OPEN, w.REASON_OVERRIDE_ON), reason, target)
        cfg = SocSettings(sm, mm, sh, mh, em)  # type: ignore[arg-type]
        _check(ctl.evaluate(now, ws, SocInputs(soc, batt, mn, elt), cfg, cap), cap)


@settings(max_examples=200, deadline=None)
@given(st.lists(st.tuples(st.floats(0.0, 3.0), st.floats(-1000, 1000), st.floats(0, 200),
                          st.floats(0, 100)), min_size=1, max_size=100))
def test_invariants_regulator_bounds(steps):
    reg = s.NetCurrentRegulator()
    now = 0.0
    for dt, net, elt, cap in steps:
        now += dt
        cmd, _ = reg.step(now, net, cap, elt)
        assert math.isfinite(cmd) and 0.0 <= cmd <= cap


@settings(max_examples=100, deadline=None)
@given(st.floats(0, 100), st.integers(1, 20))
def test_invariant_full_target_never_reached(soc, h):
    d = ev(SocController(), sched(100), inp(soc=soc), SocSettings(scheduled_hysteresis=float(h)))
    assert d.state == s.STATE_MAINTENANCE_CHARGING


@settings(max_examples=100, deadline=None)
@given(st.lists(st.floats(0, 100), min_size=2, max_size=30), st.integers(1, 99))
def test_invariant_latch_consistent(socs, target):
    ctl = SocController()
    for i, soc in enumerate(socs):
        d = ev(ctl, sched(target), inp(soc=soc, min_soc=0.0), now=float(i))
        if soc <= target - 5:
            assert d.state == s.STATE_SCHEDULED_CHARGING
        if soc >= target:
            assert d.reason == s.REASON_TARGET_REACHED
