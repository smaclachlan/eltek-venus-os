#!/usr/bin/env python3
"""Flatpack2 commissioning and diagnostics tool (ARCHITECTURE.md section 3.8).

    flatpack2-cli.py scan [--seconds N]
    flatpack2-cli.py info <serial-hex|id> [--login]
    flatpack2-cli.py sniff [--raw] [--seconds N]
    flatpack2-cli.py set-default-voltage <V> --yes-i-understand [--readback] [--max-voltage V]
    flatpack2-cli.py park <id|serial|all> [--seconds N] [--park-voltage V]
    flatpack2-cli.py release <id|serial|all>
    flatpack2-cli.py read-default-voltage            (EXPERIMENTAL)

This tool is a *second controller*. It refuses to run while the driver
service is up (two controllers on one bus fight over the rectifiers), unless
--force is given. If ``svstat`` is missing it cannot tell, so it refuses too
(fails closed; --force overrides). ``sniff`` only listens, so it is allowed
while the service runs (unless --configure-link is also given).

``set-default-voltage`` writes rectifier EEPROM. The voltage must be within
43.7..57.6 V and not above ``[limits] max_voltage_v`` (config.default.ini plus
config.ini) unless --max-voltage is passed explicitly (still <= 57.6 V). The
write is sent only once every unit is online, has sent a status frame after our
login, and has been logged in for at least 10 s with at least 3 login refreshes.
With --readback (experimental frame) every unit's current default is read first and
nothing is written if they all already match.

All logic lives in functions that take an injectable ``Bus`` (transport,
clock, sleep, pump) so tests can run it against the simulator.

Python 3.8+ syntax only.
"""
import argparse
import configparser
import dataclasses
import os
import re
import subprocess
import sys
import time
from typing import Callable, Dict, List, Optional, Tuple

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from flatpack2 import protocol as p  # noqa: E402
from flatpack2.protocol import Frame  # noqa: E402
from flatpack2.simulator import decode_command  # noqa: E402

SERVICE_PATH = "/service/dbus-eltek-flatpack2"
DEFAULT_BITRATE = 125000
DEFAULT_MAX_VOLTAGE = 53.5      # used only if no config provides [limits] max_voltage_v
# Local copies (protocol.py is owned elsewhere): the lowest voltage ever written
# (ARCHITECTURE.md section 9: 43.7 V, not 43.5 V, until bench-verified) and the
# protocol's absolute maximum.
LOWEST_VOLTAGE = 43.7
ABSOLUTE_MAX_VOLTAGE = 57.6
# Strict preconditions for the EEPROM write (section 9).
MIN_LOGIN_REFRESHES = 3
MIN_LOGGED_IN_S = 10.0
LOGIN_REFRESH_S = 3.5
STATUS_MAX_AGE_S = 5.0
_INTERFACE_RE = re.compile(r"[A-Za-z0-9_.:-]+")    # i.e. ^[A-Za-z0-9_.:-]+$
DEFAULT_PARK_VOLTAGE = 45.6     # shelf.PARK_VOLTAGE_V
PARK_KEEPALIVE_S = 3.5
RELEASE_REPEATS = 3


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
        self.default_voltage = {}  # type: Dict[int, float]  # id -> EXPERIMENTAL readback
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

    def send(self, frame: Frame) -> None:
        if not self.transport.send(frame):
            self.log("warning: CAN transmit buffer full, frame dropped")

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


def default_runner(args: List[str]) -> Optional[str]:
    """Run a command; None if it could not be run at all (missing, timeout)."""
    try:
        res = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout


def service_is_up(runner: Callable[[List[str]], Optional[str]] = default_runner,
                  path: str = SERVICE_PATH) -> bool:
    """True if ``svstat <path>`` reports the service up. "down ... normally up" is not up."""
    return bool(_UP_RE.search(runner(["svstat", path]) or ""))


def check_service_not_running(force: bool,
                              runner: Callable[[List[str]], Optional[str]] = default_runner
                              ) -> None:
    if force:
        return
    out = runner(["svstat", SERVICE_PATH])
    if out is None:
        raise CliError(
            "cannot run svstat, so I cannot tell whether the dbus-eltek-flatpack2 service "
            "is running (two controllers on one bus fight over the rectifiers). Run this on "
            "the GX device, or pass --force if you are sure the driver is not running.", 2)
    if not _UP_RE.search(out):
        return
    raise CliError(
        "The dbus-eltek-flatpack2 service is running on this machine. This tool is a second "
        "controller: two controllers on one bus send conflicting logins and setpoints, so the "
        "rectifiers would see a fight between them.\n"
        f"Stop the service first (svc -d {SERVICE_PATH}), run this tool, then start it again "
        f"(svc -u {SERVICE_PATH}). Use --force to override.", 2)


