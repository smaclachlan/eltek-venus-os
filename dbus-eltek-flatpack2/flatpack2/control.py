"""Control policy: DVCC link + charge window -> (voltage, current, park).

Pure: no IO, no clock (time is injected), no dbus. See docs/ARCHITECTURE.md
section 2 and the safety invariants in section 7.

The shelf charges only on a fresh DVCC link (voltage and current) inside an
open charge window. Everything else parks it: a closed window, a lost or
never-received link, or a decided current of ~0 A (with hysteresis).

Invariants enforced by ``ControlPolicy.decide`` for *any* input (including
NaN, inf, None and negative numbers):

* output voltage is within ``[MIN_VOLTAGE_V, limits.max_voltage_v]``
  (``MIN_VOLTAGE_V`` is ``protocol.VOLTAGE_MIN_V``, the single floor)
* output current is within ``[0, limits.max_current_a]``
* no NaN/inf is ever returned
"""
import logging
import math
from dataclasses import dataclass
from typing import Optional, Tuple

from . import protocol
from .soc import ACTION_LEGACY, ACTION_MAINTAIN, ACTION_PARK, SocDirective
from .window import WindowState

log = logging.getLogger(__name__)

#: Lowest voltage the driver ever commands (below any LFP/Li bank's resting
#: voltage, so the rectifiers source ~0 A): protocol.VOLTAGE_MIN_V.
MIN_VOLTAGE_V = protocol.VOLTAGE_MIN_V

SOURCE_DVCC = "dvcc"
#: Waiting for DVCC's first write after start (no fault yet).
SOURCE_STARTUP = "startup"
#: The DVCC link is stale, was never received after the startup grace, or has a
#: current but no voltage.
SOURCE_DVCC_LOST = "dvcc_lost"
#: The decided total current stayed at/below ``park_below_a`` for ``park_hold_s``.
SOURCE_ZERO_CURRENT = "zero_current"

# /State values published (Victron charger state numbering).
STATE_OFF = 0
STATE_FAULT = 2
STATE_EXTERNAL_CONTROL = 252

#: ErrorCode while the DVCC link is lost. There is no "remote control link
#: lost" code in the Venus dbus wiki; 67 "BMS connection lost" is the closest.
ERROR_LINK_LOST = 67
ERROR_NONE = 0


@dataclass(frozen=True)
class Limits:
    max_voltage_v: float = 53.5
    max_current_a: float = 100.0
    #: DVCC rewrites /Link/ChargeCurrent at least every 60 s; give up after this.
    link_timeout_s: float = 90.0
    #: After start, wait this long for DVCC's first write before reporting a fault.
    startup_grace_s: float = 60.0
    #: Off by default. A DVCC limit of ~0 A (some BMSs, e.g. Pylontech, ask for it
    #: at full and repeatedly while balancing) is then passed on, and the shelf's 0.1 A
    #: per-unit floor keeps the rectifiers in regulation. When on, a decision
    #: whose total current is <= park_below_a for park_hold_s parks the shelf; it
    #: is released once the decision is >= release_above_a and the shelf has been
    #: parked for park_min_s (stops cycling).
    park_on_zero_current: bool = False
    park_below_a: float = 0.5
    park_hold_s: float = 10.0
    release_above_a: float = 1.0
    park_min_s: float = 60.0

    def validate(self) -> None:
        """Raise ValueError if the limits are unsafe or inconsistent."""
        for name in ("max_voltage_v", "max_current_a", "link_timeout_s", "startup_grace_s",
                     "park_below_a", "park_hold_s", "release_above_a", "park_min_s"):
            if not _finite(getattr(self, name)):
                raise ValueError(f"{name} must be a finite number")
        if self.max_voltage_v < MIN_VOLTAGE_V:
            raise ValueError(f"max_voltage_v must be >= {MIN_VOLTAGE_V}")
        if self.max_current_a < 0 or self.startup_grace_s < 0:
            raise ValueError("max_current_a and startup_grace_s must be >= 0")
        if self.link_timeout_s <= 0:
            raise ValueError("link_timeout_s must be > 0")
        if self.park_below_a < 0 or self.park_hold_s < 0 or self.park_min_s < 0:
            raise ValueError("park_below_a, park_hold_s and park_min_s must be >= 0")
        if self.release_above_a <= self.park_below_a:
            raise ValueError("release_above_a must be > park_below_a (hysteresis)")


@dataclass(frozen=True)
class Decision:
    voltage_v: float
    current_a: float
    #: 'dvcc' when charging; otherwise why the shelf is parked: a window reason
    #: (mode_off, override_off, schedule_closed, schedule_unavailable,
    #: no_schedule, clock_invalid), 'startup', 'dvcc_lost' or 'zero_current'.
    source: str
    state: int
    error_code: int = ERROR_NONE
    #: Units must be parked (no current allocated).
    park: bool = False


def _finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


