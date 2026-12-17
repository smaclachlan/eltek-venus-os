"""Tests for flatpack2.window. Naive local datetimes; DST is out of scope."""
import os
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2"))

from flatpack2 import window as w
from flatpack2.window import ScheduleSlot, WindowConfig, WindowController, next_change, slot_is_open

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


def test_monthly_logged_once(caplog):
    w._warned_days.discard(10)
    caplog.set_level("WARNING")
    for _ in range(3):
        slot_is_open(ScheduleSlot(10, 0, H), at(0, 0, 30))
    assert len([r for r in caplog.records if "monthly" in r.message]) == 1


@pytest.mark.parametrize("dur", [0, -60])
def test_non_positive_duration_disabled(dur):
    assert not slot_is_open(ScheduleSlot(7, 0, dur), at(0, 0, 30))


def test_bad_start_disabled():
    assert not slot_is_open(ScheduleSlot(7, -1, H), at(0, 1))
    assert not slot_is_open(ScheduleSlot(7, 86400, H), at(0, 1))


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

def ctl(slots=None, **cfg):
    c = WindowController(WindowConfig(**cfg))
    c.set_schedule(slots if slots is not None else [ScheduleSlot(7, 2 * H, 6 * H)])
    return c


OPEN_T = at(0, 3)
CLOSED_T = at(0, 12)


def test_schedule_open_and_closed():
    c = ctl()
    s = c.evaluate(OPEN_T)
    assert (s.open, s.reason, s.swap_eeprom, s.next_change) == (True, "schedule_open", False,
                                                                at(0, 8))
    s = c.evaluate(CLOSED_T)
    assert (s.open, s.reason, s.swap_eeprom, s.next_change) == (False, "schedule_closed", True,
                                                                at(1, 2))


def test_mode_off_beats_override_on():
    c = ctl()
    c.set_override(1, None)
    c.set_mode_on(False)
    s = c.evaluate(OPEN_T)
    assert (s.open, s.reason, s.swap_eeprom) == (False, "mode_off", True)


def test_override_on_and_off():
    c = ctl()
    c.set_override(1, None)
    s = c.evaluate(CLOSED_T)
    assert (s.open, s.reason, s.swap_eeprom, s.override_mode) == (True, "override_on", False, 1)
    c.set_override(2, None)
    s = c.evaluate(OPEN_T)
    assert (s.open, s.reason, s.swap_eeprom, s.override_mode) == (False, "override_off", True, 2)


def test_override_expiry_reverts_and_reports():
    c = ctl()
    exp = at(0, 13)
    c.set_override(1, exp)
    s = c.evaluate(at(0, 12, 59))
    assert s.open and s.reason == "override_on" and s.override_expires == exp
    assert s.next_change == exp and not s.override_reverted
    s = c.evaluate(exp)
    assert s.reason == "schedule_closed" and s.override_mode == 0 and s.override_reverted
    assert s.override_expires is None
    s2 = c.evaluate(exp + timedelta(seconds=1))
    assert not s2.override_reverted and s2.override_mode == 0


def test_override_expiry_reverts_even_when_mode_off():
    c = ctl()
    c.set_override(1, at(0, 1))
    c.set_mode_on(False)
    assert c.evaluate(at(0, 2)).override_reverted


def test_set_override_auto_clears_expiry_and_validates():
    c = ctl()
    c.set_override(0, at(5, 0))
    assert c.evaluate(OPEN_T).override_expires is None
    with pytest.raises(ValueError):
        c.set_override(3, None)


def test_soc_target():
    c = ctl()
    c.set_scheduled_charge(0)
    s = c.evaluate(OPEN_T)
    assert (s.open, s.reason, s.swap_eeprom) == (False, "soc_target", False)
    c.set_scheduled_charge(1)
    assert c.evaluate(OPEN_T).open
    c.set_scheduled_charge(None)
    assert c.evaluate(OPEN_T).open
    # outside the window ScheduledCharge==0 is just schedule_closed
    c.set_scheduled_charge(0)
    assert c.evaluate(CLOSED_T).reason == "schedule_closed"


def test_soc_target_ignored_when_disabled_and_by_override():
    c = ctl(respect_ess_soc_target=False)
    c.set_scheduled_charge(0)
    assert c.evaluate(OPEN_T).reason == "schedule_open"
    c2 = ctl()
    c2.set_scheduled_charge(0)
    c2.set_override(1, None)
    assert c2.evaluate(OPEN_T).reason == "override_on"


@pytest.mark.parametrize("slots", [[], [ScheduleSlot(-1, 0, H)], [ScheduleSlot(7, 0, 0)],
                                   [ScheduleSlot(11, 0, H)]])
def test_no_schedule_policy(slots):
    on = ctl(slots)
    s = on.evaluate(CLOSED_T)
    assert (s.open, s.reason, s.swap_eeprom, s.next_change) == (True, "no_schedule", False, None)
    off = ctl(slots, no_schedule_policy="off")
    s = off.evaluate(CLOSED_T)
    assert (s.open, s.reason, s.swap_eeprom) == (False, "no_schedule", True)
    off.set_override(1, None)
    assert off.evaluate(CLOSED_T).open


def test_invalid_policy_rejected():
    with pytest.raises(ValueError):
        WindowConfig(no_schedule_policy="maybe")


def test_swap_truth_table():
    def run(swap, setup, now):
        c = ctl(eeprom_swap=swap)
        setup(c)
        return c.evaluate(now)

    cases = [
        (lambda c: c.set_mode_on(False), OPEN_T, "mode_off", True),
        (lambda c: c.set_override(2, None), OPEN_T, "override_off", True),
        (lambda c: None, CLOSED_T, "schedule_closed", True),
        (lambda c: c.set_scheduled_charge(0), OPEN_T, "soc_target", False),
        (lambda c: c.set_override(1, None), CLOSED_T, "override_on", False),
        (lambda c: None, OPEN_T, "schedule_open", False),
    ]
    for setup, now, reason, swap_expected in cases:
        s = run(True, setup, now)
        assert s.reason == reason and s.swap_eeprom is swap_expected
        assert run(False, setup, now).swap_eeprom is False
    s = ctl([], no_schedule_policy="off").evaluate(CLOSED_T)
    assert s.swap_eeprom is True
    assert ctl([], no_schedule_policy="off", eeprom_swap=False).evaluate(CLOSED_T).swap_eeprom \
        is False
