"""Eltek Flatpack2 shelf simulator (dev/test; no hardware needed).

Origin: a Python port of the protocol work and controller behaviour in
ngustas/eltek-flatpack2-esphome (ESP32/ESPHome, MIT); see NOTICE.

See docs/PROTOCOL.md. A
``SimulatedShelf`` hosts N ``SimulatedRectifier`` objects on one CAN
transport (a ``LoopbackPair`` end in tests, a ``SocketCanTransport`` on vcan
from the command line) and a ``BatteryModel`` that solves the shared bus.

Everything except ``run_forever``/``main`` is deterministic and driven by an
explicit ``now`` (seconds, any monotonic origin). No wall clock, no random.

    python -m flatpack2.simulator vcan0 --units 3 --ocv 51

Python 3.8+ syntax only.
"""
import argparse
import logging
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple, Union

from flatpack2 import protocol as p
from flatpack2.protocol import Frame
from flatpack2.soc import SocInputs

log = logging.getLogger(__name__)

_FN_LOGIN_BASE = 0x4800     # | (unit_id << 2)


def _rd_le16(data: bytes, i: int) -> int:
    return data[i] | (data[i + 1] << 8)


def _rd_be16(data: bytes, i: int) -> int:
    return (data[i] << 8) | data[i + 1]


def _valid_unit(uu: int) -> bool:
    return p.UNIT_ID_MIN <= uu <= p.UNIT_ID_MAX


# --------------------------------------------------------------------------
# Controller -> rectifier frames, decoded (the simulator is their only consumer)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CmdLogin:
    unit_id: int
    serial: bytes


@dataclass(frozen=True)
class CmdSetpoint:
    current_a: Optional[float]   # None = FF FF (no limit)
    measured_v: float
    target_v: float
    ovp_v: float


@dataclass(frozen=True)
class CmdEnumerate:
    pass


@dataclass(frozen=True)
class CmdReadCapability:
    unit_id: int


@dataclass(frozen=True)
class CmdReadIdentity:
    unit_id: int
    selector: int


@dataclass(frozen=True)
class CmdReadAlarms:
    unit_id: int
    kind: str  # 'warning' | 'alarm'


@dataclass(frozen=True)
class CmdWriteDefaultVoltage:
    voltage_v: float


@dataclass(frozen=True)
class CmdReadDefaultVoltage:
    """Read the EEPROM default voltage (verified on hardware)."""


@dataclass(frozen=True)
class CmdPark:
    unit_id: int       # 0 = broadcast release
    voltage_v: float   # 0.0 = release


Command = Union[CmdLogin, CmdSetpoint, CmdEnumerate, CmdReadCapability,
                CmdReadIdentity, CmdReadAlarms, CmdWriteDefaultVoltage,
                CmdPark, CmdReadDefaultVoltage]


# --------------------------------------------------------------------------
# Command decoder
# --------------------------------------------------------------------------

def decode_command(frame: Frame) -> Optional[Command]:
    """Decode a frame sent *to* the rectifiers. Never raises."""
    try:
        return _decode_command(frame)
    except Exception:  # noqa: BLE001
        return None


