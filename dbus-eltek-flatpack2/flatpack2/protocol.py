"""Eltek Flatpack2 CAN protocol codec (pure: no IO, no clock, no logging).

Origin: a Python port of the protocol work and controller behaviour in
ngustas/eltek-flatpack2-esphome (ESP32/ESPHome, MIT); see NOTICE.

See docs/ARCHITECTURE.md section 3.1 and docs/PROTOCOL.md.

Identifier layout: 0x[CC][UU][FFFF]: CC class (0x05 rectifiers), UU unit id
in bits 16-23, FFFF function. The login frame is the exception: it carries the
unit id in the function field (0x050048XX, XX = id * 4).

Python 3.8+ syntax only (ARCHITECTURE D5): typing.Optional/List/Dict are
used deliberately, hence the ruff exemptions below.
"""
# ruff: noqa: FA100
import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Union


@dataclass(frozen=True)
class Frame:
    """A 29-bit extended CAN frame."""

    can_id: int
    data: bytes


# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

CLASS_RECTIFIER = 0x05
CAN_EFF_MASK = 0x1FFFFFFF

STATE_NORMAL = 0x04
STATE_WARNING = 0x08
STATE_ALARM = 0x0C
STATE_WALKIN = 0x10
_STATES = (STATE_NORMAL, STATE_WARNING, STATE_ALARM, STATE_WALKIN)

UNIT_ID_MIN = 1
UNIT_ID_MAX = 0x3F
UNIT_BROADCAST = 0xFF

# Function codes (low 16 bits of the ID).
FN_LOGIN_REQUEST = 0x4400
FN_LOGIN_BASE = 0x4800  # | (unit_id << 2)
FN_SETPOINT = 0x4004
FN_CAPABILITY = 0x9C00
FN_CAPABILITY_ALT = 0x9FFC
FN_IDENTITY = 0xBC00
FN_ALARMS = 0xBFFC
FN_ENUMERATE = 0xBC02
FN_PARK = 0xAC02
FN_PARK_ACK = 0xAC00

# Identity selectors (op 0x50). SERIAL is from the reference YAML; the rest
# from PROTOCOL.md section 4.
SEL_MODEL = 0x00
SEL_PART_NUMBER = 0x04
SEL_SERIAL = 0x08
SEL_BUILD_YEAR = 0x14
SEL_BUILD_MONTH = 0x18
SEL_BUILD_DAY = 0x1C

# Voltage limits (ARCHITECTURE 9). VOLTAGE_MIN_V is the single source of truth
# for the lowest voltage we ever command or write to EEPROM: upstream's
# ``voltage_min`` (esphome/m5stack-eltek-shelf.yaml), bench-verified there.
# 43.5 V is NOT used until someone bench-tests it. control.py and config.py
# import this constant.
VOLTAGE_MIN_V = 43.7
VOLTAGE_MAX_V = 57.6
# Per-unit current floor in the setpoint frame. Upstream never sends 0 A or
# FF FF; behaviour at 0 is undocumented, so "no output" is expressed as 0.1 A
# (and, in the driver, by parking).
CURRENT_MIN_A = 0.1
# Backward-compatible names (older callers).
DEFAULT_VOLTAGE_MIN = VOLTAGE_MIN_V
DEFAULT_VOLTAGE_MAX = VOLTAGE_MAX_V
PARK_VOLTAGE_MIN = 40.0
PARK_VOLTAGE_MAX = 57.6

# Status voltage plausibility (ARCHITECTURE 3.1); reference YAML uses 100 V.
STATUS_VOLTAGE_MAX = 70.0
# Status current plausibility: reference YAML treats > 100 A as garbage.
STATUS_CURRENT_MAX = 100.0

ALARM_BIT_NAMES: Dict[int, str] = {
    0: "OVS Lockout",
    1: "Mod Fail Primary",
    2: "Mod Fail Secondary",
    3: "Hi Mains",
    4: "Lo Mains",
    5: "Hi Temp",
    6: "Low Temp",
    7: "Current Limit",
    8: "Internal Voltage",
    9: "Module Fail",
    10: "Fan1 speed Low",
    11: "Fan2 speed Low",
    12: "Low Output Voltage",
    13: "Sub Module Fail",
    14: "Fan3 speed Low",
    # bit 15 is blank/unused in the WebPower firmware
}


