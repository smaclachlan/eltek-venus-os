"""Charge-window evaluation: ESS schedule slots, external override, mode.

Pure: no IO, no D-Bus, no clock (``now`` is injected). See
docs/ARCHITECTURE.md section 2.

All datetimes are *naive local* wall-clock times (Venus local time). DST
transitions are deliberately not handled: a window may be an hour early or
late on the two changeover days a year.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import List, Optional

DAY_SECONDS = 86400
# Monthly slots (the 1st) need a horizon longer than a month.
HORIZON = timedelta(days=32)

# Victron schedule day encoding.
DAY_EVERY = 7
DAY_WEEKDAYS = 8
DAY_WEEKEND = 9
DAY_MONTHLY = 10  # day >= 10 = monthly, on the 1st (gui-v2 writes 11)

DEFAULT_SOC = 100

OVERRIDE_AUTO = 0
OVERRIDE_ON = 1
OVERRIDE_OFF = 2

REASON_MODE_OFF = "mode_off"
REASON_OVERRIDE_ON = "override_on"
REASON_OVERRIDE_OFF = "override_off"
REASON_SCHEDULE_OPEN = "schedule_open"
REASON_SCHEDULE_CLOSED = "schedule_closed"
REASON_NO_SCHEDULE = "no_schedule"
REASON_SCHEDULE_UNAVAILABLE = "schedule_unavailable"
REASON_CLOCK_INVALID = "clock_invalid"

#: Wall clock (naive local time) below which the date is not trusted (no NTP
#: yet after boot): the schedule is then treated as closed.
MIN_VALID_YEAR = 2025


@dataclass(frozen=True)
class ScheduleSlot:
    day: int
    start_s: int      # seconds after local midnight
    duration_s: int
    soc: int = DEFAULT_SOC          # ESS target SOC for the window (>= 100: until it ends)
    allow_discharge: int = 0


@dataclass(frozen=True)
class WindowState:
    open: bool
    reason: str
    next_change: Optional[datetime] = None
    override_mode: int = OVERRIDE_AUTO
    override_expires: Optional[datetime] = None
    #: SOC target of the first open slot; only set when reason is schedule_open.
    target_soc: Optional[int] = None


def _day_matches(day: int, d: date) -> bool:
    """Does schedule day code ``day`` select calendar date ``d``?"""
    vday = (d.weekday() + 1) % 7  # Victron weekday, Sunday=0 .. Saturday=6
    if 0 <= day <= 6:
        return day == vday
    if day == DAY_EVERY:
        return True
    if day == DAY_WEEKDAYS:
        return 1 <= vday <= 5
    if day == DAY_WEEKEND:
        return vday in (0, 6)
    if day >= DAY_MONTHLY:
        return d.day == 1
    return False


def _valid(slot: ScheduleSlot) -> bool:
    return (isinstance(slot.day, int) and isinstance(slot.start_s, int)
            and isinstance(slot.duration_s, int)
            and slot.day >= 0 and slot.duration_s > 0)


def _start_s(slot: ScheduleSlot) -> int:
    """Victron's schedule.py takes Start modulo 24 h."""
    return slot.start_s % DAY_SECONDS


def slot_enabled(slot: ScheduleSlot) -> bool:
    """True if the slot can ever open (valid day, start, positive duration)."""
    return _valid(slot)


def slot_is_open(slot: ScheduleSlot, now: datetime) -> bool:
    if not slot_enabled(slot):
        return False
    dur = timedelta(seconds=min(slot.duration_s, DAY_SECONDS))
    # A window lasts at most 24 h, so it started today or yesterday.
    for back in (0, 1):
        d = now.date() - timedelta(days=back)
        if not _day_matches(slot.day, d):
            continue
        start = datetime(d.year, d.month, d.day) + timedelta(seconds=_start_s(slot))
        if start <= now < start + dur:
            return True
    return False