def _decode_command(frame: Frame) -> Optional[Command]:
    can_id = frame.can_id
    data = bytes(frame.data)
    if not isinstance(can_id, int) or can_id < 0 or can_id > p.CAN_EFF_MASK:
        return None
    if (can_id >> 24) != p.CLASS_RECTIFIER:
        return None
    n = len(data)
    uu = p.unit_id_of(can_id)
    fn = can_id & 0xFFFF

    if can_id == 0x05FF4004:
        if n != 8:
            return None
        i10 = _rd_le16(data, 0)
        return CmdSetpoint(None if i10 == 0xFFFF else i10 / 10.0,
                           _rd_le16(data, 2) / 100.0, _rd_le16(data, 4) / 100.0,
                           _rd_le16(data, 6) / 100.0)
    if uu == 0 and (fn & 0xFF03) == _FN_LOGIN_BASE and (fn & 0xFC) != 0:
        if n >= 6:
            return CmdLogin((fn & 0xFF) >> 2, data[:6])
        return None
    if can_id == 0x0500BC02:
        return CmdEnumerate() if data == b"\x6D\x30\x00" else None
    if can_id == 0x05009C00 and n >= 3 and data[:3] == b"\x28\x15\x00":
        return CmdReadDefaultVoltage()   # verified on hardware
    if can_id == 0x05009C00 and n >= 5 and data[:3] == b"\x29\x15\x00":
        return CmdWriteDefaultVoltage(_rd_le16(data, 3) / 100.0)
    if fn == p.FN_PARK and n >= 5 and data[:3] == b"\x7B\x04\x00" and uu <= p.UNIT_ID_MAX:
        return CmdPark(uu, _rd_be16(data, 3) / 10.0)
    if not _valid_unit(uu):
        return None
    if fn == p.FN_CAPABILITY and n >= 3 \
            and data[:3] == b"\x20\x01\x00":
        return CmdReadCapability(uu)
    if fn == p.FN_IDENTITY and n >= 3 and data[0] == 0x50:
        return CmdReadIdentity(uu, data[1])
    if fn == p.FN_ALARMS and n >= 3 and data[0] == 0x08 and data[1] in (0x04, 0x08):
        return CmdReadAlarms(uu, "warning" if data[1] == 0x04 else "alarm")
    return None


HELLO_PERIOD_S = 16.0
STATUS_PERIOD_S = 0.1
LOGIN_TIMEOUT_S = 12.8
PARK_TIMEOUT_S = 5.0
WALKIN_S = 5.0
WALKIN_STEP_V = 2.0
AUTO_WARN_CURRENT_LIMIT = 1 << 7
ALARM_OVS_LOCKOUT = 1 << 0


def _le16(v: int) -> bytes:
    v = max(0, min(0xFFFF, int(v)))
    return bytes([v & 0xFF, v >> 8])


def _byte(v: float) -> int:
    return max(0, min(255, int(round(v))))


