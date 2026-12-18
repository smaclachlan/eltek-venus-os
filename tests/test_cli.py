"""flatpack2-cli.py against the simulator (no hardware, fake clock)."""
import importlib.util
import os

import pytest
from flatpack2 import protocol as p
from flatpack2.link import CommandResult
from flatpack2.shelf import SETTLE_S
from flatpack2.simulator import (
    BatteryModel,
    CmdReadDefaultVoltage,
    SimulatedShelf,
    decode_command,
    make_units,
)
from flatpack2.transport import LoopbackPair

_PATH = os.path.join(os.path.dirname(__file__), os.pardir, "dbus-eltek-flatpack2",
                     "tools", "flatpack2-cli.py")
_spec = importlib.util.spec_from_file_location("flatpack2_cli", _PATH)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


UP = lambda a: CommandResult(0, "/service/x: up (pid 1) 5 seconds", "")  # noqa: E731
DOWN = lambda a: CommandResult(0, "/service/x: down 3 seconds, normally up", "")  # noqa: E731
NO_SVSTAT = lambda a: CommandResult(127, "", "no such file")  # noqa: E731
MAX_V = 53.5


class FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


class Rig:
    def __init__(self, n=2, **unit_kwargs):
        self.pair = LoopbackPair()
        self.clock = FakeClock()
        self.units = make_units(n, **unit_kwargs)
        self.shelf = SimulatedShelf(self.pair.simulator, self.units, BatteryModel())
        self.lines = []
        self.bus = cli.Bus(self.pair.driver, clock=self.clock, sleep=self.clock.sleep,
                           pump=lambda: self.shelf.step(self.clock.now), log=self.lines.append)


@pytest.fixture
def rig():
    r = Rig()
    yield r
    r.pair.close()


def test_scan_finds_units_and_models(rig):
    entries = cli.scan(rig.bus, 3.0)
    assert [e.serial for e in entries] == sorted(u.serial for u in rig.units)
    assert all(e.unit_id == 0 and e.model is None for e in entries)  # logged out, no id yet
    text = cli.format_scan(entries)
    assert rig.units[0].serial.hex() in text


def test_scan_resolves_model_for_units_with_ids():
    r = Rig(2)
    for i, u in enumerate(r.units):
        u.unit_id = i + 1
    entries = cli.scan(r.bus, 3.0)
    assert [e.unit_id for e in entries] == [1, 2]
    assert all(e.model == "FLATPACK2 48/2000 HE" for e in entries)
    assert all(e.status is not None for e in entries)
    r.pair.close()


def test_scan_empty_bus():
    r = Rig(0)
    assert cli.scan(r.bus, 1.0) == []
    assert "No Flatpack2" in cli.format_scan([])
    r.pair.close()


def test_info_by_serial_with_login(rig):
    u = rig.units[0]
    text = cli.info(rig.bus, u.serial.hex())
    assert "FLATPACK2 48/2000 HE" in text
    assert "241115.105" in text
    assert "2019-06-12" in text
    assert "41.7 A" in text
    assert u.logged_in


def test_info_reports_alarms_by_id():
    r = Rig(1)
    r.units[0].unit_id = 3
    r.units[0].set_alarm_bits(1 << 5)
    text = cli.info(r.bus, "3")
    assert "Hi Temp" in text
    assert "unit id:     3" in text
    r.pair.close()


def test_info_unknown_target(rig):
    with pytest.raises(cli.CliError, match="no unit with serial"):
        cli.info(rig.bus, "aabbccddeeff")
    with pytest.raises(cli.CliError, match="no unit with id"):
        cli.info(rig.bus, "9")


def test_parse_target():
    assert cli.parse_target("1a:2b:3c:4d:00:01") == (bytes.fromhex("1a2b3c4d0001"), None)
    assert cli.parse_target("12") == (None, 12)
    assert cli.parse_target("0x1f") == (None, 31)
    for bad in ("0", "64", "zz", ""):
        with pytest.raises(cli.CliError):
            cli.parse_target(bad)


