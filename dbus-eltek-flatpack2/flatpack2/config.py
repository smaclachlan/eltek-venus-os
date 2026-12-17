"""config.ini loading and validation.

``config.default.ini`` is read first, then an optional ``config.ini`` next to
it (or the file given with ``--config``) is merged over it. Produces typed
objects; raises ``ConfigError`` with a clear message for anything wrong.
Pure: no dbus, no velib.
"""
import configparser
import logging
import os
import re
from dataclasses import dataclass, fields, replace
from typing import Dict, List, Optional

from . import protocol
from .control import Limits
from .shelf import ShelfConfig
from .store import DEFAULT_STORE_PATH
from .window import WindowConfig

log = logging.getLogger(__name__)

DEFAULT_FILE = "config.default.ini"
USER_FILE = "config.ini"
MAX_UNITS_LIMIT = 16
#: A CAN interface spec: a netdev name or ``driver:<name>``. No leading '-'
#: (it would be taken for an option by ``ip``), nothing outside this set.
_IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


def validate_interface(name: str) -> str:
    """Return ``name`` if it is a plausible interface spec, else raise ConfigError."""
    if not _IFACE_RE.match(name) or name.startswith("-"):
        raise ConfigError(
            f"invalid CAN interface {name!r}: use letters, digits and _ . : - only, "
            "not starting with '-' (e.g. can1 or driver:gs_usb)")
    return name


class ConfigError(ValueError):
    """Invalid or unsafe configuration."""


class InterfaceNotSetError(ConfigError):
    """``[can] interface`` is empty: the owner has not chosen a CAN port yet.

    Deliberately not defaulted: the wrong port on a Cerbo GX can be the BMS-Can
    port, and the driver would reconfigure it.
    """


@dataclass(frozen=True)
class CanConfig:
    interface: str = ""               # must be chosen by the owner (no default port)
    bitrate: int = 125000
    configure_link: bool = True
    restart_ms: int = 100
    #: Allow configure_link to reconfigure an interface that is already UP at a
    #: different bitrate (normally refused: it is probably someone else's bus).
    force_reconfigure: bool = False


@dataclass(frozen=True)
class FailsafeConfig:
    """Comms-failure fail-safe: the EEPROM default voltage (ARCHITECTURE 7.3a)."""
    mode: str = "off"                 # 'off' | 'charge'
    charge_voltage_v: float = 52.0
    #: Read the EEPROM default back before and after writing it (experimental
    #: frame, not bench-verified; /Control/FailsafeVerified stays None until it
    #: confirms).
    readback: bool = False
    #: False only for a legacy empty ``[shelf] default_voltage``: the driver
    #: then never writes the EEPROM default.
    managed: bool = True

    @property
    def voltage_v(self) -> Optional[float]:
        """The EEPROM default to hold, or None if the driver must not write it."""
        if not self.managed:
            return None
        return protocol.DEFAULT_VOLTAGE_MIN if self.mode == "off" else self.charge_voltage_v


@dataclass(frozen=True)
class Config:
    can: CanConfig
    shelf: ShelfConfig
    limits: Limits
    max_units: int
    units_file: Optional[str]
    window: WindowConfig = WindowConfig()
    failsafe: FailsafeConfig = FailsafeConfig()

    @property
    def failsafe_voltage(self) -> Optional[float]:
        """EEPROM default (fail-safe) voltage, or None if never written."""
        return self.failsafe.voltage_v


def _bool(s: str) -> bool:
    v = s.strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"not a boolean: {s!r}")


def _int(s: str) -> int:
    return int(s.strip())


def _float(s: str) -> float:
    return float(s.strip())


def _str(s: str) -> str:
    return s.strip()


# section -> key -> converter
_SCHEMA = {
    "can": {"interface": _str, "bitrate": _int, "configure_link": _bool, "restart_ms": _int,
            "force_reconfigure": _bool},
    "shelf": {"max_units": _int, "units_file": _str, "default_voltage": _str,
              "max_unit_current": _float},
    "failsafe": {"mode": _str, "charge_voltage": _float, "readback": _bool,
                 "verify_readback": _bool},
    "window": {"respect_ess_soc_target": _bool, "no_schedule_policy": _str},
    "limits": {f.name: (_bool if f.type in (bool, "bool") else _float) for f in fields(Limits)},
}  # type: Dict[str, Dict[str, Callable[[str], object]]]


def _read(paths: List[str]) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    parser.optionxform = str  # type: ignore[assignment]  # keys are case-sensitive
    for path in paths:
        try:
            with open(path) as fh:
                parser.read_file(fh)
        except OSError as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
        except configparser.Error as exc:
            raise ConfigError(f"{path}: {exc}") from exc
    return parser


def _typed(parser: configparser.ConfigParser) -> Dict[str, Dict[str, object]]:
    out = {}  # type: Dict[str, Dict[str, object]]
    for section in parser.sections():
        if section not in _SCHEMA:
            raise ConfigError(f"unknown section [{section}]")
        out[section] = {}
        for key, raw in parser.items(section):
            conv = _SCHEMA[section].get(key)
            if conv is None:
                raise ConfigError(f"unknown key '{key}' in [{section}]")
            try:
                out[section][key] = conv(raw)
            except ValueError as exc:
                raise ConfigError(f"[{section}] {key} = {raw!r}: {exc}") from exc
    return out