class SimulatedRectifier:
    """One Flatpack2 rectifier. Pure state machine: step(now) / handle(cmd, now)."""

    def __init__(self, serial: bytes, model: str = "FLATPACK2 48/2000 HE",
                 part_number: Optional[str] = "241115.105",
                 build_date: Tuple[int, int, int] = (2019, 6, 12),
                 max_current_a: float = 41.7, eeprom_default_v: float = 53.5,
                 unit_id: int = 0, walkin_s: float = WALKIN_S,
                 hello_prefix: int = 0x1C, ack_park: bool = True) -> None:
        serial = bytes(serial)
        if len(serial) != 6:
            raise ValueError("serial must be 6 bytes")
        self.serial = serial
        self.model = model
        self.part_number = part_number      # None: unit does not answer sel 04
        self.build_date = build_date
        self.max_current_a = float(max_current_a)
        #: Input-limited capability (e.g. 25.5 A at 117 VAC); None = nameplate.
        self.input_limit_a = None  # type: Optional[float]
        self.eeprom_default_v = float(eeprom_default_v)
        self.unit_id = unit_id              # remembered across logouts
        self.walkin_s = walkin_s
        self.hello_prefix = hello_prefix
        self.ack_park = ack_park            # False: models units that park silently
        self.ambient_c = 25.0
        self.input_vac = 230

        self.logged_in = False
        self.target_v = self.eeprom_default_v
        self.limit_a = None  # type: Optional[float]
        self.ovp_v = 59.5
        self.ovp_lockout = False
        self.parked = False
        self.park_v = 0.0
        self.silent = False
        self.warning_inject = 0
        self.alarm_inject = 0
        self.output_v = 0.0
        self.output_i = 0.0
        self._cur_limited = False

        self._last_addressed = 0.0
        self._last_park = 0.0
        self._walkin_start = None  # type: Optional[float]
        self._next_hello = None  # type: Optional[float]
        self._next_status = None  # type: Optional[float]
        self._toggle = False

    # -- configuration / fault injection ---------------------------------

    def set_warning_bits(self, bits: int) -> None:
        self.warning_inject = bits & 0xFFFF

    def set_alarm_bits(self, bits: int) -> None:
        self.alarm_inject = bits & 0xFFFF

    def go_silent(self, on: bool = True) -> None:
        """Unit stops transmitting, answering and sourcing current (removed/dead)."""
        self.silent = bool(on)
        if not on:
            self._next_status = None
            self._next_hello = None

    # -- derived state -----------------------------------------------------

    @property
    def capability_a(self) -> float:
        if self.input_limit_a is None:
            return self.max_current_a
        return min(self.max_current_a, self.input_limit_a)

    @property
    def alarm_bits(self) -> int:
        return self.alarm_inject | (ALARM_OVS_LOCKOUT if self.ovp_lockout else 0)

    @property
    def warning_bits(self) -> int:
        return self.warning_inject | (AUTO_WARN_CURRENT_LIMIT if self._cur_limited else 0)

    def in_walkin(self, now: float) -> bool:
        return (self.logged_in and self._walkin_start is not None
                and now - self._walkin_start < self.walkin_s)

    def regulation_target_v(self) -> float:
        return self.target_v

    def source_limit_a(self, now: float) -> float:
        """Current this unit can source right now (0 if parked/alarmed/silent)."""
        if self.silent or self.parked or self.alarm_bits:
            return 0.0
        lim = self.capability_a
        if self.logged_in and self.limit_a is not None:
            lim = min(lim, self.limit_a)
        if self.in_walkin(now):
            frac = (now - self._walkin_start) / self.walkin_s  # type: ignore[operator]
            lim *= max(0.0, min(1.0, frac))
        return lim

    def apply_output(self, bus_v: float, current_a: float, now: float) -> None:
        """Called by the shelf solver with this unit's share."""
        self.output_v = bus_v
        self.output_i = current_a
        lim = self.limit_a
        self._cur_limited = bool(
            self.logged_in and lim is not None and lim < self.capability_a
            and not self.in_walkin(now) and current_a >= lim - 0.05 and lim > 0)

    # -- time-driven behaviour ---------------------------------------------

    def update(self, now: float) -> None:
        """Expiry and park resume. Idempotent."""
        if self.logged_in and now - self._last_addressed > LOGIN_TIMEOUT_S:
            self._logout()
        if self.parked and now - self._last_park > PARK_TIMEOUT_S:
            self.parked = False

    def _logout(self) -> None:
        self.logged_in = False
        self.target_v = self.eeprom_default_v
        self.limit_a = None
        self.ovp_lockout = False
        self.parked = False
        self._walkin_start = None
        self._next_hello = None      # announce again straight away

    def step(self, now: float) -> List[Frame]:
        self.update(now)
        if self.silent:
            return []
        out = []  # type: List[Frame]
        if not self.logged_in:
            if self._next_hello is None or now >= self._next_hello:
                out.append(self._hello())
                out.append(self._login_request())
                self._next_hello = now + HELLO_PERIOD_S
        if self.unit_id and (self._next_status is None or now >= self._next_status):
            nxt = STATUS_PERIOD_S + (now if self._next_status is None else self._next_status)
            self._next_status = nxt if nxt > now else now + STATUS_PERIOD_S
            out.append(self._status(now))
        return out

    # -- frame builders ------------------------------------------------------

    def _hello(self) -> Frame:
        # The XXXX function bits are undocumented ("derives from serial"); use
        # a stable value that can never collide with a known function code.
        fn = 0x1000 | ((sum(self.serial) * 257) & 0x0FFF)
        return Frame(0x05000000 | fn, bytes([self.hello_prefix]) + self.serial + b"\x00")

    def _login_request(self) -> Frame:
        return Frame(0x05000000 | (self.unit_id << 16) | p.FN_LOGIN_REQUEST,
                     self.serial + b"\x00\x00")

    def _state(self, now: float) -> int:
        if self.parked:
            self._toggle = not self._toggle
            return p.STATE_WALKIN if self._toggle else p.STATE_NORMAL
        if self.alarm_bits:
            return p.STATE_ALARM
        if self.in_walkin(now):
            return p.STATE_WALKIN
        if self.warning_bits:
            return p.STATE_WARNING
        return p.STATE_NORMAL

    def _status(self, now: float) -> Frame:
        cur = 0.0 if (self.parked or self.alarm_bits) else self.output_i
        exhaust = self.ambient_c + 5.0 + 0.25 * cur
        data = (bytes([_byte(self.ambient_c)]) + _le16(round(cur * 10))
                + _le16(round(self.output_v * 100)) + _le16(self.input_vac)
                + bytes([_byte(exhaust)]))
        state = self._state(now)
        return Frame(0x05000000 | (self.unit_id << 16) | 0x4000 | state, data)

    def _reply(self, fn: int, data: bytes) -> Frame:
        return Frame(0x05000000 | (self.unit_id << 16) | fn, data)

    def _identity_value(self, sel: int) -> Optional[bytes]:
        if sel == p.SEL_MODEL:
            return self.model.encode("ascii")
        if sel == p.SEL_PART_NUMBER:
            return None if self.part_number is None else self.part_number.encode("ascii")
        if sel == p.SEL_SERIAL:
            return self.serial
        if sel == p.SEL_BUILD_YEAR:
            return _le16(self.build_date[0])
        if sel == p.SEL_BUILD_MONTH:
            return bytes([self.build_date[1]])
        if sel == p.SEL_BUILD_DAY:
            return bytes([self.build_date[2]])
        return None

    def _identity_frames(self, sel: int) -> List[Frame]:
        value = self._identity_value(sel)
        if value is None:
            return []
        chunks = [value[i:i + 5] for i in range(0, len(value), 5)] or [b""]
        n = len(chunks)
        frames = []
        for i, chunk in enumerate(chunks):
            seq = n - i
            if i == 0:
                seq |= 0x80
            frames.append(self._reply(p.FN_IDENTITY, bytes([0x53, sel, seq]) + chunk))
        return frames

    # -- command handling ----------------------------------------------------

    def _mine(self, unit_id: int) -> bool:
        return self.unit_id != 0 and unit_id == self.unit_id

    def handle(self, cmd: object, now: float) -> List[Frame]:
        """React to a decoded controller command; returns frames to send now."""
        self.update(now)
        if self.silent:
            return []
        if isinstance(cmd, CmdLogin):
            if cmd.serial == self.serial:
                if not self.logged_in:
                    self.logged_in = True
                    self.target_v = self.eeprom_default_v
                    self.limit_a = None
                    self._walkin_start = now
                # Whatever address the unit reported, it takes the one it is
                # logged in at (the controller's ID), as the real units do.
                self.unit_id = cmd.unit_id
                self._last_addressed = now
            return []
        if isinstance(cmd, CmdSetpoint):
            if self.logged_in:
                self._last_addressed = now
                if abs(cmd.target_v - self.target_v) > WALKIN_STEP_V \
                        and not self.in_walkin(now):
                    self._walkin_start = now
                self.target_v = cmd.target_v
                # Upstream never sends 0 A and the unit's behaviour at 0 is
                # undocumented: model the floor, so "no output" is 0.1 A.
                self.limit_a = (None if cmd.current_a is None
                                else max(cmd.current_a, p.CURRENT_MIN_A))
                self.ovp_v = cmd.ovp_v
                self.ovp_lockout = cmd.target_v > cmd.ovp_v
            return []
        if isinstance(cmd, CmdEnumerate):
            return [self._login_request()]
        if isinstance(cmd, CmdWriteDefaultVoltage):
            if self.logged_in:
                self.eeprom_default_v = cmd.voltage_v   # effective at next logout
            return []
        if isinstance(cmd, CmdReadDefaultVoltage):
            # Verified on hardware; only logged-in units answer.
            if self.logged_in and self.unit_id:
                return [self._reply(p.FN_CAPABILITY, b"\x2B\x15\x00"
                                    + _le16(round(self.eeprom_default_v * 100)))]
            return []
        if isinstance(cmd, CmdPark):
            return self._handle_park(cmd, now)
        if isinstance(cmd, CmdReadCapability) and self._mine(cmd.unit_id):
            return [self._reply(p.FN_CAPABILITY,
                                b"\x23\x01\x00" + _le16(round(self.capability_a * 10)))]
        if isinstance(cmd, CmdReadIdentity) and self._mine(cmd.unit_id):
            return self._identity_frames(cmd.selector)
        if isinstance(cmd, CmdReadAlarms) and self._mine(cmd.unit_id):
            if cmd.kind == "warning":
                return [self._reply(p.FN_ALARMS, b"\x0E\x04\x00" + _le16(self.warning_bits))]
            return [self._reply(p.FN_ALARMS, b"\x0E\x08\x00" + _le16(self.alarm_bits))]
        return []

    def _handle_park(self, cmd: "CmdPark", now: float) -> List[Frame]:
        broadcast = cmd.unit_id == 0
        if not self.logged_in or not (broadcast or self._mine(cmd.unit_id)):
            return []
        if cmd.voltage_v > 0:
            if broadcast:
                return []           # only releases are broadcast
            self._last_addressed = now
            self.parked = True
            self.park_v = cmd.voltage_v
            self._last_park = now
            was_parked = True
        else:
            was_parked = self.parked
            self.parked = False
            self.park_v = 0.0
            if not broadcast:
                self._last_addressed = now
        if not self.ack_park or (broadcast and not was_parked):
            return []
        dv = round(self.park_v * 10)
        return [self._reply(p.FN_PARK_ACK,
                            bytes([0x33, 0x05, 0x00, dv >> 8, dv & 0xFF, 0x01, 0x01]))]


