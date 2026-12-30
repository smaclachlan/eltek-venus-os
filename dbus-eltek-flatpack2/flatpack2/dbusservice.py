"""Venus OS glue: publishes the shelf as com.victronenergy.alternator.eltek_<if>.

``build_paths`` is a pure function (snapshot + decision -> dict of D-Bus path
values) and is the part with unit tests. ``FlatpackDbusService`` wraps
velib_python's ``VeDbusService`` and ``SettingsDevice``; dbus/velib are imported
lazily inside it, so this module can be imported (and ``build_paths`` used)
without them. See docs/ARCHITECTURE.md section 6.

Verified against ext/velib_python:

* ``VeDbusService(name, bus, register=False)`` then ``.register()`` after all
  ``add_path`` calls (the default ``register=None`` logs "OUTDATED").
* ``add_path(..., onchangecallback=f(path, value) -> bool)``; ``itemtype=`` lets
  us substitute the item class.
* ``VeDbusItemExport.SetValue`` returns early WITHOUT calling the callback when
  the new value equals the stored one. DVCC rewrites an unchanged
  /Link/ChargeCurrent to keep the link alive, so ``/Link/ChargeVoltage`` and
  ``/Link/ChargeCurrent`` use an item class whose ``is_equal`` is always False.
* ``SettingsDevice(bus, {name: [path, default, min, max]}, eventCallback)``;
  ``settings[name]`` reads/writes through localsettings.
"""
import logging
import math
import re
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import protocol
from .config import BITRATE, MAX_UNITS, Config
from .control import MIN_VOLTAGE_V, ControlPolicy, Decision
from .guard import RateLimitedLog, guarded
from .schedule import ACTIVE_DETECTING, SOURCE_AUTO, SOURCE_ESS, ScheduleSettings
from .shelf import ShelfSnapshot
from .soc import (
    DEFAULT_MIN_SOC_EXIT_MARGIN,
    DEFAULT_MIN_SOC_HYSTERESIS,
    DEFAULT_SCHEDULED_HYSTERESIS,
    HYSTERESIS_MAX,
    HYSTERESIS_MIN,
    MODE_MAINTAIN,
    MODE_STOP,
    SocDirective,
    SocInputs,
    SocSettings,
)
from .window import (
    DAY_EVERY,
    DAY_SECONDS,
    DEFAULT_SOC,
    OVERRIDE_AUTO,
    OVERRIDE_OFF,
    OVERRIDE_ON,
    REASON_SCHEDULE_UNAVAILABLE,
    ScheduleSlot,
    WindowState,
)

log = logging.getLogger(__name__)
#: D-Bus/ESS callbacks never take the process down: errors are logged, rate-limited.
_errors = RateLimitedLog(log)

PROCESS_NAME = "dbus-eltek-flatpack2"
PROCESS_VERSION = "0.3.0"
PRODUCT_NAME = "Eltek Flatpack2 shelf"
#: Victron's "generic alternator" product id: the stock gui-v2 alternator page
#: then shows Mode/State/Error, and the Flatpack2 GUI plugin is keyed to it (its
#: pages check /Mgmt/ProcessName before showing Flatpack-specific rows).
PRODUCT_ID = 0xB091
DEFAULT_CLASS_AND_INSTANCE = "alternator:40"
DEFAULT_INSTANCE = 40

# /Link/NetworkStatus bitmask (Venus wiki "dbus", alternator and solarcharger):
# 0x01 Slave, 0x02 Master, 0x04 Standalone, 0x20/0x40/0x80 I/T/V-sense in use.
NETWORK_SLAVE = 0x01
NETWORK_STANDALONE = 0x04

# Flatpack2 alarm bits (protocol.ALARM_BIT_NAMES) mapped onto the Victron
# alternator alarms (0 ok, 1 warning, 2 alarm), which raise GX notifications:
#   /Alarms/HighTemperature <- bit 5  "Hi Temp"
#   /Alarms/HighVoltage     <- bit 0  "OVS Lockout" (over-voltage shutdown)
# The Flatpack2 warning word gives 1, the alarm word gives 2.
# Deliberately NOT mapped (visible in /Units/<n>/Warnings and AlarmText only):
#   bit 12 "Low Output Voltage": a parked shelf is commanded the 43.7 V floor,
#     so the unit sets this bit every time it parks (every night outside the
#     charge window). Victron's /Alarms/LowVoltage means low *battery* voltage,
#     which the battery monitor already reports.
#   Hi/Lo Mains: AC-side conditions.
ALARM_MAP = {
    "/Alarms/HighTemperature": 5,
    "/Alarms/HighVoltage": 0,
}

ENERGY_PERSIST_S = 15 * 60

UNIT_FIELDS = ("Serial", "Id", "Online", "Voltage", "Current", "AcVoltage", "TempIntake",
               "TempExhaust", "State", "Warnings", "Alarms", "AlarmText", "MaxCurrent",
               "Model", "PartNumber", "Parked")