class ControlPolicy:
    def __init__(self, limits: Limits) -> None:
        limits.validate()
        self.limits = limits
        self._link_voltage = None  # type: Optional[float]
        self._link_current = None  # type: Optional[float]
        self._link_seen_at = None  # type: Optional[float]
        self._started_at = None  # type: Optional[float]
        self._low_since = None  # type: Optional[float]
        self._zero_parked = False
        self._parked_at = 0.0

    def update_link(self, charge_voltage: Optional[float], charge_current: Optional[float],
                    now: float) -> None:
        """Record a DVCC write. Every write with at least one valid value
        refreshes the link timestamp, even if the value is unchanged. Invalid
        (None/NaN/inf) components are ignored; the last valid one is retained."""
        if not _finite(now):
            return
        seen = False
        if _finite(charge_voltage):
            self._link_voltage = float(charge_voltage)  # type: ignore[arg-type]
            seen = True
        if _finite(charge_current):
            self._link_current = max(0.0, float(charge_current))  # type: ignore[arg-type]
            seen = True
        if seen:
            self._link_seen_at = now

    def link_active(self, now: float) -> bool:
        """True if DVCC has written within ``link_timeout_s``. Independent of
        the charge window (DVCC keeps writing while parked)."""
        if self._link_seen_at is None or not _finite(now):
            return False
        return now - self._link_seen_at <= self.limits.link_timeout_s

    def _park(self, source: str, state: int = STATE_OFF, error: int = ERROR_NONE) -> Decision:
        return Decision(MIN_VOLTAGE_V, 0.0, source, state, error, park=True)

    def _dvcc_output(self, now: float,
                     user_current_limit: float) -> Optional[Tuple[float, float]]:
        """``(volts, amps)`` DVCC allows now, clamped to the limits and the user
        limit; ``None`` if the link is not usable."""
        if not (self.link_active(now) and self._link_voltage is not None
                and self._link_current is not None):
            return None
        lim = self.limits
        user = max(0.0, float(user_current_limit)) if _finite(user_current_limit) \
            else lim.max_current_a
        amps = _clamp(min(self._link_current, user), 0.0, lim.max_current_a)
        volts = _clamp(self._link_voltage, MIN_VOLTAGE_V, lim.max_voltage_v)
        return volts, amps

    def current_cap(self, now: float, user_current_limit: float) -> Optional[float]:
        """The DVCC current ``decide`` would use now (``None``: link not usable)."""
        out = self._dvcc_output(now, user_current_limit)
        return None if out is None else out[1]

    def decide(self, now: float, user_current_limit: float, window: WindowState,
               soc: Optional[SocDirective] = None) -> Decision:
        """``soc`` (if not ``None`` and not legacy) replaces the window's open
        flag: charge/maintain run the DVCC path, park parks with the SOC reason."""
        if self._started_at is None and _finite(now):
            self._started_at = now
        maintain = False
        if soc is None or soc.action == ACTION_LEGACY:
            is_open, why = window.open, window.reason
        else:
            is_open, why = soc.action != ACTION_PARK, soc.reason
            maintain = soc.action == ACTION_MAINTAIN
        if not is_open:
            self._low_since = None      # the zero-current timer only runs while open
            return self._park(why)

        out = self._dvcc_output(now, user_current_limit)
        if out is None:
            self._low_since = None
            if (self._started_at is not None and _finite(now)
                    and now - self._started_at <= self.limits.startup_grace_s):
                return self._park(SOURCE_STARTUP)
            return self._park(SOURCE_DVCC_LOST, STATE_FAULT, ERROR_LINK_LOST)

        volts, amps = out
        if maintain:
            # The regulator's command, never above what DVCC allows; it may
            # legitimately be ~0, so the zero-current rule does not apply.
            wanted = soc.current_a  # type: ignore[union-attr]
            amps = min(amps, max(0.0, wanted) if _finite(wanted) else 0.0)
            self._low_since = None
            return Decision(volts, amps, SOURCE_DVCC, STATE_EXTERNAL_CONTROL)
        d = Decision(volts, amps, SOURCE_DVCC, STATE_EXTERNAL_CONTROL)
        return self._zero_current_rule(d, now) if self.limits.park_on_zero_current else d

    def _zero_current_rule(self, d: Decision, now: float) -> Decision:
        """Park while the decided current is ~0, with hysteresis and a minimum dwell."""
        lim = self.limits
        if not _finite(now):
            return d
        if self._zero_parked:
            if d.current_a >= lim.release_above_a and now - self._parked_at >= lim.park_min_s:
                self._zero_parked = False
                self._low_since = None
                return d
        else:
            if d.current_a > lim.park_below_a:
                self._low_since = None
                return d
            if self._low_since is None:
                self._low_since = now
            if now - self._low_since < lim.park_hold_s:
                return d
            self._zero_parked = True
            self._parked_at = now
        return self._park(SOURCE_ZERO_CURRENT)