class BatteryModel:
    """A battery with open-circuit voltage, internal resistance and a DC bus.

    Rectifiers are constant-voltage sources with current limits. bus V =
    ocv + I_batt * r_int, where I_batt = I_rectifiers + pv_a + vebus_a - load_a.
    ``pv_a`` is DC-coupled PV, ``vebus_a`` the Quattro's DC current (+ charging
    the battery, - inverting); both are set by the test or scenario.
    """

    def __init__(self, ocv: float = 51.0, r_int: float = 0.01, load_a: float = 0.0,
                 capacity_ah: Optional[float] = None, soc: float = 0.5,
                 pv_a: float = 0.0, vebus_a: float = 0.0, min_soc: float = 10.0) -> None:
        self.ocv = ocv
        self.r_int = r_int
        self.load_a = load_a
        self.pv_a = pv_a
        self.vebus_a = vebus_a
        self.min_soc = min_soc      # % (ESS minimum SOC), reported by inputs()
        self.capacity_ah = capacity_ah
        self.soc = soc              # 0..1, integrated only if capacity_ah is set
        self.bus_v = ocv
        self.rectifier_a = 0.0
        self.battery_a = 0.0        # net current into the battery

    def solve(self, sources: List[Tuple[float, float]]) -> Tuple[float, float]:
        """sources: (target V, current limit A) per rectifier able to source.

        Returns (bus_v, total_rectifier_a).
        """
        live = [(v, lim) for (v, lim) in sources if lim > 0]
        total_limit = sum(lim for (_, lim) in live)
        if live and self.r_int > 0:
            v_t = min(v for (v, _) in live)
            needed = (v_t - self.ocv) / self.r_int + self._drain_a()
            i_rect = max(0.0, min(needed, total_limit))
        else:
            i_rect = 0.0
        self.rectifier_a = i_rect
        self.battery_a = i_rect - self._drain_a()
        self.bus_v = max(0.0, self.ocv + self.battery_a * self.r_int)
        return self.bus_v, i_rect

    def _drain_a(self) -> float:
        """Net current the rectifiers must make up (load less the other sources)."""
        return self.load_a - self.pv_a - self.vebus_a

    def inputs(self) -> SocInputs:
        """What Venus's system service would report (SOC in %)."""
        return SocInputs(soc=self.soc * 100.0, battery_current_a=self.battery_a,
                         vebus_current_a=self.vebus_a, min_soc=self.min_soc)

    def integrate(self, dt: float) -> None:
        if self.capacity_ah and dt > 0:
            self.soc = max(0.0, min(1.0, self.soc + self.battery_a * dt / 3600.0
                                    / self.capacity_ah))


