"""Tests for flatpack2.protocol: golden frames from docs/PROTOCOL.md."""
import os
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2"))

from flatpack2 import protocol as p
from flatpack2.protocol import Frame

SERIAL = bytes([0x19, 0x38, 0x00, 0x12, 0x34, 0x56])


def h(s):
    return bytes.fromhex(s.replace(" ", ""))


# ---------------------------------------------------------------- encoders

def test_login_golden():
    f = p.login(1, SERIAL)
    assert f == Frame(0x05004804, SERIAL + b"\x00\x00")
    assert p.login(0x3F, SERIAL).can_id == 0x050048FC


@pytest.mark.parametrize("uid", [0, 0x40, -1, 256])
def test_login_bad_unit(uid):
    with pytest.raises(ValueError):
        p.login(uid, SERIAL)


@pytest.mark.parametrize("serial", [b"", b"12345", b"1234567"])
def test_login_bad_serial(serial):
    with pytest.raises(ValueError):
        p.login(1, serial)


def test_setpoint_golden():
    # 12.5 A, 53.50 V measured and target, OVP 59.50 V (0x173E)
    f = p.setpoint(12.5, 53.5, 53.5, 59.5)
    assert f.can_id == 0x05FF4004
    assert f.data == h("7D 00 E6 14 E6 14 3E 17")


def test_setpoint_no_limit():
    f = p.setpoint(None, 52.0, 52.0, 59.5)
    assert f.data[:2] == b"\xFF\xFF"


def test_setpoint_ovp_smartpack():
    assert p.setpoint(1, 50, 50, 58.99).data[6:] == h("0B 17")


@pytest.mark.parametrize("args", [
    (-0.1, 50, 50, 59), (6553.5, 50, 50, 59), (10, -1, 50, 59),
    (10, 50, 656, 59), (10, 50, 50, 700), (float("nan"), 50, 50, 59),
    (10, float("inf"), 50, 59), ("x", 50, 50, 59),
])
def test_setpoint_invalid(args):
    with pytest.raises(ValueError):
        p.setpoint(*args)


def test_enumeration_prompt_golden():
    assert p.enumeration_prompt() == Frame(0x0500BC02, h("6D 30 00"))


def test_read_capability_golden():
    assert p.read_capability(2) == Frame(0x05029C00, h("20 01 00"))


def test_read_identity_golden():
    assert p.read_identity(3, p.SEL_PART_NUMBER) == Frame(0x0503BC00, h("50 04 00"))
    with pytest.raises(ValueError):
        p.read_identity(3, 256)


def test_read_warnings_alarms_golden():
    assert p.read_warnings(1) == Frame(0x0501BFFC, h("08 04 00"))
    assert p.read_alarms(1) == Frame(0x0501BFFC, h("08 08 00"))


def test_write_default_voltage_golden():
    assert p.write_default_voltage(48.0) == Frame(0x05009C00, h("29 15 00 C0 12"))


@pytest.mark.parametrize("v", [43.5, 43.69, 57.61, 0, 100, float("nan")])
def test_write_default_voltage_range(v):
    with pytest.raises(ValueError):
        p.write_default_voltage(v)


def test_write_default_voltage_bounds_ok():
    p.write_default_voltage(43.7)
    p.write_default_voltage(57.6)


def test_voltage_floor_is_43_7_single_source():
    # ARCHITECTURE 9: upstream's voltage_min; 43.5 V is unverified.
    assert p.VOLTAGE_MIN_V == 43.7
    assert p.DEFAULT_VOLTAGE_MIN == p.VOLTAGE_MIN_V   # legacy alias
    assert p.write_default_voltage(43.7).data[3:] == (4370).to_bytes(2, "little")


@pytest.mark.parametrize("amps", [0.0, 0.04, 0.05, 0.1])
def test_setpoint_current_floored_at_0_1_a(amps):
    f = p.setpoint(amps, 52.0, 52.0, 59.5)
    assert f.data[:2] == h("01 00")            # 0.1 A = 1 deci-amp, never 0
    assert p.decode_command(f).current_a == 0.1


