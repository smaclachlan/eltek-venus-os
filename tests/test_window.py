"""Tests for flatpack2.window. Naive local datetimes; DST is out of scope."""
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2"))

from flatpack2 import window as w
from flatpack2.window import ScheduleSlot, WindowController, next_change, slot_is_open

H = 3600
# 2026-12-14 is a Monday.
MON = datetime(2026, 12, 14)


def at(day_offset, hour, minute=0):
    """day_offset 0 = Monday 2026-12-14."""
    return MON + timedelta(days=day_offset, hours=hour, minutes=minute)


SUN, M, TU, WE, TH, F, SA, NEXT_SUN = -1, 0, 1, 2, 3, 4, 5, 6  # offsets from Monday


# ---------------------------------------------------------------- day encodings

@pytest.mark.parametrize("vday,offset", [(0, 6), (1, 0), (2, 1), (3, 2), (4, 3), (5, 4), (6, 5)])
def test_single_days(vday, offset):
    s = ScheduleSlot(vday, 10 * H, H)
    for o in range(7):
        assert slot_is_open(s, at(o, 10, 30)) == (o == offset)


def test_every_day():
    s = ScheduleSlot(7, 10 * H, H)
    assert all(slot_is_open(s, at(o, 10, 30)) for o in range(7))


def test_weekdays_and_weekend():
    wd = ScheduleSlot(8, 10 * H, H)
    we = ScheduleSlot(9, 10 * H, H)
    for o in range(7):  # Mon..Sun
        is_weekend = o >= 5
        assert slot_is_open(wd, at(o, 10, 30)) == (not is_weekend)
        assert slot_is_open(we, at(o, 10, 30)) == is_weekend


@pytest.mark.parametrize("day", [-1, -5, 10, 11, 12, 99])
def test_disabled_days(day):
    s = ScheduleSlot(day, 0, DAY := 24 * H)
    assert not any(slot_is_open(s, at(o, 5)) for o in range(7))
    assert DAY == 86400


def test_monthly_matches_first_of_month_only():
    s = ScheduleSlot(11, 10 * H, H)
    first = datetime(2027, 1, 1)
    assert slot_is_open(s, first + timedelta(hours=10, minutes=30))
    assert not slot_is_open(s, first + timedelta(days=1, hours=10, minutes=30))
    assert not slot_is_open(s, datetime(2026, 12, 31, 10, 30))
    assert slot_is_open(ScheduleSlot(10, 0, H), first + timedelta(minutes=30))  # >= 10 all monthly


def test_monthly_overnight_runs_into_the_second():
    s = ScheduleSlot(11, 23 * H, 6 * H)
    assert slot_is_open(s, datetime(2027, 1, 1, 23, 30))
    assert slot_is_open(s, datetime(2027, 1, 2, 4, 59))
    assert not slot_is_open(s, datetime(2027, 1, 2, 5, 0))
    assert not slot_is_open(s, datetime(2027, 1, 31, 23, 30))
    assert slot_is_open(s, datetime(2027, 3, 1, 23, 30))
    assert slot_is_open(s, datetime(2027, 3, 2, 1, 0))  # month ends differ: Feb has 28 days


def test_monthly_next_change_beyond_old_horizon():
    s = ScheduleSlot(11, 2 * H, 3 * H)
    now = datetime(2026, 12, 2, 12, 0)
    assert next_change([s], now) == datetime(2027, 1, 1, 2, 0)        # 30 days ahead
    assert next_change([s], datetime(2027, 1, 1, 3, 0)) == datetime(2027, 1, 1, 5, 0)
    assert next_change([s], datetime(2027, 1, 1, 5, 0)) == datetime(2027, 2, 1, 2, 0)


