"""SOC-aware control: decide what the shelf should do given the battery SOC.

Pure: no IO, no clock (``now`` is injected, monotonic seconds), no dbus.
ESS decides *when* to buy energy and *which* SOC to hold; this module turns
the SOC, the schedule's target and the minimum SOC into a directive for
``ControlPolicy``. "Maintain" regulates the battery current (system
/Dc/Battery/Current) to zero, so the rectifiers supply whatever draws from the
DC bus (the DC loads; the inverter too if it discharges, which ESS normally
prevents in these states) and back off for PV.

Precedence (first match): see ``SocController.evaluate``.

Latch transitions (all live in the controller):

======================  ====================================  =======================
latch                   set                                   cleared
======================  ====================================  =======================
scheduled "reached"     soc >= target (target < 100)          soc <= target - hyst;
                                                              window (re)opens or
                                                              its target changes;
                                                              target >= 100
min-SOC "recovering"    soc < min - hyst (window closed)      soc >= min (-> restored);
                                                              schedule window opens
min-SOC "restored"      recovering ends (soc >= min)          soc >= min + exit margin;
                                                              soc < min - hyst
                                                              (-> recovering);
                                                              schedule window opens
regulator               first maintain tick                   any non-maintain tick
======================  ====================================  =======================

Invariants for *any* input (None, NaN, inf, bool, out of range): no NaN/inf is
returned and ``current_a`` is ``None`` or within ``[0, cap]`` (cap ``None`` or
invalid means 0, so the regulator cannot command current).
"""
import math
from dataclasses import dataclass
from typing import Optional, Tuple

from .window import REASON_MODE_OFF, REASON_OVERRIDE_OFF, REASON_OVERRIDE_ON, REASON_SCHEDULE_OPEN

# ---- states (published as /Soc/State) --------------------------------------
STATE_PARKED = 1
STATE_SCHEDULED_CHARGING = 2
STATE_MAX_SOC_MAINTENANCE = 3
STATE_MIN_SOC_RECOVERY = 4
STATE_MIN_SOC_MAINTENANCE = 5
STATE_MAINTENANCE_CHARGING = 6
STATE_MANUAL_OVERRIDE = 7
STATE_FAIL_SAFE = 8

# ---- actions ---------------------------------------------------------------
ACTION_LEGACY = "legacy"
ACTION_CHARGE = "charge"
ACTION_MAINTAIN = "maintain"
ACTION_PARK = "park"

# ---- reasons ---------------------------------------------------------------
REASON_TARGET_REACHED = "target_reached"
REASON_BELOW_TARGET = "below_target"
REASON_FULL_CHARGE = "full_charge"
REASON_MIN_SOC_RECOVERY = "min_soc_recovery"
REASON_MIN_SOC_RESTORED = "min_soc_restored"
REASON_MAINTAIN_IDLE = "maintain_idle"
REASON_MAINTAIN_DC_LOADS = "maintain_dc_loads"
REASON_SOC_INVALID = "soc_invalid"
REASON_CURRENT_INVALID = "current_invalid"
REASON_KEEP_CHARGED = "keep_charged"

# ---- modes -----------------------------------------------------------------
MODE_STOP = 0
MODE_MAINTAIN = 1

# ---- settings ranges / defaults -------------------------------------------
DEFAULT_SCHEDULED_HYSTERESIS = 5.0
DEFAULT_MIN_SOC_HYSTERESIS = 3.0
DEFAULT_MIN_SOC_EXIT_MARGIN = 3.0
HYSTERESIS_MIN = 1.0
HYSTERESIS_MAX = 20.0

# ---- input validity --------------------------------------------------------
SOC_MIN = 0.0
SOC_MAX = 100.0
#: A battery current with a larger magnitude (A) is a bad reading.
MAX_ABS_BATTERY_CURRENT_A = 1000.0

# ---- regulator tunables ----------------------------------------------------
# Deliberately slow: the battery buffers load steps, and the rectifiers must not
# ramp quickly or hunt.
TARGET_NET_A = 0.0
FILTER_TAU_S = 10.0            # low-pass time constant of the net current
UPDATE_PERIOD_S = 2.0          # the command is corrected this often
GAIN_PER_S = 0.1              # integral gain: cmd += -gain * filtered_net * dt
SLEW_A_PER_S = 2.0             # symmetric rate limit of the command
IDLE_CMD_A = 0.5               # idle once cmd <= this and filtered net >= 0 ...
RELEASE_NET_A = -1.0           # ... until filtered net < this (battery discharging)
HOLD_S = 30.0                  # ... for this long, both ways