def test_set_default_voltage_changes_eeprom(rig):
    frame, n = cli.set_default_voltage(rig.bus, 52.0, MAX_V)
    assert n == 2
    assert frame == p.write_default_voltage(52.0)
    assert [u.eeprom_default_v for u in rig.units] == [52.0, 52.0]
    assert any("EEPROM default write" in line for line in rig.lines)
    # progress lines, in order, so a long settle wait does not look hung
    marks = ["found 2 unit(s)", "waiting ~10 s", "writing", "done"]
    idx = [next(i for i, ln in enumerate(rig.lines) if m in ln) for m in marks]
    assert idx == sorted(idx)
    # takes effect at the next logout: stop talking and let the logins expire
    for _ in range(300):
        rig.clock.sleep(0.1)
        rig.shelf.step(rig.clock.now)
    assert all(not u.logged_in and u.target_v == 52.0 for u in rig.units)


def test_set_default_voltage_refusals(rig):
    with pytest.raises(cli.CliError, match="outside"):
        cli.set_default_voltage(rig.bus, 43.0, MAX_V)
    with pytest.raises(cli.CliError, match="outside"):
        cli.set_default_voltage(rig.bus, 58.0, MAX_V)
    with pytest.raises(cli.CliError, match="max-voltage"):
        cli.set_default_voltage(rig.bus, 54.0, MAX_V)
    assert rig.pair.simulator.recv_all() == []          # nothing was sent
    assert cli.set_default_voltage(rig.bus, 54.0, 55.0)
    assert [u.eeprom_default_v for u in rig.units] == [54.0, 54.0]


def test_set_default_voltage_no_units():
    r = Rig(0)
    with pytest.raises(cli.CliError, match="no units"):
        cli.set_default_voltage(r.bus, 52.0, MAX_V, discover_s=1.0)
    r.pair.close()


def test_allocate_ids_keeps_existing():
    a, b, c = b"a" * 6, b"b" * 6, b"c" * 6
    assert cli.allocate_ids({a: 0, b: 1, c: 0}) == {a: 2, b: 1, c: 3}


def test_check_service_not_running():
    with pytest.raises(cli.CliError, match="second controller") as ei:
        cli.check_service_not_running(False, UP)
    assert ei.value.code == 2
    cli.check_service_not_running(True, UP)             # --force
    cli.check_service_not_running(False, DOWN)
    cli.check_service_not_running(False, lambda a: CommandResult(1, "", "unable to chdir"))


def test_main_refuses_while_service_up(capsys):
    assert cli.main(["--interface", "vcan0", "scan"], runner=UP) == 2
    assert "second controller" in capsys.readouterr().err


def test_main_refuses_without_confirmation_or_out_of_range(capsys):
    base = ["--interface", "vcan0", "set-default-voltage"]
    with pytest.raises(SystemExit):
        cli.main(base + ["52"], runner=DOWN)
    assert "yes-i-understand" in capsys.readouterr().err
    assert cli.main(base + ["70", "--yes-i-understand"], runner=DOWN) == 2
    assert cli.main(base + ["54", "--yes-i-understand"], runner=DOWN) == 2
    assert "max-voltage" in capsys.readouterr().err


def test_main_needs_interface(capsys, tmp_path):
    empty = tmp_path / "config.ini"
    empty.write_text("")
    assert cli.main(["--config", str(empty), "scan"], runner=DOWN) == 2
    assert "--interface" in capsys.readouterr().err


def test_sniff_formats_decoded_and_raw():
    r = Rig(1)
    r.units[0].unit_id = 1
    lines = []
    cli.sniff(r.bus, 0.5, out=lines.append)
    assert any("status id=1" in line for line in lines)
    assert any("hello serial=" in line for line in lines)
    raw = []
    r2 = Rig(1)
    cli.sniff(r2.bus, 0.2, raw=True, out=raw.append)
    assert raw and all("serial" not in line for line in raw)
    r.pair.close()
    r2.pair.close()


def test_format_frame_unknown_and_command():
    assert cli.format_frame(p.Frame(0x12345678, b"\x01"), 1.0).endswith("?")
    line = cli.format_frame(p.setpoint(10.0, 52.0, 52.0, 55.5), 0.0)
    assert "CmdSetpoint" in line


# --- park / release / read-default-voltage -------------------------------------

def test_park_holds_units_then_releases(rig):
    report = cli.park_units(rig.bus, "all", seconds=10.0)
    assert "while parked:" in report and "after release:" in report
    while_parked, after = report.split("after release:")
    assert while_parked.count("park ack: 45.6 V") == 2           # both acked, at the park voltage
    assert all(u.logged_in for u in rig.units)
    assert not any(u.parked for u in rig.units)                  # released at the end
    assert any("parking 2 unit(s)" in line for line in rig.lines)
    assert "park ack: 45.6" not in after                         # acks cleared by the release


