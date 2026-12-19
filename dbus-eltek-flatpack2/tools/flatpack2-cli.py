#!/usr/bin/env python3
"""Flatpack2 commissioning and diagnostics tool (docs/INSTALL.md).

    flatpack2-cli.py scan [--seconds N]
    flatpack2-cli.py info <serial-hex|id>
    flatpack2-cli.py sniff [--raw] [--seconds N]
    flatpack2-cli.py park [--seconds N]
    flatpack2-cli.py release
    flatpack2-cli.py set-default-voltage <V> --yes-i-understand [--readback] [--max-voltage V]
    flatpack2-cli.py read-default-voltage
    flatpack2-cli.py setpoint --voltage V --current A [--seconds N] [--ovp V] [--max-voltage V]

``set-default-voltage`` and ``setpoint`` also take --allow-43.5 (bench only): it lowers the
43.7 V floor to 43.5 V, the documented Flatpack2 minimum, to test whether a unit accepts it.

Settings come from the driver's config (config.default.ini plus config.ini, or
--config); --interface overrides ``[can] interface``.

This tool is a *second controller*. It refuses to run while the driver
service is up (two controllers on one bus fight over the rectifiers), unless
--force is given. If ``svstat`` is missing it cannot tell, so it refuses too
(fails closed; --force overrides). ``sniff`` only listens, so it is allowed
while the service runs (unless --configure-link is also given).

``set-default-voltage`` writes rectifier EEPROM. The voltage must be within
43.7..57.6 V and not above ``[limits] max_voltage_v`` unless --max-voltage is
given (still <= 57.6 V). The write is sent only once every unit is online, has
sent a status frame after our login, and has been logged in for the shelf's
settle time. With --readback every unit's current default
is read first and nothing is written if they all already match. A successful
write is recorded in the driver's unit store.

``park`` and ``release`` drive the bus with the driver's own state machine
(``flatpack2.shelf.ShelfManager``, ticked every 100 ms, EEPROM fail-safe off), so they send
exactly the frames the driver sends (logins, park keepalives, floor setpoint, enumeration
prompts, polls) and cannot drift from it. They act on every unit on the bus, as the driver
does. ``park`` holds for --seconds, then releases.

``setpoint`` logs the units in and broadcasts a voltage and a TOTAL current limit (split
across the units) every second until Ctrl-C or --seconds, like the driver does. Afterwards
the units revert to their EEPROM default voltage after ~13 s. Bench use only.

All logic lives in functions that take an injectable ``Bus`` (transport,
clock, sleep, pump) so tests can run it against the simulator.

Python 3.8+ syntax only.
"""
import argparse
import dataclasses
import math
import os
import re
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from flatpack2 import config  # noqa: E402
from flatpack2 import protocol as p  # noqa: E402
from flatpack2.link import (  # noqa: E402
    CommandResult,
    LinkConfigurator,
    default_runner,
    resolve_interface,
)
from flatpack2.protocol import Frame  # noqa: E402
from flatpack2.shelf import (  # noqa: E402
    ENUM_DELAY_S,
    FAILSAFE_TOLERANCE_V,
    LOGIN_REFRESH_S,
    RELEASE_REPEATS,
    RELEASE_SPACING_S,
    SETPOINT_INTERVAL_S,
    SETTLE_S,
    STALE_S,
    ShelfConfig,
    ShelfManager,
)
from flatpack2.simulator import decode_command  # noqa: E402
from flatpack2.store import DEFAULT_STORE_PATH, UnitStore  # noqa: E402
from flatpack2.transport import SocketCanTransport, TransportError  # noqa: E402

SERVICE_PATH = "/service/dbus-eltek-flatpack2"
Runner = Callable[[List[str]], CommandResult]