def validate_default_voltage(volts: float, max_voltage: float) -> None:
    if not (LOWEST_VOLTAGE <= volts <= ABSOLUTE_MAX_VOLTAGE):
        raise CliError(f"{volts:.2f} V is outside the allowed range "
                       f"{LOWEST_VOLTAGE}..{ABSOLUTE_MAX_VOLTAGE} V", 2)
    if max_voltage > ABSOLUTE_MAX_VOLTAGE:
        raise CliError(f"max voltage {max_voltage:.2f} V is above the protocol limit "
                       f"{ABSOLUTE_MAX_VOLTAGE} V", 2)
    if volts > max_voltage:
        raise CliError(f"{volts:.2f} V is above the max voltage {max_voltage:.2f} V "
                       "([limits] max_voltage_v in config, or --max-voltage). Raise it only "
                       "if your battery's maximum charge voltage allows it.", 2)


def validate_interface(spec: str) -> str:
    """Interface names reach ``ip`` and sysfs lookups: allow only plain names (and
    ``driver:<name>``), and never something that looks like an option."""
    if not spec or spec.startswith("-") or not _INTERFACE_RE.fullmatch(spec):
        raise CliError(f"invalid interface {spec!r}: use letters, digits and _ . : - only, "
                       "not starting with '-' (e.g. can1 or driver:gs_usb)", 2)
    return spec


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


def info(bus: Bus, target: str, login: bool = False, seconds: float = 2.0) -> str:
    serial, uid = parse_target(target)
    units = discover(bus, seconds)
    if serial is None:
        matches = [s for s, i in units.items() if i == uid]
        if not matches:
            raise CliError(f"no unit with id {uid} answered")
        serial = matches[0]
    elif serial not in units:
        raise CliError(f"no unit with serial {serial.hex()} answered")
    uid = units[serial]
    if not uid:
        if not login:
            raise CliError(f"unit {serial.hex()} has no id yet (it is logged out). "
                           "Re-run with --login to log it in so it can be queried.")
        uid = allocate_ids(units)[serial]
        login_all(bus, {serial: uid}, 1.0)
    bus.send(p.read_capability(uid))
    for sel in _INFO_SELECTORS:
        bus.send(p.read_identity(uid, sel))
    bus.send(p.read_warnings(uid))
    bus.send(p.read_alarms(uid))
    refresh = None
    if login:
        def refresh() -> None:
            bus.send(p.login(uid, serial))
    bus.run_for(1.5, refresh=refresh)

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


def set_default_voltage(bus: Bus, volts: float, max_voltage: float = DEFAULT_MAX_VOLTAGE,
                        confirmed: bool = False, discover_s: float = 3.0,
                        units_file: Optional[str] = None,
                        readback: bool = False) -> Tuple[Optional[Frame], int]:
    """Log in all units and write the EEPROM default voltage. Returns (frame, unit
    count); the frame is None when ``readback`` found every unit already holding
    ``volts`` (nothing written).

    If ``units_file`` is given (the driver's unit store), what the units now hold
    is recorded there too (a write also counts toward its lifetime cap)."""
    if not confirmed:
        raise CliError("refusing without --yes-i-understand (this writes rectifier EEPROM)", 2)
    validate_default_voltage(volts, max_voltage)
    units = discover(bus, discover_s)
    if not units:
        raise CliError("no units answered; check wiring, termination and the interface")
    ids = allocate_ids(units)
    verify_write_preconditions(bus, ids)
    frame = p.write_default_voltage(volts)
    bus.log("logged in {} unit(s): {}".format(
        len(ids), ", ".join(f"{i}={s.hex()}" for s, i in sorted(ids.items()))))
    if readback:
        held = read_defaults(bus, ids)
        if len(held) == len(ids) and all(abs(v - volts) <= 0.05 for v in held.values()):
            bus.log(f"every unit already holds {volts:.2f} V; not writing")
            if units_file:
                record_store_write(units_file, list(ids), volts, wrote=False)
            return None, len(ids)
    bus.log("sending EEPROM default write: id=0x{:08X} data={}".format(
        frame.can_id, frame.data.hex(" ")))
    bus.send(frame)
    # Keep the logins alive a little so the write is not racing a logout.
    login_all(bus, ids, 1.0)
    if units_file:
        record_store_write(units_file, list(ids), volts)
    return frame, len(ids)