def test_setpoint_floor_does_not_touch_other_values():
    assert p.setpoint(0.2, 52, 52, 59.5).data[:2] == h("02 00")
    assert p.setpoint(None, 52, 52, 59.5).data[:2] == h("FF FF")
    with pytest.raises(ValueError):
        p.setpoint(-0.1, 52, 52, 59.5)


def test_park_golden():
    # 45.6 V -> 456 deci-volts -> 01 C8 (big-endian)
    assert p.park(1, 45.6) == Frame(0x0501AC02, h("7B 04 00 01 C8 01 01"))


def test_release_golden():
    assert p.release(2) == Frame(0x0502AC02, h("7B 04 00 00 00 01 01"))
    assert p.release(0).can_id == 0x0500AC02  # broadcast release


def test_park_invalid():
    with pytest.raises(ValueError):
        p.park(0, 45.6)
    with pytest.raises(ValueError):
        p.park(1, 70.0)
    with pytest.raises(ValueError):
        p.release(0x40)


# ----------------------------------------------------------------- decode

def test_decode_hello():
    for prefix in (0x1B, 0x1C):
        f = Frame(0x05001234, bytes([prefix]) + SERIAL + b"\x00")
        assert p.decode(f) == p.Hello(SERIAL, prefix)


def test_decode_login_request():
    f = Frame(0x05004400, SERIAL + b"\x00\x00")
    assert p.decode(f) == p.LoginRequest(0, SERIAL)
    f = Frame(0x05024400, SERIAL + b"\x00\x00")
    assert p.decode(f) == p.LoginRequest(2, SERIAL)
    assert p.decode(Frame(0x05004400, b"\x01\x02")) is None


def test_decode_status():
    # 28 C inlet, 12.5 A, 53.50 V, 230 Vac, 41 C outlet
    f = Frame(0x05014004, h("1C 7D 00 E6 14 E6 00 29"))
    assert p.decode(f) == p.Status(1, p.STATE_NORMAL, 28, 12.5, 53.5, 230, 41)


@pytest.mark.parametrize("yy,state", [(0x04, p.STATE_NORMAL), (0x08, p.STATE_WARNING),
                                       (0x0C, p.STATE_ALARM), (0x10, p.STATE_WALKIN)])
def test_decode_status_states(yy, state):
    m = p.decode(Frame(0x05024000 | yy, h("1C 00 00 E6 14 E6 00 29")))
    assert isinstance(m, p.Status) and m.state == state and m.unit_id == 2


def test_decode_status_other_state_is_none():
    assert p.decode(Frame(0x05014005, bytes(8))) is None


def test_decode_status_voltage_clamp():
    # 652 V seen during a bus collapse: 0xFEF4 -> 65.268 *10... use 65200 cV
    m = p.decode(Frame(0x05014004, h("1C 00 00 B0 FE E6 00 29")))
    assert m.voltage_v is None
    assert m.current_a == 0.0
    # exactly at the limit is plausible, just above is not
    assert p.decode(Frame(0x05014004, h("1C 00 00 58 1B 00 00 00"))).voltage_v == 70.0
    assert p.decode(Frame(0x05014004, h("1C 00 00 59 1B 00 00 00"))).voltage_v is None


def test_decode_status_current_none():
    m = p.decode(Frame(0x05014004, h("1C FF FF E6 14 E6 00 29")))
    assert m.current_a is None
    assert m.voltage_v == 53.5
    # > 100 A is implausible too
    m = p.decode(Frame(0x05014004, h("1C E9 03 E6 14 E6 00 29")))
    assert m.current_a is None


def test_setpoint_broadcast_not_status():
    f = p.setpoint(12.5, 53.5, 53.5, 59.5)
    assert p.decode(f) is None


def test_decode_status_wrong_length():
    assert p.decode(Frame(0x05014004, bytes(7))) is None


def test_decode_capability():
    for fn in (0x9C00, 0x9FFC):
        f = Frame(0x05000000 | (1 << 16) | fn, h("23 01 00 A6 01"))  # 0x01A6 = 42.2 A
        assert p.decode(f) == p.Capability(1, 42.2)
    assert p.decode(Frame(0x05019C00, h("23 15 00 A6 01"))) is None
    assert p.decode(Frame(0x05019C00, h("23 01 00 A6"))) is None