class SimulatedShelf:
    """N rectifiers plus a battery on one transport."""

    def __init__(self, transport, units: List[SimulatedRectifier],
                 battery: Optional[BatteryModel] = None) -> None:
        self.transport = transport
        self.units = list(units)
        self.battery = battery if battery is not None else BatteryModel()
        self._last_now = None  # type: Optional[float]

    def step(self, now: float) -> None:
        for frame in self.transport.recv_all():
            cmd = decode_command(frame)
            if cmd is None:
                continue
            for u in self.units:
                for reply in u.handle(cmd, now):
                    self.transport.send(reply)
        for u in self.units:
            u.update(now)
        self._solve(now)
        for u in self.units:
            for frame in u.step(now):
                self.transport.send(frame)

    def _solve(self, now: float) -> None:
        sources = [(u.regulation_target_v(), u.source_limit_a(now)) for u in self.units]
        bus_v, total = self.battery.solve(sources)
        total_limit = sum(lim for (_, lim) in sources if lim > 0)
        for u, (_, lim) in zip(self.units, sources):
            share = total * lim / total_limit if (lim > 0 and total_limit > 0) else 0.0
            u.apply_output(bus_v, share, now)
        if self._last_now is not None:
            self.battery.integrate(now - self._last_now)
        self._last_now = now