def test_monthly_controller_open_and_no_warning(caplog):
    caplog.set_level("WARNING")
    c = WindowController()
    c.set_schedule([ScheduleSlot(11, 0, H)])
    st = c.evaluate(datetime(2027, 1, 1, 0, 30))
    assert st.open and st.reason == w.REASON_SCHEDULE_OPEN
    assert not c.evaluate(datetime(2027, 1, 2, 0, 30)).open
    assert not caplog.records


def test_negative_day_stays_disabled():
    assert not slot_is_open(ScheduleSlot(-11, 0, H), datetime(2027, 1, 1, 0, 30))


def test_target_soc_first_open_slot_in_list_order():
    c = WindowController()
    c.set_schedule([ScheduleSlot(7, 20 * H, H, 90),      # closed at 10:30
                    ScheduleSlot(7, 10 * H, H, 70),      # first open
                    ScheduleSlot(7, 10 * H, 2 * H, 40)])
    st = c.evaluate(at(0, 10, 30))
    assert st.open and st.target_soc == 70
    c.set_schedule([ScheduleSlot(7, 10 * H, H, 40), ScheduleSlot(7, 10 * H, H, 70)])
    assert c.evaluate(at(0, 10, 30)).target_soc == 40


def test_target_soc_default_and_clamp():
    c = WindowController()
    for soc, want in ((None, 100), (150, 100), (-5, 0), (0, 0), (55, 55), ("x", 100),
                      (True, 100), (55.5, 100)):
        c.set_schedule([ScheduleSlot(7, 0, 24 * H, soc)])
        assert c.evaluate(at(0, 1)).target_soc == want, soc
    c.set_schedule([ScheduleSlot(7, 0, 24 * H)])
    assert c.evaluate(at(0, 1)).target_soc == 100


def test_target_soc_only_when_schedule_open():
    c = WindowController()
    c.set_schedule([ScheduleSlot(7, 10 * H, H, 60)])
    assert c.evaluate(at(0, 12)).target_soc is None           # closed
    c.set_override(w.OVERRIDE_ON)
    assert c.evaluate(at(0, 12)).target_soc is None           # override
    c.set_override(w.OVERRIDE_AUTO)
    c.set_mode_on(False)
    assert c.evaluate(at(0, 10, 30)).target_soc is None       # mode off
    assert ScheduleSlot(7, 0, H).soc == 100 and ScheduleSlot(7, 0, H).allow_discharge == 0


@pytest.mark.parametrize("dur", [0, -60])
def test_non_positive_duration_disabled(dur):
    assert not slot_is_open(ScheduleSlot(7, 0, dur), at(0, 0, 30))


def test_start_taken_modulo_24h_like_victron():
    # schedule.py: Start % 86400, so 25 h means 01:00 and -1 h means 23:00.
    assert slot_is_open(ScheduleSlot(7, 25 * H, H), at(0, 1, 30))
    assert not slot_is_open(ScheduleSlot(7, 25 * H, H), at(0, 2, 30))
    assert slot_is_open(ScheduleSlot(7, -H, 2 * H), at(0, 23, 30))
    assert next_change([ScheduleSlot(7, 25 * H, H)], at(0, 0)) == at(0, 1)


def test_boundaries_start_inclusive_end_exclusive():
    s = ScheduleSlot(7, 10 * H, 2 * H)
    assert not slot_is_open(s, at(0, 9, 59))
    assert slot_is_open(s, at(0, 10))
    assert slot_is_open(s, at(0, 11, 59))
    assert not slot_is_open(s, at(0, 12))


def test_duration_over_24h_clamped():
    s = ScheduleSlot(M + 1, 10 * H, 100 * H)  # Monday only
    assert slot_is_open(s, at(0, 20))
    assert slot_is_open(s, at(1, 9, 59))
    assert not slot_is_open(s, at(1, 10))
    assert not slot_is_open(s, at(2, 5))


# ---------------------------------------------------------------- midnight crossing