def test_decode_alarm_bits():
    f = Frame(0x0501BFFC, h("0E 04 00 80 00"))
    m = p.decode(f)
    assert m == p.AlarmBits(1, "warning", 0x0080)
    m = p.decode(Frame(0x0501BFFC, h("0E 08 00 03 10")))
    assert m == p.AlarmBits(1, "alarm", 0x1003)
    # our own request must not decode as a response
    assert p.decode(p.read_alarms(1)) is None


def test_decode_park_ack():
    m = p.decode(Frame(0x0501AC00, h("33 05 00 01 C8 01 01")))
    assert m == p.ParkAck(1, 45.6)
    m = p.decode(Frame(0x0501AC00, h("33 05 00 00 00 01 01")))
    assert m == p.ParkAck(1, 0.0)
    assert p.decode(p.park(1, 45.6)) is None  # AC02 is a command, not an ack


def test_decode_ignores_other_classes_and_garbage():
    assert p.decode(Frame(0x01014004, bytes(8))) is None
    assert p.decode(Frame(0x05014004, b"")) is None
    assert p.decode(Frame(-1, b"")) is None
    assert p.decode(Frame(0x7FFFFFFF, bytes(8))) is None


def test_unit_id_of():
    assert p.unit_id_of(0x05024004) == 2
    assert p.unit_id_of(0x05FF4004) == 0xFF
    assert p.unit_id_of(0x05004400) == 0


# ------------------------------------------------------- identity assembly

def _chunks(unit, sel, payloads):
    n = len(payloads)
    out = []
    for i, pl in enumerate(payloads):
        seq = n - i
        if i == 0:
            seq |= 0x80
        out.append(Frame(0x05000000 | (unit << 16) | 0xBC00,
                         bytes([0x53, sel, seq]) + pl))
    return out


def test_identity_chunk_decode():
    m = p.decode(Frame(0x0501BC00, h("53 00 86 46 4C 41 54 50")))
    assert m == p.IdentityChunk(1, 0, 0x86, b"FLATP")
    assert p.decode(p.read_identity(1, 0)) is None


def test_identity_assembly_model():
    text = b"FLATPACK2 48/2000 HE"
    parts = [text[i:i + 5] for i in range(0, len(text), 5)]
    asm = p.IdentityAssembler()
    result = None
    for i, f in enumerate(_chunks(1, p.SEL_MODEL, parts)):
        r = asm.feed(p.decode(f))
        if i < len(parts) - 1:
            assert r is None
        else:
            result = r
    assert result == text
    assert p.identity_text(result) == "FLATPACK2 48/2000 HE"


def test_identity_assembly_single_and_interleaved():
    asm = p.IdentityAssembler()
    single = p.decode(Frame(0x0501BC00, h("53 14 81 E3 07")))
    assert asm.feed(single) == h("E3 07")
    a = _chunks(1, 0, [b"AB", b"CD"])
    b = _chunks(2, 0, [b"WX", b"YZ"])
    assert asm.feed(p.decode(a[0])) is None
    assert asm.feed(p.decode(b[0])) is None
    assert asm.feed(p.decode(a[1])) == b"ABCD"
    assert asm.feed(p.decode(b[1])) == b"WXYZ"


def test_identity_assembly_orphan_and_gap():
    asm = p.IdentityAssembler()
    c = _chunks(1, 0, [b"AA", b"BB", b"CC"])
    assert asm.feed(p.decode(c[1])) is None  # orphan
    asm.feed(p.decode(c[0]))
    assert asm.feed(p.decode(c[2])) is None  # gap resets
    assert asm.feed(p.decode(c[1])) is None  # state was dropped
    # a fresh start works again
    asm.feed(p.decode(c[0]))
    asm.feed(p.decode(c[1]))
    assert asm.feed(p.decode(c[2])) == b"AABBCC"


def test_identity_assembly_length_cap():
    asm = p.IdentityAssembler()
    big = p.IdentityChunk(1, 0, 0x80 | 0x7F, bytes(8))
    r = None
    for _ in range(20):
        r = asm.feed(big)
    assert r is None


# ------------------------------------------------------------ alarm names

