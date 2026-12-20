"""Simulator tests: act as the controller by hand over a LoopbackPair."""
from flatpack2 import protocol as p
from flatpack2.simulator import (
    BatteryModel,
    CmdEnumerate,
    CmdLogin,
    CmdPark,
    CmdReadAlarms,
    CmdReadCapability,
    CmdReadDefaultVoltage,
    CmdReadIdentity,
    CmdSetpoint,
    CmdWriteDefaultVoltage,
    SimulatedRectifier,
    SimulatedShelf,
    decode_command,
    make_units,
)
from flatpack2.transport import LoopbackPair
from hypothesis import given, settings
from hypothesis import strategies as st

SERIAL = bytes([1, 2, 3, 4, 5, 6])


class Bench:
    """Fake-clock harness: controller end + shelf, decoded rx log."""

    def __init__(self, units=None, battery=None):
        self.pair = LoopbackPair()
        self.ctrl = self.pair.driver
        self.units = units if units is not None else [SimulatedRectifier(SERIAL)]
        self.battery = battery or BatteryModel(ocv=51.0, r_int=0.01)
        self.shelf = SimulatedShelf(self.pair.simulator, self.units, self.battery)
        self.now = 0.0
        self.rx = []  # (time, Frame, decoded)

    def send(self, frame):
        self.ctrl.send(frame)

    def run(self, seconds, setpoint=None, refresh=1.0):
        """Advance in 10 ms ticks; optionally broadcast `setpoint` every `refresh` s."""
        end = self.now + seconds
        next_sp = self.now
        while self.now < end - 1e-9:
            if setpoint is not None and self.now >= next_sp - 1e-9:
                self.send(setpoint)
                next_sp += refresh
            self.shelf.step(self.now)
            for f in self.ctrl.recv_all():
                self.rx.append((self.now, f, p.decode(f)))
            self.now = round(self.now + 0.01, 6)

    def take(self, kind):
        out = [m for (_, _, m) in self.rx if isinstance(m, kind)]
        self.rx = [r for r in self.rx if not isinstance(r[2], kind)]
        return out

    def clear(self):
        self.rx = []

    def login(self, unit_id=1, serial=SERIAL):
        self.send(p.login(unit_id, serial))
        self.run(0.02)


SP = p.setpoint(None, 53.5, 53.5, 59.5)


def test_logged_out_hello_and_login_request():
    b = Bench()
    b.run(0.05)
    hellos = b.take(p.Hello)
    reqs = b.take(p.LoginRequest)
    assert len(hellos) == 1 and hellos[0].serial == SERIAL and hellos[0].prefix == 0x1C
    assert len(reqs) == 1 and reqs[0].serial == SERIAL and reqs[0].unit_id == 0
    b.run(16.2)
    assert len(b.take(p.Hello)) == 1
    assert b.take(p.Status) == []   # unassigned units are not decodable as status


def test_login_then_status_with_unit_id():
    b = Bench()
    b.login(7)
    b.clear()
    b.run(1.0, SP)
    st = b.take(p.Status)
    assert 9 <= len(st) <= 11
    assert all(s.unit_id == 7 for s in st)
    assert b.units[0].logged_in
    assert b.take(p.Hello) == []
    last = st[-1]
    assert last.input_vac == 230
    assert last.voltage_v is not None and last.intake_c == 25


def test_status_state_and_remembered_id_in_login_request():
    b = Bench()
    b.login(3)
    b.run(14.0)             # no addressed traffic: login lapses
    reqs = b.take(p.LoginRequest)
    assert any(r.unit_id == 3 for r in reqs)


def test_walkin_then_normal_then_target_change():
    b = Bench()
    b.login(1)
    b.clear()
    b.run(3.0, SP)
    early = b.take(p.Status)
    assert early and all(s.state == p.STATE_WALKIN for s in early)
    assert early[-1].current_a > early[0].current_a   # ramp
    b.run(4.0, SP)
    b.clear()
    b.run(0.5, SP)
    assert all(s.state == p.STATE_NORMAL for s in b.take(p.Status))
    # a >2 V step re-enters walk-in
    b.send(p.setpoint(None, 53.5, 48.0, 59.5))
    b.run(0.5, p.setpoint(None, 48.0, 48.0, 59.5))
    assert p.STATE_WALKIN in [s.state for s in b.take(p.Status)]
    # a small step does not
    b.run(6.0, p.setpoint(None, 48.0, 48.0, 59.5))
    b.clear()
    b.run(0.5, p.setpoint(None, 48.0, 49.5, 59.5))
    assert all(s.state == p.STATE_NORMAL for s in b.take(p.Status))