def verify_write_preconditions(bus: Bus, ids: Dict[bytes, int]) -> None:
    """Log all units in for >= 10 s (>= 3 refreshes), then require that each unit is
    online and has sent a status frame after our login. Raises CliError otherwise,
    before anything is written."""
    bus.obs.status.clear()
    seen = {}  # type: Dict[int, float]      # unit id -> clock of the last status frame
    refreshes = [0]
    start = bus.clock()

    def refresh() -> None:
        refreshes[0] += 1
        for serial, uid in sorted(ids.items()):
            bus.send(p.login(uid, serial))

    def note(frame: Frame) -> None:
        msg = p.decode(frame)
        if isinstance(msg, p.Status):
            seen[msg.unit_id] = bus.clock()

    bus.run_for(MIN_LOGGED_IN_S + 0.5, on_frame=note, refresh=refresh,
                refresh_every=LOGIN_REFRESH_S)
    now = bus.clock()
    problems = []
    if refreshes[0] < MIN_LOGIN_REFRESHES or now - start < MIN_LOGGED_IN_S:
        problems.append(f"fewer than {MIN_LOGIN_REFRESHES} login refreshes "
                        f"over {MIN_LOGGED_IN_S:g} s")
    for serial, uid in sorted(ids.items()):
        last = seen.get(uid)
        if last is None:
            problems.append(f"unit {uid} ({serial.hex()}) sent no status after login")
        elif now - last > STATUS_MAX_AGE_S:
            problems.append(f"unit {uid} ({serial.hex()}) is no longer online")
    if problems:
        raise CliError("refusing the EEPROM write, nothing was written: "
                       + "; ".join(problems), 1)