def test_alarm_names():
    assert p.ALARM_BIT_NAMES[7] == "Current Limit"
    assert p.ALARM_BIT_NAMES[12] == "Low Output Voltage"
    assert p.describe_bits(0) == []
    assert p.describe_bits(0x0081) == ["OVS Lockout", "Current Limit"]
    assert p.describe_bits(0x8000) == ["Bit 15"]


def test_state_constants():
    assert (p.STATE_NORMAL, p.STATE_WARNING, p.STATE_ALARM, p.STATE_WALKIN) == (4, 8, 12, 16)


# ------------------------------------------------- command round trips

def test_decode_command_roundtrips():
    assert p.decode_command(p.login(3, SERIAL)) == p.CmdLogin(3, SERIAL)
    assert p.decode_command(p.setpoint(12.5, 53.5, 53.5, 59.5)) == \
        p.CmdSetpoint(12.5, 53.5, 53.5, 59.5)
    assert p.decode_command(p.setpoint(None, 52, 52, 59.5)).current_a is None
    assert p.decode_command(p.enumeration_prompt()) == p.CmdEnumerate()
    assert p.decode_command(p.read_capability(2)) == p.CmdReadCapability(2)
    assert p.decode_command(p.read_identity(2, 4)) == p.CmdReadIdentity(2, 4)
    assert p.decode_command(p.read_warnings(2)) == p.CmdReadAlarms(2, "warning")
    assert p.decode_command(p.read_alarms(2)) == p.CmdReadAlarms(2, "alarm")
    assert p.decode_command(p.write_default_voltage(48.0)) == p.CmdWriteDefaultVoltage(48.0)
    assert p.decode_command(p.park(1, 45.6)) == p.CmdPark(1, 45.6)
    assert p.decode_command(p.release(1)) == p.CmdPark(1, 0.0)
    assert p.decode_command(Frame(0x05014004, bytes(8))) is None


# ------------------------------------------------------------------- fuzz

@settings(max_examples=500, deadline=None)
@given(st.integers(min_value=0, max_value=0x1FFFFFFF), st.binary(max_size=8))
def test_decode_never_raises(can_id, data):
    p.decode(Frame(can_id, data))
    p.decode_command(Frame(can_id, data))


@settings(max_examples=500, deadline=None)
@given(st.integers(min_value=0, max_value=0xFFFF), st.integers(min_value=0, max_value=0xFF),
       st.binary(max_size=8))
def test_decode_never_raises_class5(fn, uu, data):
    f = Frame(0x05000000 | (uu << 16) | fn, data)
    p.decode(f)
    p.decode_command(f)


@settings(max_examples=300, deadline=None)
@given(st.integers(min_value=-(2 ** 40), max_value=2 ** 40), st.binary(max_size=8))
def test_decode_weird_ids(can_id, data):
    p.decode(Frame(can_id, data))


@settings(max_examples=300, deadline=None)
@given(st.floats(allow_nan=True, allow_infinity=True) | st.none(),
       st.floats(allow_nan=True, allow_infinity=True),
       st.floats(allow_nan=True, allow_infinity=True),
       st.floats(allow_nan=True, allow_infinity=True))
def test_setpoint_raises_only_valueerror(i, vm, vt, vo):
    try:
        f = p.setpoint(i, vm, vt, vo)
    except ValueError:
        return
    assert len(f.data) == 8 and f.can_id == 0x05FF4004


# ------------------------------------------------ experimental default read

def test_read_default_voltage_frame_experimental():
    f = p.read_default_voltage()
    assert f == Frame(0x05009C00, h("28 15 00"))
    assert isinstance(p.decode_command(f), p.CmdReadDefaultVoltage)


def test_default_voltage_response_decodes_experimental():
    # 43.50 V = 4350 cV = 0x10FE
    m = p.decode(Frame(0x05019C00, h("2B 15 00 FE 10")))
    assert m == p.DefaultVoltage(1, 43.5)
    # a capability reply is unaffected
    assert isinstance(p.decode(Frame(0x05019C00, h("23 01 00 A5 01"))), p.Capability)
    # wrong selector / short frames are not a DefaultVoltage
    assert p.decode(Frame(0x05019C00, h("2B 16 00 FE 10"))) is None
    assert p.decode(Frame(0x05019C00, h("2B 15 00 FE"))) is None