def run_forever(transport, shelf: SimulatedShelf,
                clock: Callable[[], float] = time.monotonic,
                sleep: Callable[[float], None] = time.sleep, tick_s: float = 0.01,
                should_stop: Optional[Callable[[], bool]] = None) -> None:
    """Real-time loop. The only place the wall clock is used."""
    while should_stop is None or not should_stop():
        shelf.step(clock())
        sleep(tick_s)


def make_units(count: int, **kwargs: object) -> List[SimulatedRectifier]:
    return [SimulatedRectifier(bytes([0x1A, 0x2B, 0x3C, 0x4D, 0x00, i + 1]), **kwargs)
            for i in range(count)]


def main(argv: Optional[List[str]] = None) -> int:
    from flatpack2.transport import SocketCanTransport

    ap = argparse.ArgumentParser(prog="python -m flatpack2.simulator",
                                 description="Flatpack2 shelf simulator on SocketCAN")
    ap.add_argument("ifname", help="CAN interface, e.g. vcan0 (not configured here)")
    ap.add_argument("--units", type=int, default=3)
    ap.add_argument("--ocv", type=float, default=51.0, help="battery open-circuit V")
    ap.add_argument("--r-int", type=float, default=0.01, help="battery resistance, ohm")
    ap.add_argument("--load", type=float, default=0.0, help="constant DC load, A")
    ap.add_argument("--default-v", type=float, default=53.5, help="EEPROM default V")
    ap.add_argument("--max-current", type=float, default=41.7)
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO)

    transport = SocketCanTransport(args.ifname)
    transport.open()
    units = make_units(args.units, max_current_a=args.max_current,
                       eeprom_default_v=args.default_v)
    shelf = SimulatedShelf(transport, units,
                           BatteryModel(args.ocv, args.r_int, args.load))
    log.info("simulating %d Flatpack2 units on %s", args.units, args.ifname)
    try:
        run_forever(transport, shelf)
    except KeyboardInterrupt:
        pass
    finally:
        transport.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