class CliError(Exception):
    """A user-facing failure. ``code`` is the process exit status."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Bus: transport + time. Everything below is testable with fake time.
# ---------------------------------------------------------------------------

class Observer:
    """Collects what rectifiers say. Pure: feed() frames, read the dicts."""

    def __init__(self) -> None:
        self.units = {}  # type: Dict[bytes, int]          # serial -> id (0 = none)
        self.status = {}  # type: Dict[int, p.Status]       # id -> last status
        self.capability = {}  # type: Dict[int, float]
        self.identity = {}  # type: Dict[Tuple[int, int], bytes]
        self.bits = {}  # type: Dict[Tuple[int, str], int]
        self.park_acks = {}  # type: Dict[int, float]        # id -> acked park voltage
        self.default_voltage = {}  # type: Dict[int, float]  # id -> EEPROM default
        self._assembler = p.IdentityAssembler()

    def feed(self, frame: Frame) -> Optional[object]:
        msg = p.decode(frame)
        if isinstance(msg, p.Hello):
            self.units.setdefault(msg.serial, 0)
        elif isinstance(msg, p.LoginRequest):
            if msg.unit_id or msg.serial not in self.units:
                self.units[msg.serial] = msg.unit_id
        elif isinstance(msg, p.Status):
            self.status[msg.unit_id] = msg
        elif isinstance(msg, p.Capability):
            self.capability[msg.unit_id] = msg.max_current_a
        elif isinstance(msg, p.IdentityChunk):
            raw = self._assembler.feed(msg)
            if raw is not None:
                self.identity[(msg.unit_id, msg.selector)] = raw
        elif isinstance(msg, p.AlarmBits):
            self.bits[(msg.unit_id, msg.kind)] = msg.bits
        elif isinstance(msg, p.ParkAck):
            self.park_acks[msg.unit_id] = msg.voltage_v
        elif isinstance(msg, p.DefaultVoltage):
            self.default_voltage[msg.unit_id] = msg.voltage_v
        return msg

    def text(self, unit_id: int, selector: int) -> Optional[str]:
        raw = self.identity.get((unit_id, selector))
        return None if raw is None else p.identity_text(raw)


class Bus:
    """A transport plus a clock. ``pump`` is called before every receive.

    Tests pass a fake clock, a sleep that advances it, and a pump that steps
    the simulator. On real hardware pump is None.
    """

    def __init__(self, transport, observer: Optional[Observer] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 pump: Optional[Callable[[], None]] = None, tick_s: float = 0.01,
                 log: Callable[[str], None] = print) -> None:
        self.transport = transport
        self.obs = observer if observer is not None else Observer()
        self.clock = clock
        self.sleep = sleep
        self.pump = pump
        self.tick_s = tick_s
        self.log = log

    def send(self, frame: Frame) -> bool:
        sent = self.transport.send(frame)
        if not sent:
            self.log("warning: CAN transmit buffer full, frame dropped")
        return sent

    def run_for(self, seconds: float,
                on_frame: Optional[Callable[[Frame], None]] = None,
                refresh: Optional[Callable[[], None]] = None,
                refresh_every: float = 2.0) -> None:
        """Listen for ``seconds``; optionally call ``refresh`` periodically (first at once)."""
        end = self.clock() + seconds
        next_refresh = self.clock()
        while True:
            now = self.clock()
            if refresh is not None and now >= next_refresh:
                refresh()
                next_refresh = now + refresh_every
            if self.pump is not None:
                self.pump()
            for frame in self.transport.recv_all():
                self.obs.feed(frame)
                if on_frame is not None:
                    on_frame(frame)
            if self.clock() >= end:
                return
            self.sleep(self.tick_s)


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------

_UP_RE = re.compile(r":\s+up\b")


def check_service_not_running(force: bool, runner: Runner = default_runner) -> None:
    """Refuse while the driver service is up; fail closed when svstat cannot tell."""
    if force:
        return
    res = runner(["svstat", SERVICE_PATH])
    if res.returncode == 127:       # default_runner: command missing or hung
        raise CliError(
            "cannot run svstat, so I cannot tell whether the dbus-eltek-flatpack2 service "
            "is running (two controllers on one bus fight over the rectifiers). Run this on "
            "the GX device, or pass --force if you are sure the driver is not running.", 2)
    if _UP_RE.search(res.stdout):
        raise CliError(
            "The dbus-eltek-flatpack2 service is running on this machine. This tool is a second "
            "controller: two controllers on one bus send conflicting logins and setpoints, so "
            "the rectifiers would see a fight between them.\n"
            f"Stop the service first (svc -d {SERVICE_PATH}), run this tool, then start it "
            f"again (svc -u {SERVICE_PATH}). Use --force to override.", 2)


def validate_default_voltage(volts: float, max_voltage: float,
                             floor_v: float = p.VOLTAGE_MIN_V) -> None:
    lo, hi = floor_v, p.VOLTAGE_MAX_V
    if not (lo <= volts <= hi):
        raise CliError(f"{volts:.2f} V is outside the allowed range {lo}..{hi} V", 2)
    if max_voltage > hi:
        raise CliError(f"max voltage {max_voltage:.2f} V is above the protocol limit {hi} V", 2)
    if volts > max_voltage:
        raise CliError(f"{volts:.2f} V is above the max voltage {max_voltage:.2f} V "
                       "([limits] max_voltage_v in config, or --max-voltage). Raise it only "
                       "if your battery's maximum charge voltage allows it.", 2)


# ---------------------------------------------------------------------------
# Operations
# ---------------------------------------------------------------------------

def discover(bus: Bus, seconds: float) -> Dict[bytes, int]:
    """Send the enumeration prompt (twice) and collect serial -> id."""
    bus.send(p.enumeration_prompt())
    bus.run_for(seconds / 2.0)
    bus.send(p.enumeration_prompt())
    bus.run_for(seconds / 2.0)
    return dict(bus.obs.units)


def allocate_ids(units: Dict[bytes, int]) -> Dict[bytes, int]:
    """Give every unit an id: keep existing ones, assign the lowest free to the rest."""
    result = dict(units)
    taken = {i for i in result.values() if i}
    free = (i for i in range(p.UNIT_ID_MIN, p.UNIT_ID_MAX + 1) if i not in taken)
    for serial in sorted(result):
        if not result[serial]:
            try:
                result[serial] = next(free)
            except StopIteration:
                raise CliError("no free unit ids") from None
    return result


def login_all(bus: Bus, ids: Dict[bytes, int], seconds: float = 1.0) -> None:
    """Log every unit in and keep the logins fresh for ``seconds``."""
    def refresh() -> None:
        for serial, uid in sorted(ids.items()):
            bus.send(p.login(uid, serial))
    bus.run_for(seconds, refresh=refresh, refresh_every=0.25)


@dataclasses.dataclass
class ScanEntry:
    serial: bytes
    unit_id: int
    model: Optional[str]
    status: Optional[p.Status]


def scan(bus: Bus, seconds: float = 5.0) -> List[ScanEntry]:
    units = discover(bus, seconds)
    for uid in sorted({i for i in units.values() if i}):
        bus.send(p.read_identity(uid, p.SEL_MODEL))
    bus.run_for(1.0)
    return [ScanEntry(s, i, bus.obs.text(i, p.SEL_MODEL), bus.obs.status.get(i))
            for s, i in sorted(units.items())]


def format_scan(entries: List[ScanEntry]) -> str:
    if not entries:
        return "No Flatpack2 units found."
    lines = ["{:<14} {:>3}  {:<22} {}".format("SERIAL", "ID", "MODEL", "STATUS")]
    for e in entries:
        st = "-"
        if e.status is not None:
            v = "?" if e.status.voltage_v is None else f"{e.status.voltage_v:.2f}"
            a = "?" if e.status.current_a is None else f"{e.status.current_a:.1f}"
            st = f"{state_name(e.status.state)} {v} V {a} A"
        lines.append("{:<14} {:>3}  {:<22} {}".format(
            e.serial.hex(), e.unit_id or "-", e.model or "-", st))
    return "\n".join(lines)


def state_name(state: int) -> str:
    return {p.STATE_NORMAL: "normal", p.STATE_WARNING: "warning", p.STATE_ALARM: "alarm",
            p.STATE_WALKIN: "walk-in"}.get(state, f"0x{state:02X}")


def parse_target(text: str) -> Tuple[Optional[bytes], Optional[int]]:
    """12 hex digits (separators allowed) is a serial; anything else is a unit id."""
    cleaned = re.sub(r"[:\-\s]", "", text)
    if len(cleaned) == 12 and re.fullmatch(r"[0-9a-fA-F]+", cleaned):
        return bytes.fromhex(cleaned), None
    try:
        uid = int(text, 0)
    except ValueError:
        raise CliError(f"cannot parse {text!r}: give a 12-digit hex serial or a unit id",
                       2) from None
    if not (p.UNIT_ID_MIN <= uid <= p.UNIT_ID_MAX):
        raise CliError(f"unit id must be {p.UNIT_ID_MIN}..{p.UNIT_ID_MAX}", 2)
    return None, uid


_INFO_SELECTORS = (p.SEL_MODEL, p.SEL_PART_NUMBER, p.SEL_BUILD_YEAR, p.SEL_BUILD_MONTH,
                   p.SEL_BUILD_DAY)


def info(bus: Bus, target: str, seconds: float = 2.0) -> str:
    """Identity, capability, status and alarms of one unit. The unit is logged in
    (with an allocated id if it has none) so that it answers."""
    parse_target(target)
    ids = select_ids(target, discover(bus, seconds))
    (serial, uid), = ids.items()
    login_all(bus, ids, 1.0)
    bus.send(p.read_capability(uid))
    for sel in _INFO_SELECTORS:
        bus.send(p.read_identity(uid, sel))
    bus.send(p.read_warnings(uid))
    bus.send(p.read_alarms(uid))
    bus.run_for(1.5, refresh=lambda: bus.send(p.login(uid, serial)))

    o = bus.obs
    lines = [f"serial:      {serial.hex()}", f"unit id:     {uid}"]
    lines.append("model:       {}".format(o.text(uid, p.SEL_MODEL) or "-"))
    lines.append("part number: {}".format(o.text(uid, p.SEL_PART_NUMBER) or "-"))
    raw_year = o.identity.get((uid, p.SEL_BUILD_YEAR))
    month = o.identity.get((uid, p.SEL_BUILD_MONTH))
    day = o.identity.get((uid, p.SEL_BUILD_DAY))
    if raw_year and len(raw_year) >= 2 and month and day:
        year = raw_year[0] | (raw_year[1] << 8)
        lines.append(f"build date:  {year:04d}-{month[0]:02d}-{day[0]:02d}")
    else:
        lines.append("build date:  -")
    cap = o.capability.get(uid)
    lines.append("max current: {}".format("-" if cap is None else f"{cap:.1f} A"))
    st = o.status.get(uid)
    if st is not None:
        lines.append(f"status:      {state_name(st.state)} V={st.voltage_v} A={st.current_a} "
                     f"Vin={st.input_vac} intake={st.intake_c}C exhaust={st.exhaust_c}C")
    for kind in ("warning", "alarm"):
        bits = o.bits.get((uid, kind))
        if bits is None:
            lines.append("{}s:{} -".format(kind, " " * (10 - len(kind))))
        else:
            names = ", ".join(p.describe_bits(bits)) or "none"
            lines.append("{}s:{} 0x{:04X} ({})".format(kind, " " * (10 - len(kind)), bits, names))
    return "\n".join(lines)


def set_default_voltage(bus: Bus, volts: float, max_voltage: float,
                        store: Optional[UnitStore] = None, discover_s: float = 3.0,
                        readback: bool = False,
                        floor_v: float = p.VOLTAGE_MIN_V) -> Tuple[Optional[Frame], int]:
    """Log in all units and write the EEPROM default voltage. Returns (frame, unit
    count); the frame is None when ``readback`` found every unit already holding
    ``volts`` (nothing written).

    ``store`` (the driver's unit store) learns what the units now hold, and only
    after the write was sent; a write also counts toward its lifetime cap.
    Without it the driver would keep believing the previous value."""
    validate_default_voltage(volts, max_voltage, floor_v)
    units = discover(bus, discover_s)
    if not units:
        raise CliError("no units answered; check wiring, termination and the interface")
    ids = allocate_ids(units)
    bus.log(f"found {len(ids)} unit(s)")
    verify_write_preconditions(bus, ids)
    frame = p.write_default_voltage(volts, floor_v)
    bus.log("logged in {} unit(s): {}".format(
        len(ids), ", ".join(f"{i}={s.hex()}" for s, i in sorted(ids.items()))))
    wrote = True
    if readback:
        held = read_defaults(bus, ids)
        if len(held) == len(ids) and all(abs(v - volts) <= FAILSAFE_TOLERANCE_V
                                         for v in held.values()):
            bus.log(f"every unit already holds {volts:.2f} V; not writing")
            frame, wrote = None, False
    if frame is not None:
        bus.log("writing")
        bus.log("sending EEPROM default write: id=0x{:08X} data={}".format(
            frame.can_id, frame.data.hex(" ")))
        if not bus.send(frame):
            raise CliError("the write was not sent; nothing was recorded")
        # Keep the logins alive a little so the write is not racing a logout.
        login_all(bus, ids, 1.0)
    bus.log("done")
    if store is not None:
        store.record_failsafe(list(ids), volts, wrote)
        if not store.healthy:
            bus.log(f"warning: unit store {store.path} could not be saved; the driver may "
                    "write the default again")
    return frame, len(ids)


def verify_write_preconditions(bus: Bus, ids: Dict[bytes, int]) -> None:
    """Log all units in for the shelf's settle time, then require that each unit
    is online and has sent a status frame after our login. Raises CliError
    otherwise, before anything is written."""
    bus.log(f"logging in and waiting ~{SETTLE_S + 0.5:.0f} s for the units to settle")
    bus.obs.status.clear()
    seen = {}  # type: Dict[int, float]      # unit id -> clock of the last status frame

    def refresh() -> None:
        for serial, uid in sorted(ids.items()):
            bus.send(p.login(uid, serial))

    def note(frame: Frame) -> None:
        msg = p.decode(frame)
        if isinstance(msg, p.Status):
            seen[msg.unit_id] = bus.clock()

    bus.run_for(SETTLE_S + 0.5, on_frame=note, refresh=refresh, refresh_every=LOGIN_REFRESH_S)
    now = bus.clock()
    problems = []
    for serial, uid in sorted(ids.items()):
        last = seen.get(uid)
        if last is None:
            problems.append(f"unit {uid} ({serial.hex()}) sent no status after login")
        elif now - last > STALE_S:
            problems.append(f"unit {uid} ({serial.hex()}) is no longer online")
    if problems:
        raise CliError("refusing the EEPROM write, nothing was written: "
                       + "; ".join(problems), 1)


# ---------------------------------------------------------------------------
# park / release / read-default-voltage (hardware validation)
# ---------------------------------------------------------------------------

def select_ids(target: str, units: Dict[bytes, int]) -> Dict[bytes, int]:
    """Resolve ``all`` / a serial / a unit id to {serial: id} among discovered units,
    allocating ids to logged-out units (they must be logged in to be addressed)."""
    if not units:
        raise CliError("no units answered; check wiring, termination and the interface")
    ids = allocate_ids(units)
    if target.strip().lower() == "all":
        return ids
    serial, uid = parse_target(target)
    if serial is not None:
        if serial not in ids:
            raise CliError(f"no unit with serial {serial.hex()} answered")
        return {serial: ids[serial]}
    chosen = {s: i for s, i in ids.items() if i == uid}
    if not chosen:
        raise CliError(f"no unit with id {uid} answered")
    return chosen


def _unit_lines(bus: Bus, ids: Dict[bytes, int]) -> List[str]:
    lines = []
    for serial, uid in sorted(ids.items()):
        st = bus.obs.status.get(uid)
        ack = bus.obs.park_acks.get(uid)
        cur = "?" if st is None or st.current_a is None else f"{st.current_a:.1f} A"
        volt = "?" if st is None or st.voltage_v is None else f"{st.voltage_v:.2f} V"
        state = "?" if st is None else state_name(st.state)
        lines.append("  id {:>2} {}  {:<8} {:>8} {:>9}  park ack: {}".format(
            uid, serial.hex(), state, volt, cur,
            "none" if ack is None else f"{ack:.1f} V"))
    return lines


#: The driver ticks its shelf this often (TICK_MS in dbus-eltek-flatpack2.py).
TICK_S = 0.1


def drive_shelf(bus: Bus, shelf: ShelfManager, seconds: float) -> None:
    """Run the driver's loop for ``seconds``: feed received frames to the shelf, send its
    replies, and tick it every TICK_S."""
    def on_frame(frame: Frame) -> None:
        for reply in shelf.on_frame(frame, bus.clock()):
            bus.send(reply)
    bus.run_for(seconds, on_frame=on_frame, refresh=lambda: shelf.tick(bus.clock(), bus.send),
                refresh_every=TICK_S)


def make_shelf(cfg: ShelfConfig, store: UnitStore, parked: bool) -> ShelfManager:
    """The driver's shelf, commanding the floor voltage and no current, with no EEPROM writes."""
    shelf = ShelfManager(dataclasses.replace(cfg, failsafe_v=None), store)
    shelf.set_output(p.VOLTAGE_MIN_V, 0.0)      # what the driver commands when parked
    shelf.set_parked(parked)
    return shelf


def release_shelf(shelf: ShelfManager) -> None:
    """Release every unit, including ones that were never parked by this process."""
    shelf.set_parked(False)
    for unit in shelf.units.values():
        unit.release_left = RELEASE_REPEATS


def _unit_lines(bus: Bus, shelf: ShelfManager) -> List[str]:
    lines = []
    for unit in sorted(shelf.units.values(), key=lambda u: u.unit_id or 0):
        uid = unit.unit_id
        st = bus.obs.status.get(uid)
        ack = bus.obs.park_acks.get(uid)
        cur = "?" if st is None or st.current_a is None else f"{st.current_a:.1f} A"
        volt = "?" if st is None or st.voltage_v is None else f"{st.voltage_v:.2f} V"
        state = "?" if st is None else state_name(st.state)
        lines.append("  id {:>2} {}  {:<8} {:>8} {:>9}  park ack: {}".format(
            uid, unit.serial.hex(), state, volt, cur,
            "none" if ack is None else f"{ack:.1f} V"))
    return lines


def _release_and_report(bus: Bus, shelf: ShelfManager) -> List[str]:
    release_shelf(shelf)
    bus.obs.park_acks.clear()
    drive_shelf(bus, shelf, (RELEASE_REPEATS - 1) * RELEASE_SPACING_S + 1.0)
    return ["after release:"] + _unit_lines(bus, shelf)


def _require_units(shelf: ShelfManager) -> None:
    if not shelf.units:
        raise CliError("no units answered; check wiring, termination and the interface")


def park_units(bus: Bus, cfg: ShelfConfig, store: UnitStore, seconds: float = 30.0,
               discover_s: float = ENUM_DELAY_S + 1.0) -> str:
    """Park every unit for ``seconds`` with the driver's state machine, then release.

    ``discover_s`` is how long units get to answer the shelf's first enumeration prompt;
    the hold time starts after it. Returns a report: acks and output current while
    parked, and after release.
    """
    if seconds <= 0:
        raise CliError("--seconds must be > 0", 2)
    shelf = make_shelf(cfg, store, parked=True)
    drive_shelf(bus, shelf, discover_s)
    _require_units(shelf)
    bus.log("parking {} unit(s) for {:g} s: {}".format(
        len(shelf.units), seconds,
        ", ".join(f"{u.unit_id}={u.serial.hex()}" for u in shelf.units.values())))
    drive_shelf(bus, shelf, seconds)
    return "\n".join(["while parked:"] + _unit_lines(bus, shelf) + _release_and_report(bus, shelf))


def release_units(bus: Bus, cfg: ShelfConfig, store: UnitStore,
                  discover_s: float = ENUM_DELAY_S + 1.0) -> str:
    """Send the release frames to every unit, driven by the driver's state machine."""
    shelf = make_shelf(cfg, store, parked=False)
    drive_shelf(bus, shelf, discover_s)
    _require_units(shelf)
    bus.log("releasing {} unit(s): {}".format(
        len(shelf.units), ", ".join(f"{u.unit_id}={u.serial.hex()}" for u in shelf.units.values())))
    return "\n".join(_release_and_report(bus, shelf))


def read_defaults(bus: Bus, ids: Dict[bytes, int]) -> Dict[int, float]:
    """Broadcast the read and collect {unit id: volts} for 2 s."""
    bus.obs.default_voltage.clear()
    bus.send(p.read_default_voltage())
    bus.run_for(2.0, refresh=lambda: [bus.send(p.login(u, s)) for s, u in sorted(ids.items())],
                refresh_every=1.0)
    return dict(bus.obs.default_voltage)


def read_default_voltage(bus: Bus, discover_s: float = 3.0) -> str:
    """Log in, send the read (0x28 0x15), report."""
    units = discover(bus, discover_s)
    if not units:
        raise CliError("no units answered; check wiring, termination and the interface")
    ids = allocate_ids(units)
    login_all(bus, ids, 1.5)
    held = read_defaults(bus, ids)
    if not held:
        return "no reply: readback not supported by this firmware"
    return "\n".join(f"unit {uid}: EEPROM default {v:.2f} V"
                     for uid, v in sorted(held.items()))


# ---------------------------------------------------------------------------
# setpoint (bench)
# ---------------------------------------------------------------------------

REVERT_NOTE = "Stopped. Units will revert to their EEPROM default voltage in ~13 s."
OVP_MARGIN_V = 2.0


def check_setpoint_args(volts: float, amps: float, ovp: Optional[float], max_voltage: float,
                        max_current: float, floor_v: float = p.VOLTAGE_MIN_V,
                        seconds: Optional[float] = None) -> float:
    """Validate before touching the bus; returns the OVP to send."""
    validate_default_voltage(volts, max_voltage, floor_v)
    if math.isnan(amps) or not (0.0 <= amps <= max_current):
        raise CliError(f"--current {amps} A is outside 0..{max_current:g} A "
                       "([limits] max_current_a in config, else 100)", 2)
    if seconds is not None and not (seconds > 0):
        raise CliError("--seconds must be > 0", 2)
    if ovp is None:
        ovp = min(max_voltage, p.VOLTAGE_MAX_V) + OVP_MARGIN_V
    if not (ovp >= volts + 1.0) or ovp > 65.0:
        raise CliError(f"--ovp {ovp:g} V must be between voltage + 1 V and 65 V", 2)
    return ovp


def bench_setpoint(bus: Bus, volts: float, amps: float, max_voltage: float,
                   max_current: float = 100.0, ovp: Optional[float] = None,
                   seconds: Optional[float] = None, floor_v: float = p.VOLTAGE_MIN_V,
                   discover_s: float = 3.0) -> None:
    """Log the units in and broadcast the setpoint every second until Ctrl-C or ``seconds``.

    ``amps`` is the TOTAL current limit, split evenly over the logged-in units (the
    encoder floors the per-unit value at 0.1 A). Prints one status line per second."""
    ovp = check_setpoint_args(volts, amps, ovp, max_voltage, max_current, floor_v, seconds)
    units = discover(bus, discover_s)
    if not units:
        raise CliError("no units answered; check wiring, termination and the interface")
    ids = allocate_ids(units)
    login_all(bus, ids, 1.0)
    per_unit = amps / len(ids)
    bus.log("setpoint {:.2f} V, {:.1f} A total ({:.2f} A per unit, floor {:.1f} A), "
            "OVP {:.1f} V, {} unit(s): {}. Ctrl-C to stop.".format(
                volts, amps, per_unit, p.CURRENT_MIN_A, ovp, len(ids),
                ", ".join(f"{i}={s.hex()}" for s, i in sorted(ids.items()))))
    start = bus.clock()
    last_login = start

    def tick() -> None:
        nonlocal last_login
        if bus.clock() - last_login >= LOGIN_REFRESH_S:
            for serial, uid in sorted(ids.items()):
                bus.send(p.login(uid, serial))
            last_login = bus.clock()
        bus.send(p.setpoint(per_unit, volts, volts, ovp, floor_v))

    try:
        while seconds is None or bus.clock() - start < seconds:
            bus.run_for(SETPOINT_INTERVAL_S, refresh=tick, refresh_every=SETPOINT_INTERVAL_S)
            parts = []
            for _serial, uid in sorted(ids.items()):
                st = bus.obs.status.get(uid)
                v = "?" if st is None or st.voltage_v is None else f"{st.voltage_v:.2f}"
                a = "?" if st is None or st.current_a is None else f"{st.current_a:.1f}"
                parts.append("id {} {} V {} A {}".format(
                    uid, v, a, "?" if st is None else state_name(st.state)))
            bus.log(f"t={bus.clock() - start:3.0f}s  " + " | ".join(parts))
    except KeyboardInterrupt:
        pass
    bus.log(REVERT_NOTE)


# ---------------------------------------------------------------------------
# sniff
# ---------------------------------------------------------------------------

def format_frame(frame: Frame, ts: float, raw: bool = False) -> str:
    head = "{:10.3f}  {:08X}  {:<23}".format(ts, frame.can_id, frame.data.hex(" ").upper())
    if raw:
        return head.rstrip()
    msg = p.decode(frame)
    if msg is None:
        cmd = decode_command(frame)
        return "{}  > {}".format(head, cmd if cmd is not None else "?")
    if isinstance(msg, p.Status):
        return (f"{head}  status id={msg.unit_id} {state_name(msg.state)} V={msg.voltage_v} "
                f"A={msg.current_a} Vin={msg.input_vac} T={msg.intake_c}/{msg.exhaust_c}C")
    if isinstance(msg, (p.Hello, p.LoginRequest)):
        extra = f" id={msg.unit_id}" if isinstance(msg, p.LoginRequest) else ""
        return f"{head}  {type(msg).__name__.lower()} serial={msg.serial.hex()}{extra}"
    if isinstance(msg, p.AlarmBits):
        return f"{head}  {msg.kind} id={msg.unit_id} 0x{msg.bits:04X} {p.describe_bits(msg.bits)}"
    return f"{head}  {msg}"


def sniff(bus: Bus, seconds: Optional[float], raw: bool = False,
          out: Callable[[str], None] = print) -> None:
    t0 = bus.clock()

    def show(frame: Frame) -> None:
        out(format_frame(frame, bus.clock() - t0, raw))

    if seconds is not None:
        bus.run_for(seconds, on_frame=show)
        return
    while True:
        bus.run_for(1.0, on_frame=show)


# ---------------------------------------------------------------------------
# argument parsing and main
# ---------------------------------------------------------------------------

def _add_allow_low(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--allow-43.5", dest="allow_low", action="store_true",
                    help=f"BENCH ONLY: permit down to {p.VOLTAGE_ABS_MIN_V} V instead of "
                    f"{p.VOLTAGE_MIN_V} V (the documented range minimum, unverified)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="flatpack2-cli.py", description="Flatpack2 commissioning and diagnostics")
    ap.add_argument("--config", help="config file merged over config.default.ini "
                    "(default: config.ini next to it)")
    ap.add_argument("--interface", help="CAN interface name (can1) or driver:gs_usb "
                    "(default: [can] interface from the config)")
    ap.add_argument("--configure-link", action="store_true",
                    help="set the bitrate and bring the link up (unless the driver already did)")
    ap.add_argument("--force", action="store_true",
                    help="run even though the driver service is up (not recommended)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="find units on the bus")
    s.add_argument("--seconds", type=float, default=5.0)
    i = sub.add_parser("info", help="identity, capability, warnings and alarms of one unit")
    i.add_argument("target", help="serial (12 hex digits) or unit id")
    n = sub.add_parser("sniff", help="decoded live view of the bus (passive)")
    n.add_argument("--raw", action="store_true", help="no decoding")
    n.add_argument("--seconds", type=float, help="stop after N seconds")
    d = sub.add_parser("set-default-voltage", help="write the EEPROM default voltage")
    d.add_argument("volts", type=float)
    d.add_argument("--yes-i-understand", action="store_true", required=True)
    d.add_argument("--readback", action="store_true",
                   help="read each unit's default first; skip the write if "
                   "they all match")
    d.add_argument("--max-voltage", type=float,
                   help="refuse values above this (default: [limits] max_voltage_v; may be "
                   f"higher than the config but never above {p.VOLTAGE_MAX_V})")
    _add_allow_low(d)
    sp = sub.add_parser("setpoint", help="BENCH: hold a voltage and total current limit")
    sp.add_argument("--voltage", type=float, required=True)
    sp.add_argument("--current", type=float, required=True,
                    help="TOTAL current limit in A, split across the units (min 0.1 A each)")
    sp.add_argument("--seconds", type=float, help="stop after N seconds (default: Ctrl-C)")
    sp.add_argument("--ovp", type=float, help="over-voltage trip (default: ceiling + 2 V)")
    sp.add_argument("--max-voltage", type=float,
                    help="as for set-default-voltage (default: [limits] max_voltage_v)")
    _add_allow_low(sp)
    pk = sub.add_parser("park", help="park all units like the driver does, then release")
    pk.add_argument("--seconds", type=float, default=30.0, help="how long to hold (default 30)")
    sub.add_parser("release", help="release all units")
    sub.add_parser("read-default-voltage",
                   help="ask units for their EEPROM default voltage")
    return ap


def open_transport(spec: str, configure_link: bool) -> SocketCanTransport:
    try:
        ifname = resolve_interface(spec)
        if configure_link:
            LinkConfigurator().configure(ifname, config.BITRATE, config.RESTART_MS)
        t = SocketCanTransport(ifname)
        t.open()
    except TransportError as exc:
        raise CliError(str(exc)) from exc
    return t


def main(argv: Optional[List[str]] = None, runner: Runner = default_runner) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = config.load(args.config, require_interface=False, require_current=False)
        if args.interface:
            cfg = config.replace_interface(cfg, args.interface)
        if not cfg.interface:
            raise CliError("no interface: pass --interface (e.g. can1 or driver:gs_usb) "
                           "or set [can] interface in config.ini", 2)

        # Cheap argument checks before touching the bus.
        max_voltage = args.max_voltage if getattr(args, "max_voltage", None) is not None \
            else cfg.limits.max_voltage_v
        floor_v = p.VOLTAGE_ABS_MIN_V if getattr(args, "allow_low", False) else p.VOLTAGE_MIN_V
        if args.cmd == "set-default-voltage":
            validate_default_voltage(args.volts, max_voltage, floor_v)
        if args.cmd == "setpoint":
            args.ovp = check_setpoint_args(args.voltage, args.current, args.ovp, max_voltage,
                                           cfg.limits.max_current_a, floor_v, args.seconds)
        if args.cmd == "info":
            parse_target(args.target)
        if args.cmd == "park" and args.seconds <= 0:
            raise CliError("--seconds must be > 0", 2)
        if args.cmd != "sniff" or args.configure_link:
            check_service_not_running(args.force, runner)

        transport = open_transport(cfg.interface, args.configure_link)
        try:
            return _run(args, Bus(transport), max_voltage, cfg.limits.max_current_a, cfg.shelf)
        except KeyboardInterrupt:
            return 0
        finally:
            transport.close()
    except (CliError, config.ConfigError, TransportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return getattr(exc, "code", 2 if isinstance(exc, config.ConfigError) else 1)


def _run(args: argparse.Namespace, bus: Bus, max_voltage: float, max_current: float,
         shelf_cfg: ShelfConfig) -> int:
    floor_v = p.VOLTAGE_ABS_MIN_V if getattr(args, "allow_low", False) else p.VOLTAGE_MIN_V
    if floor_v < p.VOLTAGE_MIN_V:
        print(f"WARNING: --allow-43.5 is bench only: allowing down to {floor_v} V, below "
              f"the {p.VOLTAGE_MIN_V} V the driver uses.")
    if args.cmd == "scan":
        print(format_scan(scan(bus, args.seconds)))
    elif args.cmd == "info":
        print(info(bus, args.target))
    elif args.cmd == "sniff":
        sniff(bus, args.seconds, args.raw)
    elif args.cmd == "park":
        print(park_units(bus, shelf_cfg, UnitStore(DEFAULT_STORE_PATH), args.seconds))
    elif args.cmd == "release":
        print(release_units(bus, shelf_cfg, UnitStore(DEFAULT_STORE_PATH)))
    elif args.cmd == "read-default-voltage":
        print(read_default_voltage(bus))
    elif args.cmd == "setpoint":
        print("BENCH: this commands the output voltage and current of ALL logged-in units.")
        bench_setpoint(bus, args.voltage, args.current, max_voltage, max_current, args.ovp,
                       args.seconds, floor_v)
    elif args.cmd == "set-default-voltage":
        print("This changes the EEPROM default voltage of ALL logged-in rectifiers.")
        frame, n = set_default_voltage(bus, args.volts, max_voltage,
                                       UnitStore(DEFAULT_STORE_PATH), readback=args.readback,
                                       floor_v=floor_v)
        if frame is None:
            print("Every unit already holds that default; nothing was written.")
            return 0
        print(f"Sent to {n} unit(s). It takes effect at each unit's next logout, i.e. about "
              "15 s after the last controller frame, and is what they output whenever no "
              "controller is logging them in. Verify with a service stop test "
              "(docs/COMMISSIONING.md).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