def record_store_write(units_file: str, serials: List[bytes], volts: float,
                       wrote: bool = True) -> None:
    """Record the EEPROM default the units hold in the driver's unit store (best
    effort; a CLI write also counts toward the driver's lifetime cap).

    Without this the driver would keep believing the previous value and not
    correct a unit the CLI changed."""
    from flatpack2.store import UnitStore
    try:
        store = UnitStore(units_file)
        known = [s for s in serials if store.get(s) is not None]
        store.record_failsafe(known, volts, wrote)
        print(f"Recorded in {units_file} for {len(known)} known unit(s).")
    except Exception as exc:  # noqa: BLE001 - never fail the write over bookkeeping
        print(f"warning: could not update {units_file}: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# park / release / read-default-voltage (phase 2 hardware validation)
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


def park_units(bus: Bus, target: str, seconds: float = 30.0,
               park_voltage: float = DEFAULT_PARK_VOLTAGE,
               discover_s: float = 3.0) -> str:
    """Log the target units in, park them for ``seconds`` (keepalives), then release.

    Returns a report: acks and output current while parked, and after release.
    """
    if seconds <= 0:
        raise CliError("--seconds must be > 0", 2)
    try:
        p.park(1, park_voltage)   # range check before touching the bus
    except ValueError as exc:
        raise CliError(str(exc), 2) from exc
    ids = select_ids(target, discover(bus, discover_s))
    login_all(bus, ids, 1.5)
    bus.obs.park_acks.clear()
    listing = ", ".join(f"{i}={s.hex()}" for s, i in sorted(ids.items()))
    bus.log(f"parking {len(ids)} unit(s) at {park_voltage:.1f} V for {seconds:g} s: {listing}")

    def keepalive() -> None:
        for serial, uid in sorted(ids.items()):
            bus.send(p.login(uid, serial))
            bus.send(p.park(uid, park_voltage))
    bus.run_for(seconds, refresh=keepalive, refresh_every=PARK_KEEPALIVE_S)
    report = ["while parked:"] + _unit_lines(bus, ids)
    release_units_sent(bus, ids)
    report += ["after release:"] + _unit_lines(bus, ids)
    return "\n".join(report)


def release_units_sent(bus: Bus, ids: Dict[bytes, int], repeats: int = RELEASE_REPEATS) -> None:
    """Send ``repeats`` release frames per unit, 1 s apart, keeping logins fresh."""
    def release() -> None:
        for serial, uid in sorted(ids.items()):
            bus.send(p.login(uid, serial))
            bus.send(p.release(uid))
    bus.run_for(float(repeats), refresh=release, refresh_every=1.0)
    bus.run_for(1.0)


def release_units(bus: Bus, target: str, discover_s: float = 3.0) -> str:
    ids = select_ids(target, discover(bus, discover_s))
    login_all(bus, ids, 1.0)
    bus.obs.park_acks.clear()
    bus.log("releasing {} unit(s): {}".format(
        len(ids), ", ".join(f"{i}={s.hex()}" for s, i in sorted(ids.items()))))
    release_units_sent(bus, ids)
    return "\n".join(["after release:"] + _unit_lines(bus, ids))


def read_defaults(bus: Bus, ids: Dict[bytes, int]) -> Dict[int, float]:
    """EXPERIMENTAL: broadcast the read and collect {unit id: volts} for 2 s."""
    bus.obs.default_voltage.clear()
    bus.send(p.read_default_voltage())
    bus.run_for(2.0, refresh=lambda: [bus.send(p.login(u, s)) for s, u in sorted(ids.items())],
                refresh_every=1.0)
    return dict(bus.obs.default_voltage)


def read_default_voltage(bus: Bus, discover_s: float = 3.0) -> str:
    """EXPERIMENTAL (0x28 0x15 readback is unverified): log in, send the read, report."""
    units = discover(bus, discover_s)
    if not units:
        raise CliError("no units answered; check wiring, termination and the interface")
    ids = allocate_ids(units)
    login_all(bus, ids, 1.5)
    held = read_defaults(bus, ids)
    if not held:
        return "no reply: readback not supported by this firmware"
    return "\n".join(f"unit {uid}: EEPROM default {v:.2f} V (EXPERIMENTAL readback)"
                     for uid, v in sorted(held.items()))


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

def _read_config() -> configparser.ConfigParser:
    """config.default.ini overlaid by config.ini, parsed like the driver does."""
    cp = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#", ";"))
    try:
        cp.read([os.path.join(_ROOT, "config.default.ini"), os.path.join(_ROOT, "config.ini")])
    except configparser.Error as exc:
        raise CliError(f"cannot read the config files: {exc}") from exc
    return cp


def _config_max_voltage() -> float:
    """[limits] max_voltage_v from config.default.ini + config.ini (the driver's own ceiling)."""
    cp = _read_config()
    if not cp.has_option("limits", "max_voltage_v"):
        return DEFAULT_MAX_VOLTAGE
    try:
        return cp.getfloat("limits", "max_voltage_v")
    except ValueError as exc:
        raise CliError(f"invalid [limits] max_voltage_v in config: {exc}") from exc


def _config_defaults() -> Dict[str, object]:
    """Read [can] from config.default.ini overlaid by config.ini."""
    cp = _read_config()
    out = {}  # type: Dict[str, object]
    if cp.has_option("can", "interface"):
        out["interface"] = cp.get("can", "interface").strip()
    if cp.has_option("can", "bitrate"):
        try:
            out["bitrate"] = cp.getint("can", "bitrate")
        except ValueError:
            pass
    return out


def _config_units_file() -> Optional[str]:
    """[shelf] units_file from config.ini, else config.default.ini."""
    cp = _read_config()
    if cp.has_option("shelf", "units_file"):
        return cp.get("shelf", "units_file").strip() or None
    return None


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="flatpack2-cli.py", description="Flatpack2 commissioning and diagnostics")
    ap.add_argument("--interface", help="CAN interface name (can1) or driver:gs_usb "
                    "(default: [can] interface from config.ini)")
    ap.add_argument("--bitrate", type=int, help="bit/s (default 125000)")
    ap.add_argument("--configure-link", action="store_true",
                    help="set bitrate and bring the link up (needed unless something else did)")
    ap.add_argument("--force", action="store_true",
                    help="run even though the driver service is up (not recommended)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="find units on the bus")
    s.add_argument("--seconds", type=float, default=5.0)
    i = sub.add_parser("info", help="identity, capability, warnings and alarms of one unit")
    i.add_argument("target", help="serial (12 hex digits) or unit id")
    i.add_argument("--login", action="store_true", help="log a logged-out unit in to query it")
    n = sub.add_parser("sniff", help="decoded live view of the bus (passive)")
    n.add_argument("--raw", action="store_true", help="no decoding")
    n.add_argument("--seconds", type=float, help="stop after N seconds")
    d = sub.add_parser("set-default-voltage", help="write the EEPROM default voltage")
    d.add_argument("volts", type=float)
    d.add_argument("--yes-i-understand", action="store_true", dest="confirmed")
    d.add_argument("--readback", action="store_true",
                   help="EXPERIMENTAL: read each unit's default first; skip the write if "
                   "they all match")
    d.add_argument("--units-file", default=_config_units_file(),
                   help="driver unit store to update (default: [shelf] units_file)")
    d.add_argument("--max-voltage", type=float, default=None,
                   help="refuse values above this (default: [limits] max_voltage_v from "
                   f"config, else {DEFAULT_MAX_VOLTAGE}; an explicit value may be higher "
                   f"than the config but never above {ABSOLUTE_MAX_VOLTAGE})")
    pk = sub.add_parser("park", help="park units (output off) with keepalives, then release")
    pk.add_argument("target", help="unit id, serial (12 hex digits) or 'all'")
    pk.add_argument("--seconds", type=float, default=30.0, help="how long to hold (default 30)")
    pk.add_argument("--park-voltage", type=float, default=DEFAULT_PARK_VOLTAGE)
    rl = sub.add_parser("release", help="release parked units")
    rl.add_argument("target", help="unit id, serial (12 hex digits) or 'all'")
    sub.add_parser("read-default-voltage",
                   help="EXPERIMENTAL: ask units for their EEPROM default voltage")
    return ap


def open_transport(args: argparse.Namespace):
    from flatpack2.transport import SocketCanTransport, TransportError, resolve_interface
    try:
        ifname = resolve_interface(args.interface)
        t = SocketCanTransport(ifname, bitrate=args.bitrate,
                               configure_link=args.configure_link)
        t.open()
    except TransportError as exc:
        raise CliError(str(exc)) from exc
    return t


def main(argv: Optional[List[str]] = None,
         runner: Callable[[List[str]], Optional[str]] = default_runner) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        defaults = _config_defaults()
        if not args.interface:
            args.interface = defaults.get("interface")
        if not args.interface:
            raise CliError("no interface: pass --interface (e.g. can1 or driver:gs_usb)", 2)
        validate_interface(args.interface)
        if args.bitrate is None:
            args.bitrate = defaults.get("bitrate", DEFAULT_BITRATE)

        # Cheap argument checks before touching the bus.
        if args.cmd == "set-default-voltage":
            if not args.confirmed:
                raise CliError("refusing without --yes-i-understand", 2)
            if args.max_voltage is None:
                args.max_voltage = _config_max_voltage()
            validate_default_voltage(args.volts, args.max_voltage)
        if args.cmd == "info":
            parse_target(args.target)
        if args.cmd in ("park", "release") and args.target.strip().lower() != "all":
            parse_target(args.target)
        if args.cmd == "park":
            if args.seconds <= 0:
                raise CliError("--seconds must be > 0", 2)
            if not (p.PARK_VOLTAGE_MIN <= args.park_voltage <= p.PARK_VOLTAGE_MAX):
                raise CliError(f"--park-voltage must be {p.PARK_VOLTAGE_MIN}.."
                               f"{p.PARK_VOLTAGE_MAX} V", 2)
        if args.cmd != "sniff" or args.configure_link:
            check_service_not_running(args.force, runner)

        transport = open_transport(args)
        bus = Bus(transport)
        try:
            return _run(args, bus)
        except KeyboardInterrupt:
            return 0
        finally:
            transport.close()
    except CliError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.code


def _run(args: argparse.Namespace, bus: Bus) -> int:
    if args.cmd == "scan":
        print(format_scan(scan(bus, args.seconds)))
    elif args.cmd == "info":
        print(info(bus, args.target, args.login))
    elif args.cmd == "sniff":
        sniff(bus, args.seconds, args.raw)
    elif args.cmd == "park":
        print(park_units(bus, args.target, args.seconds, args.park_voltage))
    elif args.cmd == "release":
        print(release_units(bus, args.target))
    elif args.cmd == "read-default-voltage":
        print("EXPERIMENTAL: the read-back frame is unverified on hardware.")
        print(read_default_voltage(bus))
    elif args.cmd == "set-default-voltage":
        print("This changes the EEPROM default voltage of ALL logged-in rectifiers.")
        frame, n = set_default_voltage(bus, args.volts, args.max_voltage, args.confirmed,
                                   units_file=args.units_file, readback=args.readback)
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