_TEXT = {
    "/Dc/0/Voltage": "{:.2f}V",
    "/Dc/0/Current": "{:.1f}A",
    "/Dc/0/Power": "{:.0f}W",
    "/Dc/0/Temperature": "{:.0f}C",
    "/History/EnergyOut": "{:.2f}kWh",
    "/Control/TargetVoltage": "{:.2f}V",
    "/Control/TargetCurrent": "{:.1f}A",
    "/Soc/Actual": "{:.0f}%",
    "/Soc/Target": "{:.0f}%",
    "/Soc/Minimum": "{:.0f}%",
    "/Soc/NetCurrent": "{:.1f}A",
    "/Soc/TargetNetCurrent": "{:.1f}A",
    "/Soc/CommandedCurrent": "{:.1f}A",
}

#: /Soc/State text (the numbers are soc.STATE_*).
SOC_STATE_TEXT = {
    1: "Parked",
    2: "Scheduled charging",
    3: "Maintaining target SOC",
    4: "Minimum SOC recovery",
    5: "Maintaining minimum SOC",
    6: "Full charge",
    7: "Manual override",
    8: "Fail safe",
}

#: Persisted SOC settings (GX GUI): name -> (default, min, max). An int default
#: means integer values only. Modes: 0 stop, 1 maintain. Hysteresis/margin in %.
SOC_SETTINGS = {
    "Soc/ScheduledMode": (MODE_STOP, MODE_STOP, MODE_MAINTAIN),
    "Soc/MinSocMode": (MODE_STOP, MODE_STOP, MODE_MAINTAIN),
    "Soc/ScheduledHysteresis": (DEFAULT_SCHEDULED_HYSTERESIS, HYSTERESIS_MIN, HYSTERESIS_MAX),
    "Soc/MinSocHysteresis": (DEFAULT_MIN_SOC_HYSTERESIS, HYSTERESIS_MIN, HYSTERESIS_MAX),
    "Soc/MinSocExitMargin": (DEFAULT_MIN_SOC_EXIT_MARGIN, HYSTERESIS_MIN, HYSTERESIS_MAX),
}

#: AppliedScheduleSource: config.ini gave no schedule_source.
SOURCE_NONE = -1

ESS_SLOTS = 5
INTERNAL_SLOTS = 5
#: Day of an unused internal slot (ESS also takes any negative day as disabled).
DAY_DISABLED = -1
DAY_MAX = 11                    # monthly, on the 1st

#: The schedule source and the driver's own schedule, same format. Day uses the ESS
#: codes; Start is seconds after local midnight, Duration in seconds, SOCs in %.
SCHEDULE_SETTINGS = {
    "Schedule/Source": (SOURCE_ESS, SOURCE_ESS, SOURCE_AUTO),
    "Schedule/MinSoc": (0, 0, 100),
}
for _n in range(INTERNAL_SLOTS):
    SCHEDULE_SETTINGS.update({
        f"Schedule/{_n}/Day": (DAY_DISABLED, DAY_DISABLED, DAY_MAX),
        f"Schedule/{_n}/Start": (0, 0, DAY_SECONDS - 1),
        f"Schedule/{_n}/Duration": (0, 0, DAY_SECONDS),
        f"Schedule/{_n}/Soc": (DEFAULT_SOC, 0, 100),
    })

#: Everything that exists only with ``[soc] enabled``.
GX_SETTINGS = {**SOC_SETTINGS, **SCHEDULE_SETTINGS}