def test_sunday_23h_6h_open_monday_morning():
    s = ScheduleSlot(0, 23 * H, 6 * H)
    assert slot_is_open(s, at(SUN, 23, 30))
    assert slot_is_open(s, at(M, 3))
    assert not slot_is_open(s, at(M, 5))
    assert not slot_is_open(s, at(M, 23, 30))  # Monday evening: not a Sunday start
    assert not slot_is_open(s, at(M, 3).replace(day=15))  # Tuesday 03:00


def test_weekday_slot_friday_into_saturday():
    s = ScheduleSlot(8, 23 * H, 6 * H)
    assert slot_is_open(s, at(F, 23, 30))
    assert slot_is_open(s, at(SA, 2))
    assert not slot_is_open(s, at(SA, 23, 30))  # Saturday start not a weekday
    assert not slot_is_open(s, at(NEXT_SUN, 2))  # Saturday didn't start one
    assert slot_is_open(s, at(TU, 2))            # Monday night started


def test_weekend_slot_sunday_into_monday():
    s = ScheduleSlot(9, 22 * H, 6 * H)
    assert slot_is_open(s, at(NEXT_SUN, 23))
    assert slot_is_open(s, at(NEXT_SUN + 1, 3))  # Monday 03:00
    assert not slot_is_open(s, at(NEXT_SUN + 1, 4, 30))
    assert slot_is_open(s, at(SA + 1, 1))        # Sat 22:00 -> Sunday 01:00 (offset 6)
    assert not slot_is_open(s, at(F, 23))
    assert not slot_is_open(s, at(SA, 1))        # Friday start, not weekend


def test_full_day_slot_no_gap():
    s = ScheduleSlot(7, 0, 24 * H)
    assert slot_is_open(s, at(0, 0))
    assert slot_is_open(s, at(0, 23, 59))


# ---------------------------------------------------------------- next_change

def test_next_change_basic():
    s = [ScheduleSlot(7, 2 * H, 6 * H)]
    assert next_change(s, at(0, 1)) == at(0, 2)
    assert next_change(s, at(0, 2)) == at(0, 8)
    assert next_change(s, at(0, 9)) == at(1, 2)


def test_next_change_none_cases():
    assert next_change([], at(0, 1)) is None
    assert next_change([ScheduleSlot(-1, 0, H)], at(0, 1)) is None
    assert next_change([ScheduleSlot(7, 0, 24 * H)], at(0, 1)) is None  # always open


def test_next_change_overlapping_merges():
    s = [ScheduleSlot(7, 2 * H, 4 * H), ScheduleSlot(7, 4 * H, 4 * H)]  # 02-06, 04-08
    assert next_change(s, at(0, 3)) == at(0, 8)
    assert next_change(s, at(0, 1)) == at(0, 2)


def test_next_change_adjacent_slots_no_gap():
    s = [ScheduleSlot(7, 2 * H, 2 * H), ScheduleSlot(7, 4 * H, 2 * H)]
    assert next_change(s, at(0, 3)) == at(0, 6)


def test_next_change_across_midnight_and_weekly():
    s = [ScheduleSlot(0, 23 * H, 6 * H)]  # Sunday only
    assert next_change(s, at(M, 12)) == at(NEXT_SUN, 23)
    assert next_change(s, at(NEXT_SUN, 23, 30)) == at(NEXT_SUN + 1, 5)


def test_next_change_horizon():
    # Monday-only slot, asked just after it starts: closes in <8d; asked at
    # Monday 10:00:01 for a slot ending 10:00 one week on is still found.
    s = [ScheduleSlot(1, 9 * H, H)]
    assert next_change(s, at(0, 10, 0)) == at(7, 9)


# ---------------------------------------------------------------- controller

DEFAULT_SLOTS = (ScheduleSlot(7, 2 * H, 6 * H),)


def ctl(slots=DEFAULT_SLOTS):
    c = WindowController()
    c.set_schedule(None if slots is None else list(slots))
    return c


