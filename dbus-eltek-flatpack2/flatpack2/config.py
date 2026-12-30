"""config.ini loading and validation.

``config.default.ini`` is read first, then an optional ``config.ini`` next to
it (or the file given with ``--config``) is merged over it. Unknown sections
or keys are errors. Everything else (bitrate, unit slots, timeouts...) is a
constant below, not a setting. Pure: no dbus, no velib.
"""
import configparser
import math
import os
import re
from dataclasses import dataclass, replace
from typing import List, Optional

from . import protocol
from .control import Limits
from .schedule import SOURCE_ESS, SOURCE_NAMES
from .shelf import ShelfConfig

DEFAULT_FILE = "config.default.ini"
USER_FILE = "config.ini"

#: The Flatpack2 bus is fixed at 125 kbit/s.
BITRATE = 125000
#: CAN controller auto-restart after a bus-off, ms.
RESTART_MS = 100
#: Unit slots pre-created on D-Bus (/Units/0 .. /Units/3); more are still controlled.
MAX_UNITS = 4
#: Over-voltage shutdown sits this far above the maximum charge voltage.
OVP_MARGIN_V = 2.0
#: Largest accepted [limits] output_offset_v, either way: more is a fault, not calibration.
MAX_OUTPUT_OFFSET_V = 0.3

#: section -> allowed keys.
_KEYS = {
    "can": {"interface"},
    "limits": {"max_voltage_v", "max_current_a", "park_on_zero_current", "output_offset_v"},
    "failsafe": {"voltage", "readback"},
    "soc": {"enabled", "schedule_source"},
}

#: A CAN interface spec: a netdev name or ``driver:<name>``. No leading '-'
#: (it would be taken for an option by ``ip``), nothing outside this set.
_IFACE_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


class ConfigError(ValueError):
    """Invalid or unsafe configuration."""


class InterfaceNotSetError(ConfigError):
    """``[can] interface`` is empty: the owner has not chosen a CAN port yet.

    Deliberately not defaulted: the wrong port on a Cerbo GX can be the BMS-Can
    port, and the driver would reconfigure it.
    """


def validate_interface(name: str) -> str:
    """Return ``name`` if it is a plausible interface spec, else raise ConfigError."""
    if not _IFACE_RE.match(name) or name.startswith("-"):
        raise ConfigError(
            f"invalid CAN interface {name!r}: use letters, digits and _ . : - only, "
            "not starting with '-' (e.g. can1 or driver:gs_usb)")
    return name


@dataclass(frozen=True)
class Config:
    interface: str = ""
    limits: Limits = Limits()
    #: EEPROM default the units fall back to without a controller (43.7 V = off).
    failsafe_v: float = protocol.VOLTAGE_MIN_V
    #: Read the EEPROM default back before writing (verified on a Flatpack2 HE).
    readback: bool = True
    #: SOC-aware control (docs/ARCHITECTURE.md): off = behaviour without the feature.
    soc_enabled: bool = False
    #: Calibration: real shelf output minus commanded voltage.
    output_offset_v: float = 0.0
    #: Starting value of /Settings/Schedule/Source (schedule.SOURCE_*); None = not given.
    schedule_source: Optional[int] = None

    @property
    def shelf(self) -> ShelfConfig:
        return ShelfConfig(max_voltage_v=self.limits.max_voltage_v,
                           ovp_voltage_v=self.limits.max_voltage_v + OVP_MARGIN_V,
                           failsafe_v=self.failsafe_v, readback=self.readback,
                           output_offset_v=self.output_offset_v)


def _read(paths: List[str]) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    parser.optionxform = str  # type: ignore[assignment]  # keys are case-sensitive
    for path in paths:
        try:
            with open(path) as fh:
                parser.read_file(fh)
        except OSError as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc
        except configparser.MissingSectionHeaderError as exc:
            raise ConfigError(
                f"{path}, line {exc.lineno}: key outside any section. Put keys under "
                "their [can], [limits], [failsafe] or [soc] section header.") from exc
        except configparser.Error as exc:
            raise ConfigError(f"{path}: {exc}") from exc
    return parser