def describe_bits(bits: int) -> List[str]:
    """Names of the set bits, lowest first. Unnamed set bits become 'Bit N'."""
    out = []  # type: List[str]
    for n in range(16):
        if bits & (1 << n):
            out.append(ALARM_BIT_NAMES.get(n, f"Bit {n}"))
    return out


# --------------------------------------------------------------------------
# Decoded messages (rectifier -> controller)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Hello:
    serial: bytes  # 6 bytes
    prefix: int    # 0x1B or 0x1C


@dataclass(frozen=True)
class LoginRequest:
    unit_id: int   # 0 if unassigned
    serial: bytes  # 6 bytes


@dataclass(frozen=True)
class Status:
    unit_id: int
    state: int
    intake_c: int
    current_a: Optional[float]   # None if implausible / FF FF
    voltage_v: Optional[float]   # None if outside 0..70 V
    input_vac: int
    exhaust_c: int


@dataclass(frozen=True)
class Capability:
    unit_id: int
    max_current_a: float


@dataclass(frozen=True)
class IdentityChunk:
    unit_id: int
    selector: int
    seq: int          # raw sequence byte (bit 7 = first chunk)
    payload: bytes


@dataclass(frozen=True)
class AlarmBits:
    unit_id: int
    kind: str         # 'warning' | 'alarm'
    bits: int


@dataclass(frozen=True)
class ParkAck:
    unit_id: int
    voltage_v: float


@dataclass(frozen=True)
class DefaultVoltage:
    """EXPERIMENTAL, unverified on hardware: reply to read_default_voltage()."""
    unit_id: int
    voltage_v: float


Message = Union[Hello, LoginRequest, Status, Capability, IdentityChunk,
                AlarmBits, ParkAck, DefaultVoltage]


# --------------------------------------------------------------------------
# Decoded commands (controller -> rectifier), for the simulator and tools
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
    """EXPERIMENTAL, unverified on hardware."""


@dataclass(frozen=True)
class CmdPark:
    unit_id: int       # 0 = broadcast release
    voltage_v: float   # 0.0 = release


Command = Union[CmdLogin, CmdSetpoint, CmdEnumerate, CmdReadCapability,
                CmdReadIdentity, CmdReadAlarms, CmdWriteDefaultVoltage,
                CmdPark, CmdReadDefaultVoltage]


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def unit_id_of(can_id: int) -> int:
    """Unit id field (bits 16-23) of a Flatpack2 identifier."""
    return (can_id >> 16) & 0xFF


def _le16(data: bytes, i: int) -> int:
    return data[i] | (data[i + 1] << 8)


def _be16(data: bytes, i: int) -> int:
    return (data[i] << 8) | data[i + 1]