def _failsafe(data: Dict[str, object], legacy: Optional[str],
              limits: Limits) -> FailsafeConfig:
    """Build the [failsafe] config; ``legacy`` is the raw [shelf] default_voltage
    (None if the key is absent)."""
    lo, hi = protocol.DEFAULT_VOLTAGE_MIN, limits.max_voltage_v
    mode = str(data.get("mode", "off")).lower()
    if mode not in ("off", "charge"):
        raise ConfigError("[failsafe] mode must be 'off' or 'charge'")
    volts = float(data.get("charge_voltage", 52.0))  # type: ignore[arg-type]
    managed = True
    if legacy is not None:
        if data:
            log.warning("[shelf] default_voltage is deprecated and ignored because "
                        "[failsafe] is set")
        elif legacy:
            try:
                volts = float(legacy)
            except ValueError:
                raise ConfigError(
                    f"[shelf] default_voltage = {legacy!r}: not a number") from None
            mode = "charge"
            log.warning("[shelf] default_voltage is deprecated; treating it as "
                        "[failsafe] mode = charge, charge_voltage = %s", legacy)
        else:
            managed = False
            log.warning("[shelf] default_voltage is deprecated; empty means the driver "
                        "never writes the EEPROM default. Use [failsafe] instead")
    if not (lo <= volts <= hi):  # also rejects NaN
        raise ConfigError(f"[failsafe] charge_voltage must be within {lo}..{hi} V "
                          "([limits] max_voltage_v)")
    if "verify_readback" in data:
        log.warning("[failsafe] verify_readback is DEPRECATED: use 'readback'")
    readback = bool(data.get("readback", data.get("verify_readback", False)))
    return FailsafeConfig(mode, volts, readback, managed)


def parse(parser: configparser.ConfigParser, require_interface: bool = True) -> Config:
    """Turn a populated parser into a validated Config.

    ``require_interface=False`` skips the empty ``[can] interface`` check, for
    callers that supply the interface another way (``--interface``, simulation).
    """
    data = _typed(parser)
    can_d = data.get("can", {})
    shelf_d = data.get("shelf", {})
    limits_d = data.get("limits", {})
    window_d = data.get("window", {})
    failsafe_d = data.get("failsafe", {})

    can = CanConfig(**can_d)  # type: ignore[arg-type]
    if can.interface:
        validate_interface(can.interface)
    if require_interface and not can.interface:
        raise InterfaceNotSetError(
            "[can] interface is not set. Choose the CAN port the Flatpack2 bus is "
            "connected to and set it in config.ini (see docs/INSTALL.md). Find ports with "
            "'cat /etc/venus/canbus_ports' and 'ip -details link show type can'. "
            "Never use the BMS-Can (Pylontech) port.")
    if can.bitrate <= 0 or can.restart_ms < 0:
        raise ConfigError("[can] bitrate must be > 0 and restart_ms >= 0")

    max_units = int(shelf_d.get("max_units", 4))  # type: ignore[call-overload]
    if not 1 <= max_units <= MAX_UNITS_LIMIT:
        raise ConfigError(f"[shelf] max_units must be 1..{MAX_UNITS_LIMIT}")
    units_file = str(shelf_d.get("units_file", DEFAULT_STORE_PATH)) or None

    try:
        limits = Limits(**limits_d)  # type: ignore[arg-type]
        limits.validate()
    except ValueError as exc:
        raise ConfigError(f"[limits] {exc}") from exc

    failsafe = _failsafe(failsafe_d, str(shelf_d["default_voltage"]).strip()
                         if "default_voltage" in shelf_d else None, limits)
    unit_a = float(shelf_d.get("max_unit_current", 41.7))  # type: ignore[arg-type]
    if not 0 < unit_a < 6553.4:
        raise ConfigError("[shelf] max_unit_current must be > 0")

    shelf = ShelfConfig(max_voltage_v=limits.max_voltage_v, ovp_voltage_v=limits.ovp_voltage_v,
                        failsafe_v=failsafe.voltage_v, readback=failsafe.readback,
                        max_unit_current_a=unit_a)

    if "respect_ess_soc_target" in window_d:
        # Removed feature (it read the wrong ESS flag). Not an error: old
        # configs must still start.
        window_d = {k: v for k, v in window_d.items() if k != "respect_ess_soc_target"}
        log.warning("[window] respect_ess_soc_target is DEPRECATED and ignored: the "
                    "SoC-target park was removed (DVCC and the BMS taper charging near "
                    "full). Delete the line from config.ini")
    try:
        window = WindowConfig(**window_d)  # type: ignore[arg-type]
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"[window] {exc}") from exc
    return Config(can=can, shelf=shelf, limits=limits, max_units=max_units,
                  units_file=units_file, window=window, failsafe=failsafe)


def load(path: Optional[str] = None, base_dir: Optional[str] = None,
         require_interface: bool = True) -> Config:
    """Load defaults, then merge ``path`` (or ``config.ini`` in ``base_dir``) over them.

    ``base_dir`` defaults to the directory above this package, where
    ``config.default.ini`` is installed.
    """
    base = base_dir or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    files = [os.path.join(base, DEFAULT_FILE)]
    if path:
        if not os.path.isfile(path):
            raise ConfigError(f"config file not found: {path}")
        files.append(path)
    else:
        user = os.path.join(base, USER_FILE)
        if os.path.isfile(user):
            files.append(user)
    return parse(_read(files), require_interface)


def replace_interface(cfg: Config, interface: str) -> Config:
    """cfg with [can] interface overridden (the --interface option)."""
    if not interface:
        raise ConfigError("--interface must not be empty")
    validate_interface(interface)
    return replace(cfg, can=replace(cfg.can, interface=interface))
