"""Control policy: DVCC / standalone / fallback / off -> (voltage, current).

Pure: no IO, no clock (time is injected), no dbus. See docs/ARCHITECTURE.md
section 3.4 and the safety invariants in section 4.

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
from typing import Optional

from . import protocol
from .window import WindowState

log = logging.getLogger(__name__)

#: Lowest voltage the driver ever commands (below any LFP/Li bank's resting
#: voltage, so the rectifiers source ~0 A). The single floor: protocol.VOLTAGE_MIN_V
#: (upstream's ``voltage_min``; 43.5 V is not bench-verified).
MIN_VOLTAGE_V = protocol.VOLTAGE_MIN_V

SOURCE_DVCC = "dvcc"
SOURCE_STANDALONE = "standalone"
SOURCE_FALLBACK = "fallback"
SOURCE_OFF = "off"
SOURCE_STARTUP = "startup"
#: DVCC wrote /Link/ChargeCurrent but never /Link/ChargeVoltage: the voltage is
#: the fallback voltage. Visible in /Control/Source; /ErrorCode stays 0.
SOURCE_DVCC_NO_VOLTAGE = "dvcc_no_voltage"
#: The decided total current stayed at/below ``park_below_a`` for ``park_hold_s``.
SOURCE_ZERO_CURRENT = "zero_current"

#: Minimum spacing of the dvcc_no_voltage warning.
NO_VOLTAGE_WARN_S = 60.0

# /State values published for each source (Victron charger state numbering).
STATE_OFF = 0
STATE_FAULT = 2
STATE_BULK = 3
STATE_EXTERNAL_CONTROL = 252

#: ErrorCode published while in fallback (DVCC link lost). There is no
#: "remote control link lost" code in the Venus dbus wiki ErrorCode lists
#: (https://github.com/victronenergy/venus/wiki/dbus, solar charger and
#: com.victronenergy.charger sections); 67 "BMS connection lost" (charger list)
#: is the closest documented meaning: the BMS-driven DVCC link is gone.
ERROR_LINK_LOST = 67
ERROR_NONE = 0


@dataclass(frozen=True)
class Limits:
    max_voltage_v: float = 53.5
    ovp_voltage_v: float = 55.5
    max_current_a: float = 100.0
    off_voltage_v: float = MIN_VOLTAGE_V
    off_current_a: float = 0.0
    fallback_voltage_v: float = 52.0
    #: 0 A: with no DVCC limit the shelf parks (see park_below_a) instead of
    #: charging at an invented current.
    fallback_current_a: float = 0.0
    standalone_allowed: bool = False
    standalone_voltage_v: float = 52.0
    standalone_current_a: float = 10.0
    link_timeout_s: float = 90.0
    #: After start, wait this long for DVCC's first write before reporting the
    #: link as lost. Fallback values are used meanwhile, without the fault.
    startup_grace_s: float = 60.0
    #: Zero-current parking with hysteresis: a decision whose total current is
    #: <= park_below_a for park_hold_s parks the shelf (source ``zero_current``);
    #: it is released once the decision is >= release_above_a. The startup grace
    #: and fallback currents default to 0 A, so they park via this rule.
    park_below_a: float = 0.5
    park_hold_s: float = 10.0
    release_above_a: float = 1.0

    def validate(self) -> None:
        """Raise ValueError if the limits are unsafe or inconsistent."""
        for name in ("max_voltage_v", "ovp_voltage_v", "max_current_a", "off_voltage_v",
                     "off_current_a", "fallback_voltage_v", "fallback_current_a",
                     "standalone_voltage_v", "standalone_current_a", "link_timeout_s",
                     "startup_grace_s", "park_below_a", "park_hold_s", "release_above_a"):
            if not _finite(getattr(self, name)):
                raise ValueError(f"{name} must be a finite number")
        if self.max_voltage_v < MIN_VOLTAGE_V:
            raise ValueError(f"max_voltage_v must be >= {MIN_VOLTAGE_V}")
        if self.ovp_voltage_v < self.max_voltage_v + 1.0:
            raise ValueError("ovp_voltage_v must be >= max_voltage_v + 1.0")
        for name in ("off_voltage_v", "fallback_voltage_v", "standalone_voltage_v"):
            v = getattr(self, name)
            if v < MIN_VOLTAGE_V or v > self.max_voltage_v:
                raise ValueError(f"{name} must be within {MIN_VOLTAGE_V}..max_voltage_v")
        for name in ("max_current_a", "off_current_a", "fallback_current_a",
                     "standalone_current_a"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be >= 0")
        if self.link_timeout_s <= 0:
            raise ValueError("link_timeout_s must be > 0")
        if self.startup_grace_s < 0:
            raise ValueError("startup_grace_s must be >= 0")
        if self.park_below_a < 0 or self.park_hold_s < 0:
            raise ValueError("park_below_a and park_hold_s must be >= 0")
        if self.release_above_a <= self.park_below_a:
            raise ValueError("release_above_a must be > park_below_a (hysteresis)")


@dataclass(frozen=True)
class Decision:
    voltage_v: float
    current_a: float
    #: 'dvcc' | 'dvcc_no_voltage' | 'standalone' | 'startup' | 'fallback' |
    #: 'off' | 'zero_current', or (window closed) one of the window reasons:
    #: mode_off, override_off, schedule_closed, schedule_unavailable,
    #: no_schedule, clock_invalid.
    source: str
    state: int
    error_code: int = ERROR_NONE
    #: Window closed: units must be parked (no current allocated).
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
        self._no_voltage_warned_at = None  # type: Optional[float]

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
        mode and of the charge window (DVCC keeps writing while parked)."""
        if self._link_seen_at is None or not _finite(now):
            return False
        return now - self._link_seen_at <= self.limits.link_timeout_s

    def _volts(self, v: float) -> float:
        return _clamp(v, MIN_VOLTAGE_V, self.limits.max_voltage_v)

    def _amps(self, a: float) -> float:
        return _clamp(a, 0.0, self.limits.max_current_a)

    def decide(self, now: float, mode_on: bool, user_current_limit: float,
               window: Optional[WindowState] = None) -> Decision:
        lim = self.limits
        if self._started_at is None and _finite(now):
            self._started_at = now
        if window is not None and not window.open:
            # Closed window (includes mode_off / override_off / schedule_unavailable).
            self._low_since = None      # the zero-current timer only runs while open
            return Decision(self._volts(lim.off_voltage_v), self._amps(lim.off_current_a),
                            window.reason, STATE_OFF, ERROR_NONE,
                            park=True)
        if not mode_on:
            # /Mode off always wins, even over an open window.
            self._low_since = None
            return Decision(self._volts(lim.off_voltage_v), self._amps(lim.off_current_a),
                            SOURCE_OFF, STATE_OFF, ERROR_NONE, park=window is not None)

        user = float(user_current_limit) if _finite(user_current_limit) else lim.max_current_a
        user = max(0.0, user)
        return self._zero_current_rule(self._normal(now, user), now)

    def _normal(self, now: float, user: float) -> Decision:
        lim = self.limits
        if self._link_seen_at is not None:
            age = now - self._link_seen_at if _finite(now) else math.nan
            if age <= lim.link_timeout_s:  # NaN compares False -> stale
                amps = (self._link_current if self._link_current is not None
                        else lim.fallback_current_a)
                amps = self._amps(min(amps, user, lim.max_current_a))
                if self._link_voltage is None:
                    self._warn_no_voltage(now)
                    return Decision(self._volts(lim.fallback_voltage_v), amps,
                                    SOURCE_DVCC_NO_VOLTAGE, STATE_EXTERNAL_CONTROL)
                return Decision(self._volts(self._link_voltage), amps,
                                SOURCE_DVCC, STATE_EXTERNAL_CONTROL)
        elif lim.standalone_allowed:
            return Decision(self._volts(lim.standalone_voltage_v),
                            self._amps(min(lim.standalone_current_a, user)),
                            SOURCE_STANDALONE, STATE_BULK)
        elif (self._started_at is not None and _finite(now)
              and now - self._started_at <= lim.startup_grace_s):
            # DVCC has not written yet since start: fallback values, no fault.
            return Decision(self._volts(lim.fallback_voltage_v),
                            self._amps(min(lim.fallback_current_a, user)),
                            SOURCE_STARTUP, STATE_BULK)

        return Decision(self._volts(lim.fallback_voltage_v),
                        self._amps(min(lim.fallback_current_a, user)),
                        SOURCE_FALLBACK, STATE_FAULT, ERROR_LINK_LOST)

    def _warn_no_voltage(self, now: float) -> None:
        last = self._no_voltage_warned_at
        if last is None or not _finite(now) or now - last >= NO_VOLTAGE_WARN_S:
            self._no_voltage_warned_at = now if _finite(now) else last
            log.warning("DVCC wrote /Link/ChargeCurrent but never /Link/ChargeVoltage: "
                        "using the fallback voltage (%.2f V). Check that the DVCC charge "
                        "voltage control is enabled for this service",
                        self.limits.fallback_voltage_v)

    def _zero_current_rule(self, d: Decision, now: float) -> Decision:
        """Park while the decided current is ~0, with hysteresis (no flapping)."""
        lim = self.limits
        if not _finite(now):
            return d
        if self._zero_parked:
            if d.current_a >= lim.release_above_a:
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
        # Keep the error code, so a lost DVCC link stays visible on /ErrorCode.
        return Decision(self._volts(lim.off_voltage_v), self._amps(lim.off_current_a),
                        SOURCE_ZERO_CURRENT, STATE_OFF, d.error_code, park=True)