def parse(parser: configparser.ConfigParser, require_interface: bool = True,
          require_current: bool = True) -> Config:
    """Turn a populated parser into a validated Config.

    ``require_interface=False`` skips the empty ``[can] interface`` check, for
    callers that supply the interface another way (``--interface``, simulation).
    ``require_current=False`` skips the ``[limits] max_current_a`` check; only
    simulation and the CLI (which never sets a current) may skip it.
    """
    raw = {}  # type: Dict[str, Dict[str, str]]
    for section in parser.sections():
        if section not in _KEYS:
            raise ConfigError(f"unknown section [{section}]")
        for key, value in parser.items(section):
            if key not in _KEYS[section]:
                raise ConfigError(f"unknown key '{key}' in [{section}]")
            raw.setdefault(section, {})[key] = value.strip()

    def number(section: str, key: str, default: float) -> float:
        text = raw.get(section, {}).get(key, "")
        if not text:
            return default
        try:
            return float(text)
        except ValueError:
            raise ConfigError(f"[{section}] {key} = {text!r}: not a number") from None

    def boolean(section: str, key: str) -> bool:
        text = raw.get(section, {}).get(key, "false").lower()
        if text not in ("true", "false"):
            raise ConfigError(f"[{section}] {key} = {text!r}: use true or false")
        return text == "true"

    interface = raw.get("can", {}).get("interface", "")
    if interface:
        validate_interface(interface)
    elif require_interface:
        raise InterfaceNotSetError(
            "[can] interface is not set. Choose the CAN port the Flatpack2 bus is "
            "connected to and set it in config.ini (see docs/INSTALL.md). Find ports with "
            "'ls /sys/class/net' (Venus 3.x: vecan0 = VE.Can, vecan1 = BMS-Can) and "
            "'ip -details -statistics link show <name>'. "
            "Never use the BMS-Can port (your battery BMS).")

    if require_current and not raw.get("limits", {}).get("max_current_a", ""):
        raise ConfigError(
            "[limits] max_current_a is not set. Set it in config.ini to the lowest "
            "current rating of the Flatpack2 DC cabling, fuse or busbar (A). DVCC limits "
            "battery charging, not your wiring, so there is no safe default.")
    try:
        limits = Limits(max_voltage_v=number("limits", "max_voltage_v", 53.5),
                        max_current_a=number("limits", "max_current_a", 100.0),
                        park_on_zero_current=boolean("limits", "park_on_zero_current"))
        limits.validate()
    except ValueError as exc:
        raise ConfigError(f"[limits] {exc}") from exc
    if limits.max_voltage_v > protocol.VOLTAGE_MAX_V:
        raise ConfigError(f"[limits] max_voltage_v must be <= {protocol.VOLTAGE_MAX_V}")

    offset_v = number("limits", "output_offset_v", 0.0)
    if not abs(offset_v) <= MAX_OUTPUT_OFFSET_V:        # also catches NaN
        raise ConfigError(f"[limits] output_offset_v must be within "
                          f"-{MAX_OUTPUT_OFFSET_V}..{MAX_OUTPUT_OFFSET_V} V")

    fs = raw.get("failsafe", {})
    text = fs.get("voltage", "").lower()
    failsafe_v = protocol.VOLTAGE_MIN_V
    if text not in ("", "off"):
        failsafe_v = number("failsafe", "voltage", 0.0)
        if not (math.isfinite(failsafe_v)
                and protocol.VOLTAGE_MIN_V <= failsafe_v <= limits.max_voltage_v):
            raise ConfigError(f"[failsafe] voltage must be 'off' or within "
                              f"{protocol.VOLTAGE_MIN_V}..{limits.max_voltage_v} V "
                              "([limits] max_voltage_v)")
    soc_enabled = boolean("soc", "enabled")
    name = raw.get("soc", {}).get("schedule_source", "").lower()
    if name and name not in SOURCE_NAMES:
        raise ConfigError(f"[soc] schedule_source = {name!r}: use {', '.join(SOURCE_NAMES)}")
    source = SOURCE_NAMES.get(name)
    if source not in (None, SOURCE_ESS) and not soc_enabled:
        # Without the SOC layer only ESS's schedule is used: never ignore the choice silently.
        raise ConfigError(f"[soc] schedule_source = {name} needs [soc] enabled = true")
    return Config(interface, limits, failsafe_v, boolean("failsafe", "readback"),
                  soc_enabled, offset_v, source)


def load(path: Optional[str] = None, base_dir: Optional[str] = None,
         require_interface: bool = True, require_current: bool = True) -> Config:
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
    return parse(_read(files), require_interface, require_current)


def replace_interface(cfg: Config, interface: str) -> Config:
    """cfg with ``interface`` overridden (``--interface``, or the resolved netdev name)."""
    if not interface:
        raise ConfigError("--interface must not be empty")
    return replace(cfg, interface=validate_interface(interface))