def _sent_frames(bus):
    sent = []
    orig = bus.send
    bus.send = lambda frame: (sent.append((bus.clock(), frame)), orig(frame))[1]
    return sent


def test_park_broadcasts_floor_setpoint_every_second_alongside_park_keepalives(rig):
    sent = _sent_frames(rig.bus)
    cli.park_units(rig.bus, "all", seconds=12.0, max_voltage=MAX_V)
    t0 = next(t for t, f in sent if (f.can_id & 0xFFFF) == 0xAC02 and f.data[3:5] != b"\x00\x00")
    held = [(t - t0, f) for t, f in sent if t >= t0]
    setpoints = [t for t, f in held if f.can_id == 0x05FF4004 and t < 12.0]
    assert len(setpoints) in (12, 13)
    assert all(0.99 <= b - a <= 1.1 for a, b in zip(setpoints, setpoints[1:]))
    assert next(f for _, f in held if f.can_id == 0x05FF4004) == p.setpoint(
        p.CURRENT_MIN_A, p.VOLTAGE_MIN_V, p.VOLTAGE_MIN_V, MAX_V + cli.OVP_MARGIN_V)
    parks = [t for t, f in held if (f.can_id & 0xFFFF) == 0xAC02 and t < 12.0
             and f.data[3:5] != b"\x00\x00"]
    unit_parks = sorted(set(parks))
    assert 4 <= len(unit_parks) <= 5 and unit_parks[0] == 0
    assert all(2.9 <= b - a <= 3.2 for a, b in zip(unit_parks, unit_parks[1:]))


def test_release_keeps_floor_setpoint_going(rig):
    sent = _sent_frames(rig.bus)
    cli.release_units(rig.bus, "all", max_voltage=MAX_V)
    assert sum(1 for _, f in sent if f.can_id == 0x05FF4004) >= 3
    assert all(u.target_v == p.VOLTAGE_MIN_V for u in rig.units)


def test_park_reports_zero_current_while_parked(rig):
    # A 12 s hold outlasts the simulator's 5 s park timeout, so ~0 A at the end
    # of the hold proves the keepalives were sent. Unparked units would be
    # charging the 51 V battery from their 53.5 V factory default.
    report = cli.park_units(rig.bus, "all", seconds=12.0)
    while_parked = report.split("after release:")[0]
    assert while_parked.count(" 0.0 A") == 2, report


def test_park_selects_one_unit_by_serial_and_id(rig):
    serial = rig.units[1].serial
    report = cli.park_units(rig.bus, serial.hex(), seconds=5.0)
    assert report.split("after release:")[0].count("park ack") == 1
    assert serial.hex() in report and rig.units[0].serial.hex() not in report
    assert rig.units[1].logged_in and not rig.units[0].logged_in
    r = Rig(2)
    for i, u in enumerate(r.units):
        u.unit_id = i + 1
    report = cli.park_units(r.bus, "2", seconds=5.0)
    assert r.units[1].serial.hex() in report and r.units[0].serial.hex() not in report
    r.pair.close()


def test_park_refusals(rig):
    with pytest.raises(cli.CliError, match="seconds"):
        cli.park_units(rig.bus, "all", seconds=0)
    with pytest.raises(cli.CliError):
        cli.park_units(rig.bus, "all", seconds=5, park_voltage=10.0)
    with pytest.raises(cli.CliError, match="no unit with serial"):
        cli.park_units(rig.bus, "aabbccddeeff", seconds=5)
    with pytest.raises(cli.CliError, match="no unit with id"):
        cli.park_units(rig.bus, "9", seconds=5)
    r = Rig(0)
    with pytest.raises(cli.CliError, match="no units"):
        cli.park_units(r.bus, "all", seconds=5, discover_s=1.0)
    r.pair.close()


def test_release_unparks_units(rig):
    ids = cli.select_ids("all", cli.discover(rig.bus, 2.0))
    cli.login_all(rig.bus, ids, 1.0)
    for uid in ids.values():
        rig.bus.send(p.park(uid, 45.6))
    rig.bus.run_for(0.5)
    assert all(u.parked for u in rig.units)
    text = cli.release_units(rig.bus, "all")
    assert "after release:" in text and "releasing 2 unit(s)" in "\n".join(rig.lines)
    assert not any(u.parked for u in rig.units)