def sanitize_ifname(ifname: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", ifname)


def parse_instance(class_and_instance: str, default: int = DEFAULT_INSTANCE) -> int:
    """'alternator:40' -> 40 (the way other velib drivers read ClassAndVrmInstance)."""
    try:
        return int(str(class_and_instance).split(":")[1])
    except (IndexError, ValueError):
        return default


def _alarm_level(bit: int, snapshot: ShelfSnapshot) -> int:
    if snapshot.alarm_bits & (1 << bit):
        return 2
    if snapshot.warning_bits & (1 << bit):
        return 1
    return 0


def _r(value: Optional[float], digits: int) -> Optional[float]:
    return None if value is None else round(float(value), digits)


def empty_snapshot() -> ShelfSnapshot:
    return ShelfSnapshot(
        units=(), known_count=0, online_count=0, total_current_a=None,
        bus_voltage_v=None, total_power_w=None, max_exhaust_c=None, worst_state=None,
        warning_bits=0, alarm_bits=0)


def _unix(dt: Optional[datetime]) -> Optional[int]:
    """Naive local datetime -> unix timestamp (None stays None)."""
    return None if dt is None else int(dt.timestamp())


def soc_paths(d: Optional[SocDirective]) -> Dict[str, Any]:
    """The read-only /Soc/* paths for a directive (``None`` = invalid on D-Bus)."""
    paths = {"/Soc/State": None, "/Soc/Reason": None, "/Soc/Actual": None,
             "/Soc/Target": None, "/Soc/Minimum": None, "/Soc/NetCurrent": None,
             "/Soc/TargetNetCurrent": None, "/Soc/CommandedCurrent": None,
             "/Soc/Maintaining": None}  # type: Dict[str, Any]
    if d is not None:
        paths.update({
            "/Soc/State": d.state, "/Soc/Reason": d.reason,
            "/Soc/Actual": _r(d.soc, 1), "/Soc/Target": _r(d.target_soc, 1),
            "/Soc/Minimum": _r(d.min_soc, 1), "/Soc/NetCurrent": _r(d.net_current_a, 1),
            "/Soc/TargetNetCurrent": _r(d.target_net_current_a, 1),
            "/Soc/CommandedCurrent": _r(d.current_a, 1),
            "/Soc/Maintaining": int(d.maintaining)})
    return paths


def build_paths(snapshot: ShelfSnapshot, decision: Decision, cfg: Config,
                max_units: int, window: WindowState, dvcc: bool,
                soc: Optional[SocDirective] = None) -> Dict[str, Any]:
    """Every non-writable path -> value. ``None`` means invalid on D-Bus.

    ``dvcc`` says whether DVCC wrote within link_timeout_s, independent of the
    window (``ControlPolicy.link_active``). The /Soc/* paths exist only when
    ``cfg.soc_enabled``; ``soc`` is the directive behind them.
    """
    units = list(snapshot.units)
    first = units[0] if units else None
    p = {}  # type: Dict[str, Any]

    p["/Mgmt/Connection"] = f"CAN {cfg.interface} {BITRATE // 1000}k"
    p["/ProductId"] = PRODUCT_ID
    p["/ProductName"] = PRODUCT_NAME
    p["/FirmwareVersion"] = 1
    p["/HardwareVersion"] = None
    p["/Serial"] = first.serial.hex().upper() if first is not None else None
    p["/Connected"] = 1 if snapshot.online_count >= 1 else 0

    p["/Dc/0/Voltage"] = _r(snapshot.bus_voltage_v, 2)
    p["/Dc/0/Current"] = _r(snapshot.total_current_a, 1)
    p["/Dc/0/Power"] = _r(snapshot.total_power_w, 0)
    p["/Dc/0/Temperature"] = snapshot.max_exhaust_c
    # No unit online -> nothing is charging: report Off rather than a stale state.
    p["/State"] = decision.state if snapshot.online_count >= 1 else 0
    p["/ErrorCode"] = decision.error_code

    # DVCC active: we are controlled by another device -> Slave. Otherwise
    # Standalone. (Master/I,T,V-sense bits do not apply: we do not use them.)
    p["/Link/NetworkStatus"] = NETWORK_SLAVE if dvcc else NETWORK_STANDALONE
    p["/Settings/BmsPresent"] = 1 if dvcc else 0   # DVCC wrote within link_timeout_s
    p["/Settings/DeviceFunction"] = 0
    p["/Settings/OutputBattery"] = 0
    for path, bit in ALARM_MAP.items():
        p[path] = _alarm_level(bit, snapshot)

    p["/Control/Source"] = decision.source
    p["/Control/TargetVoltage"] = _r(decision.voltage_v, 2)
    p["/Control/TargetCurrent"] = _r(decision.current_a, 1)
    p["/Control/WindowOpen"] = int(window.open)
    p["/Control/WindowReason"] = window.reason
    p["/Control/NextChange"] = _unix(window.next_change)
    p["/Control/OverrideExpires"] = _unix(window.override_expires)
    p["/Control/EepromWrites"] = snapshot.lifetime_writes
    p["/Control/EepromBlocked"] = int(snapshot.write_blocked or not snapshot.store_healthy)
    # Comms-failure fail-safe (EEPROM default), read-only, from config.
    p["/Control/FailsafeVoltage"] = _r(cfg.failsafe_v, 2)
    p["/Control/StoreHealthy"] = int(snapshot.store_healthy)

    p["/Units/Count"] = snapshot.known_count
    p["/Units/NotShown"] = max(0, snapshot.known_count - max_units)
    for n in range(max_units):
        base = f"/Units/{n}/"
        u = units[n] if n < len(units) else None
        if u is None:
            for name in UNIT_FIELDS:
                p[base + name] = None
            continue
        bits = u.warning_bits | u.alarm_bits
        p[base + "Serial"] = u.serial.hex().upper()
        p[base + "Id"] = u.unit_id
        p[base + "Online"] = 1 if u.online else 0
        p[base + "Voltage"] = _r(u.voltage_v, 2)
        p[base + "Current"] = _r(u.current_a, 1)
        p[base + "AcVoltage"] = u.input_vac
        p[base + "TempIntake"] = u.intake_c
        p[base + "TempExhaust"] = u.exhaust_c
        p[base + "State"] = u.state
        p[base + "Warnings"] = u.warning_bits
        p[base + "Alarms"] = u.alarm_bits
        p[base + "AlarmText"] = ", ".join(protocol.describe_bits(bits))
        p[base + "MaxCurrent"] = _r(u.capability_a, 1)
        p[base + "Model"] = u.model
        p[base + "PartNumber"] = u.part_number
        p[base + "Parked"] = int(u.parked)
    if cfg.soc_enabled:
        p.update(soc_paths(soc))
    return p


# --------------------------------------------------------------------------
# Charge window inputs (pure helpers)
# --------------------------------------------------------------------------

SETTINGS_SERVICE = "com.victronenergy.settings"
_SCHEDULE_BASE = "/Settings/CGwacs/BatteryLife/Schedule/Charge"


def schedule_paths() -> List[str]:
    return [f"{_SCHEDULE_BASE}/{n}/{f}" for n in range(ESS_SLOTS)
            for f in ("Day", "Start", "Duration", "Soc", "AllowDischarge")]


def _int_or_none(v: Any) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return int(v)


def slots_from_values(values: Dict[str, Any]) -> Optional[List[ScheduleSlot]]:
    """ESS schedule settings ({path: value}) -> enabled slots, or ``None``.

    ``None`` means the schedule is *unavailable*: any Day/Start/Duration of any
    of the five slots is missing or not a number (localsettings absent or
    restarting). The caller must park, not treat it as "no schedule". Soc and
    AllowDischarge are optional (default 100 / 0). A negative
    Day is Victron's "disabled" and drops the slot. ``Start`` is kept raw; the
    window takes it modulo 24 h, as Victron's schedule.py does.
    """
    slots = []  # type: List[ScheduleSlot]
    for n in range(ESS_SLOTS):
        day, start, dur = (_int_or_none(values.get(f"{_SCHEDULE_BASE}/{n}/{f}"))
                           for f in ("Day", "Start", "Duration"))
        if day is None or start is None or dur is None:
            return None
        if day < 0:
            continue
        # Soc/AllowDischarge may be absent (older Venus OS): default, never unavailable.
        soc = _int_or_none(values.get(f"{_SCHEDULE_BASE}/{n}/Soc"))
        allow = _int_or_none(values.get(f"{_SCHEDULE_BASE}/{n}/AllowDischarge"))
        slots.append(ScheduleSlot(day, start, dur, DEFAULT_SOC if soc is None else soc,
                                  0 if allow is None else allow))
    return slots


def internal_slots(values: Dict[str, Any]) -> Optional[Tuple[ScheduleSlot, ...]]:
    """The driver's own slots from ``{"Schedule/<n>/<field>": value}``. ``None``
    (unavailable: park) if any value of an enabled slot is not a number."""
    slots = []  # type: List[ScheduleSlot]
    for n in range(INTERNAL_SLOTS):
        day, start, dur, soc = (_int_or_none(values.get(f"Schedule/{n}/{f}"))
                                for f in ("Day", "Start", "Duration", "Soc"))
        if day is not None and day < 0:
            continue
        if day is None or start is None or dur is None or soc is None:
            return None
        slots.append(ScheduleSlot(day, start, dur, soc))
    return tuple(slots)


def parse_sim_schedule(text: str) -> ScheduleSlot:
    """'HH:MM+HOURS' -> an every-day slot (dev use: --sim-schedule)."""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\+(\d+(?:\.\d+)?)\s*", text)
    if not m:
        raise ValueError(f"expected HH:MM+HOURS, got {text!r}")
    hh, mm, hours = int(m.group(1)), int(m.group(2)), float(m.group(3))
    if hh > 23 or mm > 59 or not 0 < hours <= 24:
        raise ValueError(f"schedule out of range: {text!r}")
    return ScheduleSlot(DAY_EVERY, hh * 3600 + mm * 60, int(hours * 3600))


def override_expiry(mode: int, timeout_s: Any, now_unix: float) -> float:
    """Unix expiry for a new override write: now + timeout, or 0 (= never)."""
    if mode == OVERRIDE_AUTO or not _finite_number(timeout_s) or timeout_s <= 0:
        return 0.0
    return float(now_unix) + float(timeout_s)


def expiry_to_datetime(expires_unix: Any) -> Optional[datetime]:
    """Persisted unix expiry (0/None = none) -> naive local datetime."""
    if not _finite_number(expires_unix) or expires_unix <= 0:
        return None
    return datetime.fromtimestamp(float(expires_unix))


class EssScheduleMonitor:
    """Watches the ESS charge schedule via velib's DbusMonitor and reports
    changes. Missing services or paths report ``None`` (schedule unavailable:
    the driver parks); DbusMonitor rescans when the services (re)appear.
    ``monitor`` is injectable for tests (anything with ``get_value``)."""

    def __init__(self, on_schedule: Callable[[Optional[List[ScheduleSlot]]], None],
                 monitor: Any = None) -> None:
        self._on_schedule = on_schedule
        self._slots = None  # type: Optional[List[ScheduleSlot]]
        self._first = True
        if monitor is None:
            from dbusmonitor import DbusMonitor  # lazy: needs dbus

            dummy = {"code": None, "whenToLog": "configChange", "accessLevel": None}
            tree = {SETTINGS_SERVICE: {p: dummy for p in schedule_paths()}}
            monitor = DbusMonitor(tree, self._changed, self._device_event,
                                  self._device_event)
        self._monitor = monitor
        self.refresh()

    @guarded(_errors, "ESS schedule change callback")
    def _changed(self, *args: Any) -> None:
        self.refresh()

    @guarded(_errors, "ESS schedule device callback")
    def _device_event(self, *args: Any) -> None:
        self.refresh()

    def refresh(self) -> None:
        try:
            values = {p: self._monitor.get_value(SETTINGS_SERVICE, p)
                      for p in schedule_paths()}
            slots = slots_from_values(values)
        except Exception:
            # Unreadable means unavailable: the driver parks (never "no schedule").
            _errors.error("ess_refresh", "reading the ESS schedule failed")
            slots = None
        if self._first or slots != self._slots:
            self._slots = slots
            self._on_schedule(slots)
        self._first = False


SYSTEM_SERVICE = "com.victronenergy.system"
_MIN_SOC_PATH = "/Settings/CGwacs/BatteryLife/MinimumSocLimit"
_SOC_PATHS = {"soc": "/Dc/Battery/Soc", "battery": "/Dc/Battery/Current",
              "active_limit": "/Control/ActiveSocLimit", "ess_state": "/Control/EssState"}
_ESS_STATUS_PATH = "/Control/ScheduledChargeStatus"
#: systemcalc's verdict on whether ESS can run its charge schedule (its "Reasons").
#: The schedule settings themselves say nothing: they exist without ESS too.
ESS_STATUS_ABSENT = (1,)                # no ESS assistant, no Multi RS
ESS_STATUS_PRESENT = (0, 3, 4)          # OK, other ESS mode, another ESS controller
#: systemcalc /Control/EssState value for "Keep batteries charged".
ESS_STATE_KEEP_CHARGED = 9


def _number_or_none(v: Any) -> Optional[float]:
    return float(v) if _finite_number(v) else None


class SocInputMonitor:
    """Reads the SOC inputs from Venus (system SOC, currents, ESS state and
    minimum SOC) through velib's DbusMonitor. ``inputs()`` is polled by the
    driver; anything missing or unreadable is ``None`` (invalid).
    ``monitor`` is injectable for tests (anything with ``get_value``)."""

    def __init__(self, monitor: Any = None) -> None:
        if monitor is None:
            from dbusmonitor import DbusMonitor  # lazy: needs dbus

            dummy = {"code": None, "whenToLog": "configChange", "accessLevel": None}
            tree = {SYSTEM_SERVICE: {p: dummy for p in (*_SOC_PATHS.values(),
                                                        _ESS_STATUS_PATH)},
                    SETTINGS_SERVICE: {_MIN_SOC_PATH: dummy}}
            monitor = DbusMonitor(tree)
        self._monitor = monitor

    def _raw(self, service: str, path: str) -> Any:
        try:
            return self._monitor.get_value(service, path)
        except Exception:
            _errors.error("soc_input", "reading the SOC inputs failed")
            return None

    def ess_present(self) -> Optional[bool]:
        """Is there an ESS to follow? None = cannot tell (no SOC, no systemcalc)."""
        status = self._raw(SYSTEM_SERVICE, _ESS_STATUS_PATH)
        if status in ESS_STATUS_ABSENT:
            return False
        return True if status in ESS_STATUS_PRESENT else None

    def inputs(self) -> SocInputs:
        g = {k: self._raw(SYSTEM_SERVICE, p) for k, p in _SOC_PATHS.items()}
        # BatteryLife's active limit when ESS publishes one, else the setting.
        min_soc = _number_or_none(g["active_limit"])
        if min_soc is None:
            min_soc = _number_or_none(self._raw(SETTINGS_SERVICE, _MIN_SOC_PATH))
        return SocInputs(soc=_number_or_none(g["soc"]),
                         battery_current_a=_number_or_none(g["battery"]),
                         min_soc=min_soc,
                         keep_charged=g["ess_state"] == ESS_STATE_KEEP_CHARGED)


def settings_table(cfg: Config) -> Dict[str, list]:
    """The persisted settings, name -> [path, default, min, max]. The path is
    only the name here: SettingsDevice gets it prefixed, MemorySettings ignores it."""
    table = {
        "ClassAndVrmInstance": ["", DEFAULT_CLASS_AND_INSTANCE, 0, 0],
        "CustomName": ["", "", 0, 0],
        "Mode": ["", 1, 0, 0],
        "ChargeCurrentLimit": ["", float(cfg.limits.max_current_a), 0, 0],
        # The max_current_a the limit above was last reconciled with (see
        # _reconcile_current_limit). 0 = never: the limit may date from an older config.
        "AppliedMaxCurrent": ["", 0.0, 0, 0],
        "EnergyOut": ["", 0.0, 0, 0],
        "OverrideTimeout": ["", 0, 0, 0],
    }
    if cfg.soc_enabled:
        # The [soc] schedule_source last applied to Schedule/Source; -1 = none
        # (see _reconcile_schedule_source).
        table["AppliedScheduleSource"] = ["", SOURCE_NONE, SOURCE_NONE, SOURCE_AUTO]
        table.update({name: ["", *spec] for name, spec in GX_SETTINGS.items()})
    return table


class MemorySettings:
    """Stand-in for SettingsDevice when localsettings is absent (simulate, tests)."""

    def __init__(self, supported: Dict[str, list]) -> None:
        self._v = {k: v[1] for k, v in supported.items()}

    def __getitem__(self, key: str) -> Any:
        return self._v[key]

    def __setitem__(self, key: str, value: Any) -> None:
        self._v[key] = value


def _finite_number(v: Any) -> bool:
    return (isinstance(v, (int, float)) and not isinstance(v, bool)
            and math.isfinite(v))


class FlatpackDbusService:
    """velib glue. Construct after the DBusGMainLoop is set; call ``publish`` at 1 Hz."""

    def __init__(self, cfg: Config, policy: ControlPolicy, clock: Callable[[], float],
                 bus: Any = None, settings: Any = None,
                 time_fn: Callable[[], float] = time.time) -> None:
        from vedbus import VeDbusItemExport, VeDbusService  # lazy: needs dbus

        self.cfg = cfg
        self.policy = policy
        self._clock = clock
        self._time = time_fn
        self._driver = None  # type: Any
        self.ifname = sanitize_ifname(cfg.interface)
        self.max_units = MAX_UNITS
        self.name = "com.victronenergy.alternator.eltek_" + self.ifname

        class AlwaysNotifyItem(VeDbusItemExport):
            """Calls the change callback even when the value is unchanged."""

            def is_equal(self, newvalue: Any) -> bool:
                return False

        self._service = VeDbusService(self.name, bus, register=False)
        self.settings = settings if settings is not None else self._make_settings(bus)
        self._reconcile_current_limit()
        if cfg.soc_enabled:
            self._reconcile_schedule_source()
        self._last_energy_t = None  # type: Optional[float]
        self._last_persist_t = clock()
        self._energy_kwh = float(self.settings["EnergyOut"])

        instance = parse_instance(self.settings["ClassAndVrmInstance"])
        svc = self._service
        svc.add_path("/Mgmt/ProcessName", PROCESS_NAME)
        svc.add_path("/Mgmt/ProcessVersion", PROCESS_VERSION)
        svc.add_path("/DeviceInstance", instance)

        initial = build_paths(empty_snapshot(), Decision(
            MIN_VOLTAGE_V, 0.0, "startup", 0), cfg, self.max_units,
            WindowState(False, REASON_SCHEDULE_UNAVAILABLE), False)
        for path, value in initial.items():
            svc.add_path(path, value, gettextcallback=self._text_for(path))
        svc.add_path("/History/EnergyOut", round(self._energy_kwh, 3),
                     gettextcallback=self._text_for("/History/EnergyOut"))

        w = svc.add_path
        w("/Mode", int(self.settings["Mode"]), writeable=True, onchangecallback=self._on_mode)
        w("/CustomName", str(self.settings["CustomName"]), writeable=True,
          onchangecallback=self._on_custom_name)
        w("/Settings/ChargeCurrentLimit", float(self.settings["ChargeCurrentLimit"]),
          writeable=True, onchangecallback=self._on_current_limit)
        if cfg.soc_enabled:
            for name in GX_SETTINGS:
                w("/Settings/" + name, self.settings[name], writeable=True,
                  onchangecallback=self._on_gx_setting)
            w("/Control/ScheduleSource", ACTIVE_DETECTING)
        w("/Link/NetworkMode", 0, writeable=True, onchangecallback=self._on_network_mode)
        w("/Link/ChargeVoltage", None, writeable=True, itemtype=AlwaysNotifyItem,
          onchangecallback=self._on_link_voltage)
        w("/Link/ChargeCurrent", None, writeable=True, itemtype=AlwaysNotifyItem,
          onchangecallback=self._on_link_current)
        # Charge window override (docs/ARCHITECTURE.md section 2). Rewriting the same value
        # must reach the callback: it refreshes the TTL (automation keepalive).
        w("/Control/Override", OVERRIDE_AUTO, writeable=True, itemtype=AlwaysNotifyItem,
          onchangecallback=self._on_override)
        w("/Control/OverrideTimeout", int(self.settings["OverrideTimeout"]), writeable=True,
          onchangecallback=self._on_override_timeout)
        svc.register()
        log.info("Registered %s (DeviceInstance %d)", self.name, instance)

    # -- settings ---------------------------------------------------------

    def _make_settings(self, bus: Any) -> Any:
        from settingsdevice import SettingsDevice  # lazy: needs dbus

        base = "/Settings/Devices/eltek_flatpack2_" + self.ifname
        supported = {name: [base + "/" + name] + spec[1:]
                     for name, spec in settings_table(self.cfg).items()}
        return SettingsDevice(self._service.dbusconn if bus is None else bus, supported,
                              self._on_setting_changed, timeout=10)

    def _reconcile_current_limit(self) -> None:
        """Make the persisted /Settings/ChargeCurrentLimit follow max_current_a.

        The stored limit outlives restarts and caps the output (and DVCC's share),
        so a config edit must reach it. If max_current_a changed since the last start
        (up or down), or was never recorded (a limit stored by an older version), the
        limit is set to it. Otherwise a limit lowered at runtime is kept.
        """
        top = float(self.cfg.limits.max_current_a)
        applied = self.settings["AppliedMaxCurrent"]
        stored = self.settings["ChargeCurrentLimit"]
        changed = not _finite_number(applied) or not math.isclose(applied, top, abs_tol=1e-6)
        if changed or not _finite_number(stored) or not 0 <= stored <= top:
            if stored != top:
                log.warning("ChargeCurrentLimit %r A set to max_current_a %s A (%s)", stored, top,
                            "config changed" if changed else "stored value out of range")
                self.settings["ChargeCurrentLimit"] = top
            if changed:
                # Last: if a write above fails, the next start tries again.
                self.settings["AppliedMaxCurrent"] = top
        log.info("limits: max_current_a %s A, ChargeCurrentLimit %s A, max_voltage_v %s V, "
                 "output_offset_v %s V",
                 top, self.settings["ChargeCurrentLimit"], self.cfg.limits.max_voltage_v,
                 self.cfg.output_offset_v)

    def _reconcile_schedule_source(self) -> None:
        """Apply [soc] schedule_source to /Settings/Schedule/Source once per config edit.

        The config value is a starting point: it is written when it differs from the one
        applied last, so a source chosen later (GUI, MQTT) survives restarts until
        config.ini is edited. Without a config value the stored source is left alone.
        """
        want = SOURCE_NONE if self.cfg.schedule_source is None else self.cfg.schedule_source
        if want != self.settings["AppliedScheduleSource"]:
            if want != SOURCE_NONE:
                log.info("Schedule/Source %r set to %s from config.ini",
                         self.settings["Schedule/Source"], want)
                self.settings["Schedule/Source"] = want
            # Last: if a write above fails, the next start tries again.
            self.settings["AppliedScheduleSource"] = want

    @guarded(_errors, "localsettings change", None)
    def _on_setting_changed(self, setting: str, old: Any, new: Any) -> None:
        """A setting changed in localsettings (e.g. by the GUI): mirror it."""
        mirror = {"CustomName": "/CustomName", "Mode": "/Mode",
                  "ChargeCurrentLimit": "/Settings/ChargeCurrentLimit"}
        mirror.update({name: "/Settings/" + name for name in GX_SETTINGS})
        if setting in mirror and mirror[setting] in self._service:
            self._service[mirror[setting]] = new
        elif setting == "ClassAndVrmInstance":
            self._service["/DeviceInstance"] = parse_instance(new)

    # -- writable path callbacks (return True to accept) ------------------

    @guarded(_errors, "Mode write", False)
    def _on_mode(self, path: str, value: Any) -> bool:
        if value not in (1, 4) or isinstance(value, bool):
            return False
        self.settings["Mode"] = int(value)
        return True

    @guarded(_errors, "CustomName write", False)
    def _on_custom_name(self, path: str, value: Any) -> bool:
        if not isinstance(value, str) or len(value) > 64:
            return False
        self.settings["CustomName"] = value
        return True

    @guarded(_errors, "ChargeCurrentLimit write", False)
    def _on_current_limit(self, path: str, value: Any) -> bool:
        if not _finite_number(value) or not 0 <= value <= self.cfg.limits.max_current_a:
            return False
        self.settings["ChargeCurrentLimit"] = float(value)
        return True

    @guarded(_errors, "SOC/schedule setting write", False)
    def _on_gx_setting(self, path: str, value: Any) -> bool:
        name = path[len("/Settings/"):]
        default, lo, hi = GX_SETTINGS[name]
        if isinstance(default, int):
            ok = isinstance(value, int) and not isinstance(value, bool)
        else:
            ok = _finite_number(value)
        if not ok or not lo <= value <= hi:
            return False
        self.settings[name] = value
        return True

    @guarded(_errors, "NetworkMode write", False)
    def _on_network_mode(self, path: str, value: Any) -> bool:
        return _finite_number(value) and value >= 0

    @guarded(_errors, "Link/ChargeVoltage write", False)
    def _on_link_voltage(self, path: str, value: Any) -> bool:
        if not _finite_number(value):
            return False
        self.policy.update_link(float(value), None, self._clock())
        return True

    @guarded(_errors, "Link/ChargeCurrent write", False)
    def _on_link_current(self, path: str, value: Any) -> bool:
        if not _finite_number(value) or value < 0:
            return False
        self.policy.update_link(None, float(value), self._clock())
        return True

    @guarded(_errors, "Override write", False)
    def _on_override(self, path: str, value: Any) -> bool:
        if isinstance(value, bool) or value not in (OVERRIDE_AUTO, OVERRIDE_ON, OVERRIDE_OFF):
            return False
        mode = int(value)
        expiry = override_expiry(mode, self._service["/Control/OverrideTimeout"], self._time())
        if self._driver is not None:
            self._driver.set_override(mode, expiry_to_datetime(expiry))
        return True

    @guarded(_errors, "OverrideTimeout write", False)
    def _on_override_timeout(self, path: str, value: Any) -> bool:
        if not _finite_number(value) or value < 0:
            return False
        self.settings["OverrideTimeout"] = int(value)
        return True

    def bind(self, driver: Any) -> None:
        """Connect the driver: new override writes are routed to it."""
        self._driver = driver

    # -- driver-facing API ------------------------------------------------

    @property
    def mode_on(self) -> bool:
        return self._service["/Mode"] == 1

    @property
    def user_current_limit(self) -> float:
        v = self._service["/Settings/ChargeCurrentLimit"]
        return float(v) if _finite_number(v) else self.cfg.limits.max_current_a

    def soc_settings(self) -> SocSettings:
        """The GUI's SOC settings (the controller clamps bad values)."""
        g = self._service
        return SocSettings(
            g["/Settings/Soc/ScheduledMode"], g["/Settings/Soc/MinSocMode"],
            g["/Settings/Soc/ScheduledHysteresis"], g["/Settings/Soc/MinSocHysteresis"],
            g["/Settings/Soc/MinSocExitMargin"])

    def schedule_settings(self) -> ScheduleSettings:
        """The schedule source and the driver's own schedule."""
        values = {name: self._service["/Settings/" + name] for name in SCHEDULE_SETTINGS}
        return ScheduleSettings(values["Schedule/Source"], internal_slots(values),
                                values["Schedule/MinSoc"])

    def apply(self, paths: Dict[str, Any]) -> int:
        """Set only the values that changed. Returns the number changed."""
        n = 0
        for path, value in paths.items():
            if self._service[path] != value:
                self._service[path] = value
                n += 1
        return n

    def publish(self, snapshot: ShelfSnapshot, decision: Decision, now: float,
                window: WindowState, soc_directive: Optional[SocDirective] = None) -> None:
        paths = build_paths(snapshot, decision, self.cfg, self.max_units, window,
                            self.policy.link_active(now), soc_directive)
        # An override that lapsed in the window reads back as auto.
        paths["/Control/Override"] = window.override_mode
        if self.cfg.soc_enabled and getattr(self._driver, "schedule", None) is not None:
            paths["/Control/ScheduleSource"] = self._driver.schedule.active
        self._integrate_energy(snapshot.total_power_w, now)
        paths["/History/EnergyOut"] = round(self._energy_kwh, 3)
        self.apply(paths)

    def _integrate_energy(self, power_w: Optional[float], now: float) -> None:
        if self._last_energy_t is not None and power_w is not None and power_w > 0:
            dt = min(max(now - self._last_energy_t, 0.0), 5.0)
            self._energy_kwh += power_w * dt / 3.6e6
        self._last_energy_t = now
        if now - self._last_persist_t >= ENERGY_PERSIST_S:
            self.flush_settings(now)

    def flush_settings(self, now: Optional[float] = None) -> None:
        self.settings["EnergyOut"] = float(self._energy_kwh)
        self._last_persist_t = self._clock() if now is None else now

    @staticmethod
    def _text_for(path: str) -> Optional[Callable[[str, Any], str]]:
        if path == "/Soc/State":
            return lambda p, v: SOC_STATE_TEXT.get(v, "---")
        fmt = _TEXT.get(path)
        if fmt is None:
            return None
        return lambda p, v: fmt.format(v) if v is not None else "---"


__all__: List[str] = ["EssScheduleMonitor", "FlatpackDbusService", "MemorySettings",
                      "SocInputMonitor", "build_paths", "empty_snapshot", "expiry_to_datetime",
                      "internal_slots", "override_expiry",
                      "parse_instance", "parse_sim_schedule", "sanitize_ifname", "settings_table",
                      "slots_from_values", "soc_paths"]