def _num(value: object, name: str) -> float:
    try:
        v = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, got {value!r}") from None
    if math.isnan(v) or math.isinf(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return v


def _scaled(value: object, name: str, scale: int, lo: float, hi: float) -> int:
    """Validate lo <= value <= hi and return round(value * scale)."""
    v = _num(value, name)
    if v < lo or v > hi:
        raise ValueError(f"{name} {value!r} out of range {lo}..{hi}")
    return round(v * scale)


def _check_unit(unit_id: object, allow_zero: bool = False) -> int:
    if isinstance(unit_id, bool) or not isinstance(unit_id, int):
        raise ValueError(f"unit_id must be an int, got {unit_id!r}")  # noqa: TRY004
    lo = 0 if allow_zero else UNIT_ID_MIN
    if unit_id < lo or unit_id > UNIT_ID_MAX:
        raise ValueError(f"unit_id {unit_id!r} out of range {lo}..{UNIT_ID_MAX}")
    return unit_id


def _addr(unit_id: int, function: int) -> int:
    return (CLASS_RECTIFIER << 24) | (unit_id << 16) | function


def _valid_unit_field(uu: int) -> bool:
    return UNIT_ID_MIN <= uu <= UNIT_ID_MAX


# --------------------------------------------------------------------------
# Encoders
# --------------------------------------------------------------------------

def login(unit_id: int, serial: bytes) -> Frame:
    """Login: ID 0x05004800 | (unit_id << 2), data = serial(6) + 00 00."""
    _check_unit(unit_id)
    serial = bytes(serial)
    if len(serial) != 6:
        raise ValueError(f"serial must be 6 bytes, got {len(serial)}")
    return Frame(0x05004800 | (unit_id << 2), serial + b"\x00\x00")


def setpoint(current_a: Optional[float], measured_v: float, target_v: float,
             ovp_v: float) -> Frame:
    """Broadcast setpoint 0x05FF4004, all fields LE16.

    current_a is the *per rectifier* limit in amps; None encodes FF FF
    (no limit). Voltages 0..65.535 V, current 0..6553.4 A (65535 deci-amps
    is reserved for the FF FF sentinel). The encoded current is floored at
    ``CURRENT_MIN_A`` (0.1 A): upstream never sends 0 A.

    ``measured_v`` (field 2) must carry the *target* voltage, exactly as the
    reference YAML does; callers must not pass the units' own output here.
    """
    if current_a is None:
        i10 = 0xFFFF
    else:
        i10 = _scaled(current_a, "current_a", 10, 0.0, 6553.4)
        i10 = max(i10, int(round(CURRENT_MIN_A * 10)))
    vm = _scaled(measured_v, "measured_v", 100, 0.0, 655.35)
    vt = _scaled(target_v, "target_v", 100, 0.0, 655.35)
    vo = _scaled(ovp_v, "ovp_v", 100, 0.0, 655.35)
    data = bytes([i10 & 0xFF, i10 >> 8, vm & 0xFF, vm >> 8,
                  vt & 0xFF, vt >> 8, vo & 0xFF, vo >> 8])
    return Frame(0x05FF4004, data)


def enumeration_prompt() -> Frame:
    """Ask every rectifier to announce its serial (reply on 0x05XX4400)."""
    return Frame(0x0500BC02, b"\x6D\x30\x00")


def read_capability(unit_id: int) -> Frame:
    """Request available max current: 0x05XX9C00, 20 01 00."""
    _check_unit(unit_id)
    return Frame(_addr(unit_id, FN_CAPABILITY), b"\x20\x01\x00")


def read_identity(unit_id: int, selector: int) -> Frame:
    """Request an identity field: 0x05XXBC00, 50 <sel> 00."""
    _check_unit(unit_id)
    if isinstance(selector, bool) or not isinstance(selector, int) \
            or not 0 <= selector <= 0xFF:
        raise ValueError(f"selector {selector!r} out of range 0..255")
    return Frame(_addr(unit_id, FN_IDENTITY), bytes([0x50, selector, 0x00]))


def read_warnings(unit_id: int) -> Frame:
    _check_unit(unit_id)
    return Frame(_addr(unit_id, FN_ALARMS), b"\x08\x04\x00")


def read_alarms(unit_id: int) -> Frame:
    _check_unit(unit_id)
    return Frame(_addr(unit_id, FN_ALARMS), b"\x08\x08\x00")


def write_default_voltage(voltage_v: float) -> Frame:
    """Write the EEPROM default voltage: 0x05009C00, 29 15 00 <V*100 LE>.

    Unit byte is 0, so it reaches every logged-in rectifier. Range VOLTAGE_MIN_V (43.7)..57.6 V.
    """
    cv = _scaled(voltage_v, "voltage_v", 100, VOLTAGE_MIN_V, VOLTAGE_MAX_V)
    return Frame(0x05009C00, bytes([0x29, 0x15, 0x00, cv & 0xFF, cv >> 8]))


def read_default_voltage() -> Frame:
    """EXPERIMENTAL, UNVERIFIED ON HARDWARE: read the EEPROM default voltage.

    0x05009C00, 28 15 00. Inferred from the grammar (read op = write op 0x29
    minus 1, as 0x20/0x23 vs capability). The driver must never send this in
    normal operation; it exists for the CLI only.
    """
    return Frame(0x05009C00, b"\x28\x15\x00")


def park(unit_id: int, voltage_v: float) -> Frame:
    """Park (standby) a unit: 0x05XXAC02, 7B 04 00 <V*10 BE> 01 01.

    Must be repeated as a keepalive (~3.5 s). Phase 2; unused in v1.
    """
    _check_unit(unit_id)
    dv = _scaled(voltage_v, "voltage_v", 10, PARK_VOLTAGE_MIN, PARK_VOLTAGE_MAX)
    return Frame(_addr(unit_id, FN_PARK),
                 bytes([0x7B, 0x04, 0x00, dv >> 8, dv & 0xFF, 0x01, 0x01]))


def release(unit_id: int) -> Frame:
    """Release a parked unit: same frame as park with zero volts.

    unit_id 0 is the broadcast release used by the Smartpack.
    """
    _check_unit(unit_id, allow_zero=True)
    return Frame(_addr(unit_id, FN_PARK),
                 bytes([0x7B, 0x04, 0x00, 0x00, 0x00, 0x01, 0x01]))


# --------------------------------------------------------------------------
# Decoder (rectifier -> controller)
# --------------------------------------------------------------------------

def decode(frame: Frame) -> Optional[Message]:
    """Decode a frame from a rectifier. Never raises; None if unrecognised."""
    try:
        return _decode(frame)
    except Exception:  # noqa: BLE001  (decode() must be total)
        return None


def _decode(frame: Frame) -> Optional[Message]:
    can_id = frame.can_id
    data = bytes(frame.data)
    if not isinstance(can_id, int) or can_id < 0 or can_id > CAN_EFF_MASK:
        return None
    if (can_id >> 24) != CLASS_RECTIFIER:
        return None
    n = len(data)
    uu = unit_id_of(can_id)
    fn = can_id & 0xFFFF

    # Status 0x05XX40YY (len 8). 0x05FF4004 is the setpoint broadcast, whose
    # unit field (0xFF) is outside 1..0x3F, so it is not mistaken for status.
    if (fn & 0xFF00) == 0x4000 and (fn & 0xFF) in _STATES \
            and n == 8 and _valid_unit_field(uu):
        raw_i = _le16(data, 1)
        raw_v = _le16(data, 3)
        current = None  # type: Optional[float]
        if raw_i != 0xFFFF and raw_i / 10.0 <= STATUS_CURRENT_MAX:
            current = raw_i / 10.0
        volts = raw_v / 100.0  # type: Optional[float]
        if volts is not None and volts > STATUS_VOLTAGE_MAX:
            volts = None
        return Status(uu, fn & 0xFF, data[0], current, volts,
                      _le16(data, 5), data[7])

    # Login request 0x05XX4400: payload begins with the 6-byte serial.
    if fn == FN_LOGIN_REQUEST:
        if n < 6 or uu > UNIT_ID_MAX:
            return None
        return LoginRequest(uu, data[:6])

    # Hello 0x0500XXXX (unit field 0): 1B|1C + serial(6) + 00. The XXXX bits
    # are not used (the reference controller ignores them too).
    if uu == 0 and n == 8 and data[0] in (0x1B, 0x1C) \
            and fn not in (FN_IDENTITY, FN_ALARMS, FN_CAPABILITY, FN_ENUMERATE,
                           FN_PARK, FN_PARK_ACK):
        return Hello(data[1:7], data[0])

    if not _valid_unit_field(uu):
        return None

    # EXPERIMENTAL (unverified): default-voltage read reply 2B 15 00 <LE16 cV>.
    if fn == FN_CAPABILITY and n >= 5 and data[0] == 0x2B and data[1] == 0x15 \
            and data[2] == 0x00:
        return DefaultVoltage(uu, _le16(data, 3) / 100.0)

    # Capability response 23 01 00 <LE16 deci-amps> on 9C00 or 9FFC.
    if fn in (FN_CAPABILITY, FN_CAPABILITY_ALT):
        if n >= 5 and data[0] == 0x23 and data[1] == 0x01:
            return Capability(uu, _le16(data, 3) / 10.0)
        return None

    # Identity chunk 53 <sel> <seq> <data...> on BC00 (and BFFC, per the
    # reference YAML, which accepts the serial on both).
    if fn in (FN_IDENTITY, FN_ALARMS) and n >= 3 and data[0] == 0x53:
        return IdentityChunk(uu, data[1], data[2], data[3:])

    # Warning/alarm response 0E <04|08> 00 <bits LE16> on BFFC.
    if fn == FN_ALARMS:
        if n >= 5 and data[0] == 0x0E and data[1] in (0x04, 0x08):
            kind = "warning" if data[1] == 0x04 else "alarm"
            return AlarmBits(uu, kind, _le16(data, 3))
        return None

    # Park ack 33 05 00 <V*10 BE> 01 01 on AC00.
    if fn == FN_PARK_ACK:
        if n >= 5 and data[0] == 0x33 and data[1] == 0x05:
            return ParkAck(uu, _be16(data, 3) / 10.0)
        return None

    return None


# --------------------------------------------------------------------------
# Command decoder (controller -> rectifier): used by simulator and tools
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
    if not isinstance(can_id, int) or can_id < 0 or can_id > CAN_EFF_MASK:
        return None
    if (can_id >> 24) != CLASS_RECTIFIER:
        return None
    n = len(data)
    uu = unit_id_of(can_id)
    fn = can_id & 0xFFFF

    if can_id == 0x05FF4004:
        if n != 8:
            return None
        i10 = _le16(data, 0)
        return CmdSetpoint(None if i10 == 0xFFFF else i10 / 10.0,
                           _le16(data, 2) / 100.0, _le16(data, 4) / 100.0,
                           _le16(data, 6) / 100.0)
    if uu == 0 and (fn & 0xFF03) == FN_LOGIN_BASE and (fn & 0xFC) != 0:
        if n >= 6:
            return CmdLogin((fn & 0xFF) >> 2, data[:6])
        return None
    if can_id == 0x0500BC02:
        return CmdEnumerate() if data == b"\x6D\x30\x00" else None
    if can_id == 0x05009C00 and n >= 3 and data[:3] == b"\x28\x15\x00":
        return CmdReadDefaultVoltage()   # EXPERIMENTAL, unverified
    if can_id == 0x05009C00 and n >= 5 and data[:3] == b"\x29\x15\x00":
        return CmdWriteDefaultVoltage(_le16(data, 3) / 100.0)
    if fn == FN_PARK and n >= 5 and data[:3] == b"\x7B\x04\x00" and uu <= UNIT_ID_MAX:
        return CmdPark(uu, _be16(data, 3) / 10.0)
    if not _valid_unit_field(uu):
        return None
    if fn in (FN_CAPABILITY, FN_CAPABILITY_ALT) and n >= 3 \
            and data[:3] == b"\x20\x01\x00":
        return CmdReadCapability(uu)
    if fn == FN_IDENTITY and n >= 3 and data[0] == 0x50:
        return CmdReadIdentity(uu, data[1])
    if fn == FN_ALARMS and n >= 3 and data[0] == 0x08 and data[1] in (0x04, 0x08):
        return CmdReadAlarms(uu, "warning" if data[1] == 0x04 else "alarm")
    return None


# --------------------------------------------------------------------------
# Identity reassembly
# --------------------------------------------------------------------------

class IdentityAssembler:
    """Reassemble multi-frame identity replies.

    Chunks arrive with a descending sequence counter; bit 7 is set on the
    first chunk (e.g. 86 05 04 03 02 01). feed() returns the assembled bytes
    when the chunk with count 1 arrives, else None. Out-of-order or orphan
    chunks reset the partial state for that (unit, selector) and return None.
    Pure: holds state only, no clock.
    """

    MAX_LEN = 64

    def __init__(self) -> None:
        # (unit_id, selector) -> (expected next count, buffer)
        self._partial = {}  # type: dict

    def feed(self, chunk: IdentityChunk) -> Optional[bytes]:
        key = (chunk.unit_id, chunk.selector)
        count = chunk.seq & 0x7F
        if chunk.seq & 0x80:
            buf = bytearray(chunk.payload)
        else:
            state = self._partial.get(key)
            if state is None or state[0] != count:
                self._partial.pop(key, None)
                return None
            buf = state[1]
            buf.extend(chunk.payload)
        if len(buf) > self.MAX_LEN:
            self._partial.pop(key, None)
            return None
        if count <= 1:
            self._partial.pop(key, None)
            return bytes(buf)
        self._partial[key] = (count - 1, buf)
        return None

    def reset(self) -> None:
        self._partial.clear()


def identity_text(raw: bytes) -> str:
    """Decode an assembled ASCII identity string (strip NUL/space padding)."""
    return raw.rstrip(b"\x00 ").decode("ascii", "replace")