def _finite(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _hyst(value: object, default: float) -> float:
    if not _finite(value):
        return default
    return _clamp(float(value), HYSTERESIS_MIN, HYSTERESIS_MAX)  # type: ignore[arg-type]


def _mode(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return MODE_STOP
    return MODE_MAINTAIN if value == MODE_MAINTAIN else MODE_STOP


@dataclass(frozen=True)
class SocSettings:
    scheduled_mode: int = MODE_STOP
    min_soc_mode: int = MODE_STOP
    scheduled_hysteresis: float = DEFAULT_SCHEDULED_HYSTERESIS
    min_soc_hysteresis: float = DEFAULT_MIN_SOC_HYSTERESIS
    min_soc_exit_margin: float = DEFAULT_MIN_SOC_EXIT_MARGIN

    def sanitised(self) -> "SocSettings":
        """Clamp to the documented ranges (bad modes -> stop, bad numbers ->
        defaults) instead of raising: the values come from GUI settings."""
        return SocSettings(
            scheduled_mode=_mode(self.scheduled_mode),
            min_soc_mode=_mode(self.min_soc_mode),
            scheduled_hysteresis=_hyst(self.scheduled_hysteresis, DEFAULT_SCHEDULED_HYSTERESIS),
            min_soc_hysteresis=_hyst(self.min_soc_hysteresis, DEFAULT_MIN_SOC_HYSTERESIS),
            min_soc_exit_margin=_hyst(self.min_soc_exit_margin, DEFAULT_MIN_SOC_EXIT_MARGIN),
        )


@dataclass(frozen=True)
class SocInputs:
    soc: Optional[float] = None
    #: system /Dc/Battery/Current (+ = charging).
    battery_current_a: Optional[float] = None
    #: ESS minimum SOC in use (BatteryLife's active limit, else the setting).
    min_soc: Optional[float] = None
    #: Measured output current of the shelf (regulator entry value).
    eltek_current_a: Optional[float] = None
    #: ESS is in "Keep batteries charged": charge whenever possible.
    keep_charged: bool = False


@dataclass(frozen=True)
class SocDirective:
    action: str
    state: int
    reason: str
    current_a: Optional[float] = None
    target_soc: Optional[float] = None
    min_soc: Optional[float] = None
    soc: Optional[float] = None
    net_current_a: Optional[float] = None
    target_net_current_a: Optional[float] = None
    maintaining: bool = False


class NetCurrentRegulator:
    """Slowly drives the commanded shelf current so the low-pass filtered battery
    current is ~0. Time is injected; ``step`` may be called as often as desired."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.active = False
        self.idle = False
        self.cmd = 0.0
        self.filtered = 0.0
        self._last_sample = 0.0
        self._last_update = 0.0
        #: Since when the idle (or, once idle, the release) condition holds.
        self._since = None  # type: Optional[float]

    def step(self, now: float, net_a: float, cap_a: float,
             eltek_a: float) -> Tuple[float, bool]:
        """Return ``(command_a, idle)``; command is within ``[0, cap_a]``."""
        if not self.active:
            self.active = True
            self.filtered = net_a
            self._last_sample = self._last_update = now
            self.cmd = max(0.0, eltek_a)
        dt = max(0.0, now - self._last_sample)
        self.filtered += (1.0 - math.exp(-dt / FILTER_TAU_S)) * (net_a - self.filtered)
        self._last_sample = now
        if not self.idle and now - self._last_update >= UPDATE_PERIOD_S:
            dt = now - self._last_update
            delta = -GAIN_PER_S * (self.filtered - TARGET_NET_A) * dt
            self.cmd += _clamp(delta, -SLEW_A_PER_S * dt, SLEW_A_PER_S * dt)
            self._last_update = now
        self.cmd = _clamp(self.cmd, 0.0, cap_a)     # also the anti-windup
        if self.idle:
            due = self.filtered < RELEASE_NET_A
        else:
            due = self.cmd <= IDLE_CMD_A and self.filtered >= 0.0
        if not due:
            self._since = None
        elif self._since is None:
            self._since = now
        elif now - self._since >= HOLD_S:
            self.idle = not self.idle
            self._since = None
            self._last_update = now
            self.cmd = 0.0 if self.idle else _clamp(-self.filtered, 0.0, cap_a)
        return self.cmd, self.idle


def _valid_soc(value: object) -> Optional[float]:
    if _finite(value) and SOC_MIN <= value <= SOC_MAX:  # type: ignore[operator]
        return float(value)  # type: ignore[arg-type]
    return None


def _valid_battery_current(value: object) -> Optional[float]:
    if _finite(value) and abs(value) <= MAX_ABS_BATTERY_CURRENT_A:  # type: ignore[arg-type]
        return float(value)  # type: ignore[arg-type]
    return None


def _non_negative(value: object) -> float:
    """Current limits/measurements: None/invalid/negative -> 0."""
    if _finite(value) and value > 0:  # type: ignore[operator]
        return float(value)  # type: ignore[arg-type]
    return 0.0


_MIN_NONE, _MIN_RECOVERING, _MIN_RESTORED = 0, 1, 2


class SocController:
    def __init__(self) -> None:
        self._reg = NetCurrentRegulator()
        self._reached = False
        self._min_phase = _MIN_NONE
        #: The open schedule window's target; None when no schedule window is
        #: open. A change (open, close, new target) clears the "reached" latch.
        self._window_key = None  # type: Optional[float]

    def evaluate(self, now: float, window: object, inputs: SocInputs,
                 settings: SocSettings, current_cap_a: Optional[float]) -> SocDirective:
        d = self._decide(now, window, inputs, settings.sanitised(), current_cap_a)
        if not d.maintaining:
            self._reg.reset()
        return d

    def _decide(self, now: float, window: object, inputs: SocInputs, st: SocSettings,
                current_cap_a: Optional[float]) -> SocDirective:
        w_open = bool(getattr(window, "open", False))
        reason = str(getattr(window, "reason", ""))
        sched_open = w_open and reason == REASON_SCHEDULE_OPEN
        target = None  # type: Optional[float]
        if sched_open:
            raw = getattr(window, "target_soc", None)
            target = _clamp(float(raw), SOC_MIN, SOC_MAX) if _finite(raw) else SOC_MAX
        if target != self._window_key:
            self._reached = False
            self._window_key = target

        soc = _valid_soc(inputs.soc)
        net = _valid_battery_current(inputs.battery_current_a)  # net battery current
        min_soc = _valid_soc(inputs.min_soc)

        def out(action: str, state: int, why: str, current: Optional[float] = None,
                maintaining: bool = False) -> SocDirective:
            return SocDirective(
                action, state, why, current, target, min_soc, soc, net,
                TARGET_NET_A if maintaining else None, maintaining)

        def maintain(state: int, hold_soc: float) -> SocDirective:
            if net is None or not _finite(now):
                # No battery current: hold by SOC alone. Charge (DVCC limits) below
                # the hold SOC, park at it; the 1 % SOC step is the band.
                if soc < hold_soc:  # type: ignore[operator]
                    return out(ACTION_CHARGE, state, REASON_CURRENT_INVALID)
                return out(ACTION_PARK, state, REASON_CURRENT_INVALID)
            amps, idle = self._reg.step(now, net, _non_negative(current_cap_a),
                                        _non_negative(inputs.eltek_current_a))
            if idle:
                return out(ACTION_PARK, state, REASON_MAINTAIN_IDLE, 0.0, True)
            return out(ACTION_MAINTAIN, state, REASON_MAINTAIN_DC_LOADS, amps, True)

        # 1. /Mode off, override off: parked as today.
        if reason in (REASON_MODE_OFF, REASON_OVERRIDE_OFF):
            return out(ACTION_LEGACY, STATE_PARKED, reason)
        # 2. override on: DVCC charge as today.
        if reason == REASON_OVERRIDE_ON:
            return out(ACTION_LEGACY, STATE_MANUAL_OVERRIDE, reason)
        # 3. ESS "Keep batteries charged": charge any time; needs no SOC.
        if inputs.keep_charged is True:
            return out(ACTION_CHARGE, STATE_MAINTENANCE_CHARGING, REASON_KEEP_CHARGED)
        # 4. no SOC: today's window + DVCC behaviour.
        if soc is None:
            return out(ACTION_LEGACY, STATE_FAIL_SAFE, REASON_SOC_INVALID)

        # 5. scheduled window.
        if sched_open:
            self._min_phase = _MIN_NONE
            if target >= SOC_MAX:  # type: ignore[operator]
                return out(ACTION_CHARGE, STATE_MAINTENANCE_CHARGING, REASON_FULL_CHARGE)
            if soc >= target:  # type: ignore[operator]
                self._reached = True
            elif soc <= target - st.scheduled_hysteresis:  # type: ignore[operator]
                self._reached = False
            if not self._reached:
                return out(ACTION_CHARGE, STATE_SCHEDULED_CHARGING, REASON_BELOW_TARGET)
            if st.scheduled_mode == MODE_MAINTAIN:
                return maintain(STATE_MAX_SOC_MAINTENANCE, target)
            return out(ACTION_PARK, STATE_PARKED, REASON_TARGET_REACHED)

        # 6. window closed (overrides are handled above): minimum-SOC protection.
        if min_soc is not None:
            if soc < min_soc - st.min_soc_hysteresis:
                self._min_phase = _MIN_RECOVERING
            elif self._min_phase == _MIN_RECOVERING and soc >= min_soc:
                self._min_phase = _MIN_RESTORED
            elif self._min_phase == _MIN_RESTORED and soc >= min_soc + st.min_soc_exit_margin:
                self._min_phase = _MIN_NONE
            if self._min_phase == _MIN_RECOVERING:
                return out(ACTION_CHARGE, STATE_MIN_SOC_RECOVERY, REASON_MIN_SOC_RECOVERY)
            if self._min_phase == _MIN_RESTORED:
                if st.min_soc_mode == MODE_MAINTAIN:
                    return maintain(STATE_MIN_SOC_MAINTENANCE, min_soc)
                return out(ACTION_PARK, STATE_PARKED, REASON_MIN_SOC_RESTORED)

        # 7. otherwise parked for the window's reason.
        return out(ACTION_PARK, STATE_PARKED, reason)