def test_read_default_voltage_reports_replies(rig):
    rig.units[0].eeprom_default_v = 52.0
    rig.units[1].eeprom_default_v = 43.5
    text = cli.read_default_voltage(rig.bus)
    assert "52.00 V" in text and "43.50 V" in text and "EXPERIMENTAL" not in text


def test_read_default_voltage_no_reply():
    r = Rig(1)
    orig = r.units[0].handle

    def deaf(cmd, now):
        if isinstance(cmd, CmdReadDefaultVoltage):
            return []
        return orig(cmd, now)
    r.units[0].handle = deaf
    assert cli.read_default_voltage(r.bus) == "no reply: readback not supported by this firmware"
    r.pair.close()


def test_main_new_commands_refuse_while_service_up(capsys):
    for argv in (["park", "all"], ["release", "all"], ["read-default-voltage"]):
        assert cli.main(["--interface", "vcan0"] + argv, runner=UP) == 2
        assert "second controller" in capsys.readouterr().err


def test_main_park_argument_checks(capsys):
    base = ["--interface", "vcan0"]
    assert cli.main(base + ["park", "all", "--seconds", "0"], runner=DOWN) == 2
    assert cli.main(base + ["park", "all", "--park-voltage", "10"], runner=DOWN) == 2
    assert cli.main(base + ["park", "zz"], runner=DOWN) == 2
    assert cli.main(base + ["release", "99"], runner=DOWN) == 2
    err = capsys.readouterr().err
    assert "--seconds" in err and "--park-voltage" in err and "cannot parse" in err


def _store(tmp_path):
    from flatpack2.store import UnitStore
    return UnitStore(str(tmp_path / "units.json"))


def test_set_default_voltage_records_write_in_driver_store(rig, tmp_path):
    cli.set_default_voltage(rig.bus, 51.5, MAX_V, _store(tmp_path))
    again = _store(tmp_path)
    assert [again.get_failsafe(u.serial) for u in rig.units] == [51.5, 51.5]
    assert again.lifetime_writes == 1


def test_set_default_voltage_readback_skips_the_write_when_already_held(rig, tmp_path):
    for u in rig.units:
        u.eeprom_default_v = 51.5
    frame, n = cli.set_default_voltage(rig.bus, 51.5, MAX_V, _store(tmp_path), readback=True)
    assert frame is None and n == 2
    assert not any("EEPROM default write" in line for line in rig.lines)
    again = _store(tmp_path)
    assert again.lifetime_writes == 0 and again.get_failsafe(rig.units[0].serial) == 51.5
    frame, _ = cli.set_default_voltage(rig.bus, 50.0, MAX_V, readback=True)
    assert frame is not None and all(u.eeprom_default_v == 50.0 for u in rig.units)


def test_nothing_recorded_when_the_write_is_not_sent(rig, tmp_path):
    send = rig.pair.driver.send
    rig.pair.driver.send = lambda f: f != p.write_default_voltage(52.0) and send(f)
    with pytest.raises(cli.CliError, match="not sent"):
        cli.set_default_voltage(rig.bus, 52.0, MAX_V, _store(tmp_path))
    assert _store(tmp_path).lifetime_writes == 0


def test_store_write_failure_does_not_fail_command(rig, tmp_path):
    from flatpack2.store import UnitStore
    blocker = tmp_path / "file"
    blocker.write_text("")
    store = UnitStore(str(blocker / "units.json"))        # parent is a file: unwritable
    frame, n = cli.set_default_voltage(rig.bus, 52.0, MAX_V, store)
    assert n == 2 and any("could not be saved" in line for line in rig.lines)


# --- fail closed, config ceiling, strict write ------

def test_svstat_missing_fails_closed(capsys):
    with pytest.raises(cli.CliError, match="svstat") as ei:
        cli.check_service_not_running(False, NO_SVSTAT)
    assert ei.value.code == 2
    cli.check_service_not_running(True, NO_SVSTAT)          # --force
    assert cli.main(["--interface", "vcan0", "scan"], runner=NO_SVSTAT) == 2
    assert "svstat" in capsys.readouterr().err


def _main_stops_at_transport(monkeypatch):
    def stop(spec, configure_link):
        raise cli.CliError("reached transport", 7)
    monkeypatch.setattr(cli, "open_transport", stop)


def test_sniff_does_not_need_svstat(monkeypatch):
    _main_stops_at_transport(monkeypatch)
    assert cli.main(["--interface", "vcan0", "sniff"], runner=NO_SVSTAT) == 7