OPEN_T = at(0, 3)
CLOSED_T = at(0, 12)


def test_schedule_open_and_closed():
    c = ctl()
    s = c.evaluate(OPEN_T)
    assert (s.open, s.reason, s.next_change) == (True, "schedule_open", at(0, 8))
    s = c.evaluate(CLOSED_T)
    assert (s.open, s.reason, s.next_change) == (False, "schedule_closed", at(1, 2))


def test_mode_off_beats_override_on():
    c = ctl()
    c.set_override(1, None)
    c.set_mode_on(False)
    s = c.evaluate(OPEN_T)
    assert (s.open, s.reason) == (False, "mode_off")


def test_override_on_and_off():
    c = ctl()
    c.set_override(1, None)
    s = c.evaluate(CLOSED_T)
    assert (s.open, s.reason, s.override_mode) == (True, "override_on", 1)
    c.set_override(2, None)
    s = c.evaluate(OPEN_T)
    assert (s.open, s.reason, s.override_mode) == (False, "override_off", 2)


def test_override_expiry_reverts_and_reports():
    c = ctl()
    exp = at(0, 13)
    c.set_override(1, exp)
    s = c.evaluate(at(0, 12, 59))
    assert s.open and s.reason == "override_on" and s.override_expires == exp
    assert s.next_change == exp
    s = c.evaluate(exp)
    assert s.reason == "schedule_closed" and s.override_mode == 0
    assert s.override_expires is None
    s2 = c.evaluate(exp + timedelta(seconds=1))
    assert s2.override_mode == 0


def test_override_expiry_reverts_even_when_mode_off():
    c = ctl()
    c.set_override(1, at(0, 1))
    c.set_mode_on(False)
    assert c.evaluate(at(0, 2)).override_mode == 0


def test_set_override_auto_clears_expiry_and_validates():
    c = ctl()
    c.set_override(0, at(5, 0))
    assert c.evaluate(OPEN_T).override_expires is None
    with pytest.raises(ValueError):
        c.set_override(3, None)


def test_schedule_unknown_parks_and_is_the_initial_state():
    fresh = WindowController()
    s = fresh.evaluate(OPEN_T)
    assert (s.open, s.reason, s.next_change) == (False, "schedule_unavailable", None)
    c = ctl(None)
    assert c.evaluate(OPEN_T).reason == "schedule_unavailable"
    c.set_schedule([])                               # now known and empty
    assert c.evaluate(OPEN_T).reason == "no_schedule"
    c.set_schedule(None)                             # lost again (restart)
    assert not c.evaluate(OPEN_T).open


def test_override_and_mode_beat_unknown_schedule():
    c = ctl(None)
    c.set_override(1, None)
    s = c.evaluate(CLOSED_T)
    assert (s.open, s.reason) == (True, "override_on")
    c.set_override(0, None)
    c.set_mode_on(False)
    assert c.evaluate(CLOSED_T).reason == "mode_off"


@pytest.mark.parametrize("slots", [[], [ScheduleSlot(-1, 0, H)], [ScheduleSlot(7, 0, 0)]])
def test_no_enabled_slot_parks_and_an_override_charges(slots):
    c = ctl(slots)
    s = c.evaluate(CLOSED_T)
    assert (s.open, s.reason, s.next_change) == (False, "no_schedule", None)
    c.set_override(1, None)
    assert c.evaluate(CLOSED_T).open


def test_implausible_clock_closes_the_schedule_but_not_an_override():
    c = ctl()
    s = c.evaluate(datetime(1970, 1, 1, 3, 0))
    assert (s.open, s.reason) == (False, "clock_invalid")
    c.set_override(1, None)
    assert c.evaluate(datetime(1970, 1, 1, 3, 0)).reason == "override_on"
    c.set_override(0, None)
    c.set_mode_on(False)
    assert c.evaluate(datetime(1970, 1, 1, 3, 0)).reason == "mode_off"