def slot_target_soc(slot: ScheduleSlot) -> int:
    """The slot's target SOC clamped to 0..100; anything not an int -> 100."""
    v = slot.soc
    if isinstance(v, bool) or not isinstance(v, int):
        return DEFAULT_SOC
    return max(0, min(100, v))


def _any_open(slots: List[ScheduleSlot], now: datetime) -> bool:
    return any(slot_is_open(s, now) for s in slots)


def next_change(slots: List[ScheduleSlot], now: datetime) -> Optional[datetime]:
    """Next time the combined open/closed state flips, within HORIZON, else None."""
    live = [s for s in slots if slot_enabled(s)]
    if not live:
        return None
    cands = set()
    base = now.date()
    for off in range(-1, HORIZON.days + 2):
        d = base + timedelta(days=off)
        midnight = datetime(d.year, d.month, d.day)
        for s in live:
            if not _day_matches(s.day, d):
                continue  # edges only come from days the slot starts on
            start = midnight + timedelta(seconds=_start_s(s))
            end = start + timedelta(seconds=min(s.duration_s, DAY_SECONDS))
            for t in (start, end):
                if now < t <= now + HORIZON:
                    cands.add(t)
    current = _any_open(live, now)
    for t in sorted(cands):
        if _any_open(live, t) != current:
            return t
    return None


class WindowController:
    def __init__(self) -> None:
        #: None = unknown/unreadable (parks); a list = the slots read (may be empty).
        self._slots = None  # type: Optional[List[ScheduleSlot]]
        self._override = OVERRIDE_AUTO
        self._expires = None  # type: Optional[datetime]
        self._mode_on = True

    def set_schedule(self, slots: Optional[List[ScheduleSlot]]) -> None:
        """``None`` = the schedule is unknown (settings missing/unreadable, a
        restart): the window parks. A list (possibly empty) is the schedule."""
        self._slots = None if slots is None else list(slots)

    def set_override(self, mode: int, expires_at: Optional[datetime] = None) -> None:
        if isinstance(mode, bool) or mode not in (OVERRIDE_AUTO, OVERRIDE_ON, OVERRIDE_OFF):
            raise ValueError("override mode must be 0, 1 or 2")
        self._override = int(mode)
        self._expires = expires_at if mode != OVERRIDE_AUTO else None

    def set_mode_on(self, on: bool) -> None:
        self._mode_on = bool(on)

    def evaluate(self, now: datetime) -> WindowState:
        if (self._override != OVERRIDE_AUTO and self._expires is not None
                and now >= self._expires):
            self._override, self._expires = OVERRIDE_AUTO, None
        ov, exp = self._override, self._expires

        def state(open_: bool, reason: str, nxt: Optional[datetime],
                  target_soc: Optional[int] = None) -> WindowState:
            return WindowState(open_, reason, nxt, ov, exp, target_soc)

        if not self._mode_on:
            return state(False, REASON_MODE_OFF, None)
        if ov == OVERRIDE_ON:
            return state(True, REASON_OVERRIDE_ON, exp)
        if ov == OVERRIDE_OFF:
            return state(False, REASON_OVERRIDE_OFF, exp)
        if self._slots is None:
            # Never fall back to "no schedule": an unknown schedule parks.
            return state(False, REASON_SCHEDULE_UNAVAILABLE, None)
        live = [s for s in self._slots if slot_enabled(s)]
        if not live:
            return state(False, REASON_NO_SCHEDULE, None)
        if now.year < MIN_VALID_YEAR:
            # Overrides and /Mode off do not need the clock; the schedule does.
            return state(False, REASON_CLOCK_INVALID, None)
        nxt = next_change(live, now)
        if not _any_open(live, now):
            return state(False, REASON_SCHEDULE_CLOSED, nxt)
        first = next(s for s in live if slot_is_open(s, now))  # list order, as Victron
        return state(True, REASON_SCHEDULE_OPEN, nxt, slot_target_soc(first))