def test_main_uses_config_ceiling_unless_explicit(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.ini"
    cfg.write_text("[limits]\nmax_voltage_v = 52.5\n")
    _main_stops_at_transport(monkeypatch)
    base = ["--config", str(cfg), "--interface", "vcan0", "set-default-voltage"]

    def run(volts, *extra):
        return cli.main(base + [str(volts), "--yes-i-understand", *extra], runner=DOWN)
    assert run(53.0) == 2                                       # above config
    assert "max_voltage_v" in capsys.readouterr().err
    assert run(52.5) == 7                                       # at config
    assert run(54.0, "--max-voltage", "55") == 7
    assert run(57.0, "--max-voltage", "57.7") == 2
    assert run(57.7, "--max-voltage", "57.7") == 2
    assert run(43.5) == 2                                       # below the 43.7 floor
    assert run(43.7) == 7


def test_config_errors_are_reported(tmp_path, capsys):
    cfg = tmp_path / "config.ini"
    cfg.write_text("[limits]\nmax_voltage_v = high\n")
    assert cli.main(["--config", str(cfg), "--interface", "vcan0", "scan"], runner=DOWN) == 2
    assert "max_voltage_v" in capsys.readouterr().err


def test_validate_default_voltage_range():
    cli.validate_default_voltage(43.7, 53.5)
    with pytest.raises(cli.CliError, match="outside"):
        cli.validate_default_voltage(43.69, 53.5)
    cli.validate_default_voltage(57.6, 57.6)
    with pytest.raises(cli.CliError):
        cli.validate_default_voltage(57.6, 58.0)


def test_main_rejects_bad_interface(capsys, monkeypatch):
    _main_stops_at_transport(monkeypatch)
    assert cli.main(["--interface=--help-me", "scan"], runner=DOWN) == 2
    assert cli.main(["--interface", "can0;x", "scan"], runner=DOWN) == 2
    assert "invalid CAN interface" in capsys.readouterr().err
    assert cli.main(["--interface", "driver:gs_usb", "scan"], runner=DOWN) == 7


def test_write_waits_for_ten_seconds_of_logins(rig):
    t0 = rig.clock.now
    sent = []
    orig = rig.bus.send
    rig.bus.send = lambda f: (sent.append(f), orig(f))[1]
    cli.set_default_voltage(rig.bus, 52.0, MAX_V)
    write = p.write_default_voltage(52.0)
    idx = sent.index(write)
    logins = [f for f in sent[:idx] if decode_command(f) is not None
              and type(decode_command(f)).__name__ == "CmdLogin"]
    # >= 3 refresh rounds for each of the two units before the write
    assert len(logins) >= 3 * 2
    assert rig.clock.now - t0 >= SETTLE_S


def test_write_refused_when_unit_drops_out_during_login_phase():
    r = Rig(2)
    victim = r.units[1]
    pump = r.bus.pump
    state = {"t0": None}

    def pump_and_drop():
        pump()
        if state["t0"] is None and victim.logged_in:
            state["t0"] = r.clock.now
        if state["t0"] is not None and r.clock.now - state["t0"] > 4.0:
            victim.go_silent()
    r.bus.pump = pump_and_drop
    with pytest.raises(cli.CliError, match="no longer online"):
        cli.set_default_voltage(r.bus, 52.0, MAX_V)
    assert [u.eeprom_default_v for u in r.units] != [52.0, 52.0]
    assert not any("EEPROM default write" in line for line in r.lines)
    r.pair.close()


def test_precondition_status_must_follow_our_login(rig):
    ids = cli.allocate_ids(cli.discover(rig.bus, 2.0))
    # a status seen before the login phase must not count
    rig.bus.obs.status[99] = object()
    cli.verify_write_preconditions(rig.bus, ids)
    assert 99 not in rig.bus.obs.status


# --- bench setpoint --------------------------------------------------------

def test_setpoint_drives_units_with_split_current(rig):
    cli.bench_setpoint(rig.bus, 50.0, 10.0, MAX_V, seconds=5, discover_s=1.0)
    assert [u.target_v for u in rig.units] == [50.0, 50.0]
    assert [u.limit_a for u in rig.units] == [5.0, 5.0]       # 10 A total over 2 units
    assert all(u.ovp_v == 55.5 for u in rig.units)             # ceiling 53.5 + 2
    status_lines = [ln for ln in rig.lines if ln.startswith("t=")]
    assert len(status_lines) == 5 and "id 1 " in status_lines[-1] and " V " in status_lines[-1]


def test_setpoint_current_floor_and_custom_ovp(rig):
    cli.bench_setpoint(rig.bus, 50.0, 0.0, MAX_V, ovp=54.0, seconds=2, discover_s=1.0)
    assert [u.limit_a for u in rig.units] == [p.CURRENT_MIN_A] * 2
    assert rig.units[0].ovp_v == 54.0


def test_setpoint_keeps_logins_and_stops_after_seconds(rig):
    cli.bench_setpoint(rig.bus, 50.0, 4.0, MAX_V, seconds=30, discover_s=1.0)
    assert all(u.logged_in for u in rig.units)                 # refreshed across 30 s
    assert rig.lines[-1] == cli.REVERT_NOTE
    assert 30 <= len([ln for ln in rig.lines if ln.startswith("t=")]) <= 31
    for _ in range(200):                                       # then stop sending: revert
        rig.clock.sleep(0.1)
        rig.shelf.step(rig.clock.now)
    assert all(not u.logged_in and u.target_v == u.eeprom_default_v for u in rig.units)


def test_setpoint_ctrl_c_stops_cleanly(rig):
    calls = []

    def pump():
        rig.shelf.step(rig.clock.now)
        calls.append(1)
        if rig.clock.now > 110:
            raise KeyboardInterrupt
    rig.bus.pump = pump
    cli.bench_setpoint(rig.bus, 50.0, 4.0, MAX_V, discover_s=1.0)
    assert rig.lines[-1] == cli.REVERT_NOTE


@pytest.mark.parametrize("volts,amps,ovp,seconds", [
    (43.5, 5, None, None), (54.0, 5, None, None), (57.7, 5, None, None),
    (50.0, -1, None, None), (50.0, 101, None, None), (50.0, 5, 50.5, None),
    (50.0, 5, None, 0)])
def test_setpoint_refuses_out_of_range(rig, volts, amps, ovp, seconds):
    with pytest.raises(cli.CliError):
        cli.bench_setpoint(rig.bus, volts, amps, MAX_V, ovp=ovp, seconds=seconds)
    assert rig.pair.simulator.recv_all() == []                  # nothing was sent


def test_setpoint_allow_low_permits_43_5(rig):
    cli.bench_setpoint(rig.bus, 43.5, 4.0, MAX_V, seconds=2, floor_v=p.VOLTAGE_ABS_MIN_V,
                       discover_s=1.0)
    assert [u.target_v for u in rig.units] == [43.5, 43.5]


def test_set_default_voltage_allow_low(rig):
    with pytest.raises(cli.CliError, match="outside"):
        cli.set_default_voltage(rig.bus, 43.5, MAX_V)
    cli.set_default_voltage(rig.bus, 43.5, MAX_V, floor_v=p.VOLTAGE_ABS_MIN_V)
    assert [u.eeprom_default_v for u in rig.units] == [43.5, 43.5]


def test_main_setpoint_checks_and_allow_low(tmp_path, monkeypatch, capsys):
    cfg = tmp_path / "config.ini"
    cfg.write_text("[limits]\nmax_voltage_v = 52.5\nmax_current_a = 20\n")
    _main_stops_at_transport(monkeypatch)
    base = ["--config", str(cfg), "--interface", "vcan0", "setpoint"]

    def run(*a, runner=DOWN):
        return cli.main(base + list(a), runner=runner)
    assert run("--voltage", "50", "--current", "10") == 7
    assert run("--voltage", "53", "--current", "10") == 2       # above config ceiling
    assert run("--voltage", "53", "--current", "10", "--max-voltage", "54") == 7
    assert run("--voltage", "50", "--current", "21") == 2       # above max_current_a
    assert run("--voltage", "43.5", "--current", "10") == 2
    assert run("--voltage", "43.5", "--current", "10", "--allow-43.5") == 7
    assert run("--voltage", "50", "--current", "10", runner=UP) == 2
    assert "second controller" in capsys.readouterr().err
    set_default = ["--config", str(cfg), "--interface", "vcan0", "set-default-voltage",
                   "--yes-i-understand", "43.5"]
    assert cli.main(set_default, runner=DOWN) == 2
    assert cli.main(set_default + ["--allow-43.5"], runner=DOWN) == 7