def test_login_refresh_does_not_restart_walkin():
    b = Bench()
    b.login(1)
    b.run(7.0, SP)
    b.send(p.login(1, SERIAL))
    b.clear()
    b.run(0.5, SP)
    assert all(s.state == p.STATE_NORMAL for s in b.take(p.Status))


def test_setpoint_tracking_voltage_and_current_limit():
    b = Bench(battery=BatteryModel(ocv=51.0, r_int=0.01))
    b.login(1)
    b.run(7.0, p.setpoint(10.0, 52.0, 52.0, 59.5))
    b.clear()
    b.run(0.3, p.setpoint(10.0, 52.0, 52.0, 59.5))
    s = b.take(p.Status)[-1]
    # target 52 V needs 100 A; limited to 10 A -> 51.1 V, 10 A, current-limit warning
    assert abs(s.current_a - 10.0) < 0.11
    assert abs(s.voltage_v - 51.1) < 0.02
    assert s.state == p.STATE_WARNING
    b.run(0.3, p.setpoint(None, 51.3, 51.3, 59.5))
    b.clear()
    b.run(0.3, p.setpoint(None, 51.3, 51.3, 59.5))
    s = b.take(p.Status)[-1]
    assert abs(s.voltage_v - 51.3) < 0.02
    assert abs(s.current_a - 30.0) < 0.11


def test_login_expiry_falls_back_to_eeprom_default():
    u = SimulatedRectifier(SERIAL, eeprom_default_v=52.0)
    b = Bench(units=[u], battery=BatteryModel(ocv=49.0, r_int=0.01))
    b.login(1)
    b.run(7.0, p.setpoint(5.0, 48.0, 48.0, 59.5))
    assert u.logged_in and u.regulation_target_v() == 48.0
    b.clear()
    b.run(10.5)                   # ~11.5 s after the last setpoint
    assert u.logged_in
    b.run(2.0)                    # ~13.5 s: lapsed
    assert not u.logged_in
    assert any(r.unit_id == 1 for r in b.take(p.LoginRequest))   # remembered id
    assert u.regulation_target_v() == 52.0
    assert u.limit_a is None
    b.clear()
    b.run(0.5)
    s = b.take(p.Status)[-1]
    # 52 V default, unlimited current (capability 41.7 A) into 49 V battery
    assert abs(s.current_a - 41.7) < 0.11
    assert abs(s.voltage_v - (49.0 + 41.7 * 0.01)) < 0.02


def test_setpoint_refreshes_login():
    b = Bench()
    b.login(1)
    b.run(40.0, SP)
    assert b.units[0].logged_in


def test_enumeration_reply_even_when_logged_in():
    b = Bench()
    b.run(0.05)
    b.clear()
    b.send(p.enumeration_prompt())
    b.run(0.01)
    r = b.take(p.LoginRequest)
    assert len(r) == 1 and r[0].serial == SERIAL and r[0].unit_id == 0
    b.login(5)
    b.clear()
    b.send(p.enumeration_prompt())
    b.run(0.01)
    r = b.take(p.LoginRequest)
    assert len(r) == 1 and r[0].unit_id == 5 and r[0].serial == SERIAL


def test_capability_identity_and_alarm_replies():
    u = SimulatedRectifier(SERIAL, build_date=(2019, 6, 12))
    b = Bench(units=[u])
    b.login(2)
    b.clear()
    b.send(p.read_capability(2))
    b.send(p.read_capability(3))   # someone else's id: ignored
    b.run(0.01)
    caps = b.take(p.Capability)
    assert len(caps) == 1 and caps[0].unit_id == 2 and caps[0].max_current_a == 41.7
    u.input_limit_a = 25.5
    b.send(p.read_capability(2))
    b.run(0.01)
    assert b.take(p.Capability)[0].max_current_a == 25.5

    asm = p.IdentityAssembler()
    results = {}
    for sel in (0x00, 0x04, 0x08, 0x14, 0x18, 0x1C):
        b.clear()
        b.send(p.read_identity(2, sel))
        b.run(0.01)
        for chunk in b.take(p.IdentityChunk):
            assert chunk.unit_id == 2 and chunk.selector == sel
            done = asm.feed(chunk)
            if done is not None:
                results[sel] = done
    assert p.identity_text(results[0x00]) == "FLATPACK2 48/2000 HE"
    assert p.identity_text(results[0x04]) == "241115.105"
    assert results[0x08] == SERIAL
    assert int.from_bytes(results[0x14], "little") == 2019
    assert results[0x18] == b"\x06" and results[0x1C] == b"\x0c"

    b.clear()
    b.send(p.read_identity(2, 0x00))
    b.run(0.01)
    seqs = [c.seq for c in b.take(p.IdentityChunk)]
    assert seqs == [0x84, 3, 2, 1]

    u.part_number = None
    b.clear()
    b.send(p.read_identity(2, 0x04))
    b.run(0.01)
    assert b.take(p.IdentityChunk) == []

    u.set_warning_bits(0x0010)
    u.set_alarm_bits(0x0200)
    b.clear()
    b.send(p.read_warnings(2))
    b.send(p.read_alarms(2))
    b.run(0.01)
    bits = {m.kind: m.bits for m in b.take(p.AlarmBits)}
    assert bits == {"warning": 0x0010, "alarm": 0x0200}


def test_write_eeprom_default_takes_effect_on_logout():
    u = SimulatedRectifier(SERIAL)
    b = Bench(units=[u])
    b.login(1)
    b.send(p.write_default_voltage(48.0))
    b.run(0.02)
    assert u.eeprom_default_v == 48.0
    assert u.regulation_target_v() == 53.5 or u.logged_in
    b.run(14.0)
    assert not u.logged_in and u.regulation_target_v() == 48.0


def test_ovp_alarm_zero_current():
    u = SimulatedRectifier(SERIAL)
    b = Bench(units=[u])
    b.login(1)
    b.run(7.0, SP)
    b.clear()
    ovp = p.setpoint(None, 53.5, 58.0, 57.0)
    b.run(0.5, ovp)
    st = b.take(p.Status)
    assert st[-1].state == p.STATE_ALARM
    assert st[-1].current_a == 0.0
    b.send(p.read_alarms(1))
    b.run(0.01)
    assert b.take(p.AlarmBits)[0].bits & 1
    b.run(0.5, SP)
    b.clear()
    b.run(0.3, SP)
    assert b.take(p.Status)[-1].state in (p.STATE_NORMAL, p.STATE_WALKIN)


def test_current_sharing_three_units():
    units = make_units(3)
    b = Bench(units=units, battery=BatteryModel(ocv=51.0, r_int=0.01, load_a=5.0))
    for i in range(3):
        b.send(p.login(i + 1, units[i].serial))
    b.run(0.02)
    sp = p.setpoint(None, 52.0, 52.0, 59.5)
    b.run(7.0, sp)
    b.clear()
    b.run(0.3, sp)
    st = {}
    for s in b.take(p.Status):
        st[s.unit_id] = s
    assert set(st) == {1, 2, 3}
    # demand (52-51)/0.01 + 5 = 105 A across 3 x 41.7 A
    cur = [st[i].current_a for i in (1, 2, 3)]
    assert max(cur) - min(cur) < 0.11
    assert abs(sum(cur) - 105.0) < 0.5
    assert all(abs(st[i].voltage_v - 52.0) < 0.02 for i in st)
    # per-unit limit of 20 A -> bus sags, units still equal
    sp = p.setpoint(20.0, 52.0, 52.0, 59.5)
    b.run(1.5, sp)
    b.clear()
    b.run(0.3, sp)
    cur = [s.current_a for s in b.take(p.Status)]
    assert all(abs(c - 20.0) < 0.11 for c in cur)


def test_unequal_units_share_in_proportion_to_limits():
    u1 = SimulatedRectifier(bytes([1] * 6), max_current_a=40.0)
    u2 = SimulatedRectifier(bytes([2] * 6), max_current_a=20.0)
    b = Bench(units=[u1, u2], battery=BatteryModel(ocv=51.0, r_int=0.01))
    b.send(p.login(1, u1.serial))
    b.send(p.login(2, u2.serial))
    b.run(0.02)
    sp = p.setpoint(None, 51.3, 51.3, 59.5)   # 30 A demand
    b.run(7.0, sp)
    assert abs(u1.output_i - 20.0) < 0.01 and abs(u2.output_i - 10.0) < 0.01


def test_fault_injection():
    u1, u2 = make_units(2)
    b = Bench(units=[u1, u2])
    b.send(p.login(1, u1.serial))
    b.send(p.login(2, u2.serial))
    b.run(0.02)
    sp = p.setpoint(None, 52.0, 52.0, 59.5)
    b.run(7.0, sp)
    u1.set_warning_bits(1 << 5)
    u2.set_alarm_bits(1 << 9)
    u1.input_vac = 180
    b.clear()
    b.run(0.3, sp)
    st = {s.unit_id: s for s in b.take(p.Status)}
    assert st[1].state == p.STATE_WARNING and st[1].input_vac == 180
    assert st[2].state == p.STATE_ALARM and st[2].current_a == 0.0
    assert 41.6 < st[1].current_a <= 41.8   # unit 1 alone, at its cap
    # silence: no frames at all from unit 2, none answered
    u1.set_warning_bits(0)
    u2.set_alarm_bits(0)
    u2.go_silent(True)
    b.clear()
    b.run(0.5, sp)
    assert {s.unit_id for s in b.take(p.Status)} == {1}
    b.send(p.read_capability(2))
    b.run(0.01)
    assert b.take(p.Capability) == []
    u2.go_silent(False)
    b.run(0.5, sp)
    assert 2 in {s.unit_id for s in b.take(p.Status)}


def test_park_keepalive_and_resume():
    u = SimulatedRectifier(SERIAL)
    b = Bench(units=[u])
    b.login(1)
    b.run(7.0, SP)
    b.clear()
    b.send(p.park(1, 45.6))
    b.run(0.02, SP)
    acks = b.take(p.ParkAck)
    assert len(acks) == 1 and acks[0].unit_id == 1 and abs(acks[0].voltage_v - 45.6) < 1e-9
    b.run(0.5, SP)
    b.clear()
    b.run(0.5, SP)
    st = b.take(p.Status)
    assert u.parked and all(s.current_a == 0.0 for s in st)
    assert {s.state for s in st} == {p.STATE_WALKIN, p.STATE_NORMAL}
    # keepalive at 3.5 s holds it
    for _ in range(3):
        b.run(3.5, SP)
        b.send(p.park(1, 45.6))
        b.run(0.01, SP)
        assert u.parked
    # stop sending: resumes ~5 s after the last park
    b.run(4.8, SP)
    assert u.parked
    b.run(0.4, SP)
    assert not u.parked
    b.clear()
    b.run(0.3, SP)
    assert b.take(p.Status)[-1].current_a > 0.0


def test_park_release_per_unit_and_broadcast():
    u = SimulatedRectifier(SERIAL)
    b = Bench(units=[u])
    b.login(1)
    b.run(7.0, SP)
    b.send(p.park(1, 45.6))
    b.run(0.02, SP)
    b.clear()
    b.send(p.release(1))
    b.run(0.02, SP)
    acks = b.take(p.ParkAck)
    assert not u.parked and len(acks) == 1 and acks[0].voltage_v == 0.0
    b.send(p.park(1, 45.6))
    b.run(0.02, SP)
    b.send(p.release(0))
    b.run(0.02, SP)
    assert not u.parked


def test_park_without_ack_and_for_other_unit():
    u = SimulatedRectifier(SERIAL, ack_park=False)
    b = Bench(units=[u])
    b.login(1)
    b.clear()
    b.send(p.park(1, 45.6))
    b.send(p.park(2, 45.6))
    b.run(0.02, SP)
    assert u.parked and b.take(p.ParkAck) == []
    u.ack_park = True
    b.send(p.park(2, 45.6))
    b.run(0.02, SP)
    assert b.take(p.ParkAck) == []


def test_battery_model_standalone():
    bat = BatteryModel(ocv=51.0, r_int=0.01, load_a=10.0, capacity_ah=100.0, soc=0.5)
    v, i = bat.solve([])
    assert i == 0.0 and abs(v - 50.9) < 1e-9
    v, i = bat.solve([(53.5, 41.7)] * 2)
    assert abs(i - 83.4) < 1e-9 and abs(v - (51.0 + 73.4 * 0.01)) < 1e-9
    v, i = bat.solve([(51.5, 41.7)] * 2)
    assert abs(v - 51.5) < 1e-9 and abs(i - 60.0) < 1e-9
    bat.integrate(3600.0)
    assert bat.soc > 0.5


def test_battery_dc_bus_with_pv_and_quattro_current():
    bat = BatteryModel(ocv=51.0, r_int=0.01, load_a=10.0, pv_a=4.0, vebus_a=-20.0,
                       capacity_ah=100.0, soc=0.5, min_soc=15.0)
    bat.solve([])
    assert abs(bat.battery_a - (4.0 - 20.0 - 10.0)) < 1e-9
    bat.solve([(53.5, 41.7)])                        # limit-bound, 26 A short of break-even
    assert abs(bat.battery_a - (41.7 - 26.0)) < 1e-9
    i = bat.inputs()
    assert abs(i.soc - 50.0) < 1e-9 and i.min_soc == 15.0
    assert i.battery_current_a == bat.battery_a and i.vebus_current_a == -20.0


def test_read_default_voltage_replies_when_logged_in():
    u = SimulatedRectifier(SERIAL, eeprom_default_v=43.5)
    b = Bench(units=[u])
    b.send(p.read_default_voltage())
    b.run(0.05)
    assert b.take(p.DefaultVoltage) == []    # not logged in: silent
    b.login(1)
    b.send(p.read_default_voltage())
    b.run(0.05)
    assert b.take(p.DefaultVoltage) == [p.DefaultVoltage(1, 43.5)]


def test_park_resumes_about_5s_after_last_keepalive_and_login_follows():
    u = SimulatedRectifier(SERIAL)
    b = Bench(units=[u])
    b.login(1)
    b.send(p.park(1, 45.6))
    b.run(4.9)
    assert u.parked
    b.run(0.2)
    assert not u.parked and u.logged_in    # still logged in until 12.8 s
    b.run(8.0)
    assert not u.logged_in


def test_zero_current_limit_is_floored_to_0_1_a():
    # Upstream never sends 0 A; the simulator models 0 as the 0.1 A floor, so
    # "no output" means about 0.1 A, not an explicit shutdown.
    from flatpack2.protocol import Frame
    u = SimulatedRectifier(SERIAL)
    b = Bench(units=[u], battery=BatteryModel(ocv=51.0, r_int=0.01))
    b.login(1)
    raw0 = Frame(0x05FF4004, bytes([0, 0]) + (5300).to_bytes(2, "little") * 2
                 + (5950).to_bytes(2, "little"))      # a raw 0.0 A limit
    b.run(7.0, raw0)
    b.clear()
    b.run(0.3, raw0)
    assert u.limit_a == 0.1
    s = b.take(p.Status)[-1]
    assert 0.0 < s.current_a <= 0.11
    b.run(0.3, p.setpoint(0.0, 53.0, 53.0, 59.5))     # the encoder floors it too
    assert u.limit_a == 0.1


def test_login_with_our_id_reassigns_a_unit_that_reported_another():
    u = SimulatedRectifier(SERIAL, unit_id=9)          # remembers address 9
    b = Bench(units=[u])
    b.run(0.05)
    assert [r.unit_id for r in b.take(p.LoginRequest)] == [9]
    b.login(2)                                         # controller logs it in at 2
    assert u.logged_in and u.unit_id == 2
    b.clear()
    b.run(0.5, SP)
    st = b.take(p.Status)
    assert st and all(s.unit_id == 2 for s in st)
    b.send(p.read_capability(2))
    b.run(0.05)
    assert len(b.take(p.Capability)) == 1


def test_default_voltage_write_then_readback_matches():
    u = SimulatedRectifier(SERIAL, eeprom_default_v=53.5)
    b = Bench(units=[u])
    b.login(1)
    b.send(p.write_default_voltage(48.0))
    b.send(p.read_default_voltage())
    b.run(0.05)
    assert b.take(p.DefaultVoltage) == [p.DefaultVoltage(1, 48.0)]


# ------------------------------------------------- command decoding

def test_decode_command_roundtrips():
    assert decode_command(p.login(3, SERIAL)) == CmdLogin(3, SERIAL)
    assert decode_command(p.setpoint(12.5, 53.5, 53.5, 59.5)) == \
        CmdSetpoint(12.5, 53.5, 53.5, 59.5)
    assert decode_command(p.setpoint(None, 52, 52, 59.5)).current_a is None
    assert decode_command(p.setpoint(0.0, 52, 52, 59.5)).current_a == 0.1   # floored
    assert decode_command(p.enumeration_prompt()) == CmdEnumerate()
    assert decode_command(p.read_capability(2)) == CmdReadCapability(2)
    assert decode_command(p.read_identity(2, 4)) == CmdReadIdentity(2, 4)
    assert decode_command(p.read_warnings(2)) == CmdReadAlarms(2, "warning")
    assert decode_command(p.read_alarms(2)) == CmdReadAlarms(2, "alarm")
    assert decode_command(p.write_default_voltage(48.0)) == CmdWriteDefaultVoltage(48.0)
    assert decode_command(p.read_default_voltage()) == CmdReadDefaultVoltage()
    assert decode_command(p.park(1, 45.6)) == CmdPark(1, 45.6)
    assert decode_command(p.release(1)) == CmdPark(1, 0.0)
    assert decode_command(p.Frame(0x05014004, bytes(8))) is None


@settings(max_examples=500, deadline=None)
@given(st.integers(min_value=0, max_value=0xFFFF), st.integers(min_value=0, max_value=0xFF),
       st.binary(max_size=8))
def test_decode_command_never_raises(fn, uu, data):
    decode_command(p.Frame(0x05000000 | (uu << 16) | fn, data))
    decode_command(p.Frame(fn << 13 | uu, data))
