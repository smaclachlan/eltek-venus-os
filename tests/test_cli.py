"""flatpack2-cli.py against the simulator (no hardware, fake clock)."""
import importlib.util
import os

import pytest
from flatpack2 import protocol as p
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
    text = cli.info(rig.bus, u.serial.hex(), login=True)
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


def test_info_logged_out_unit_needs_login(rig):
    with pytest.raises(cli.CliError, match="--login"):
        cli.info(rig.bus, rig.units[0].serial.hex())


def test_info_unknown_target(rig):
    with pytest.raises(cli.CliError, match="no unit with serial"):
        cli.info(rig.bus, "aabbccddeeff", login=True)
    with pytest.raises(cli.CliError, match="no unit with id"):
        cli.info(rig.bus, "9", login=True)


def test_parse_target():
    assert cli.parse_target("1a:2b:3c:4d:00:01") == (bytes.fromhex("1a2b3c4d0001"), None)
    assert cli.parse_target("12") == (None, 12)
    assert cli.parse_target("0x1f") == (None, 31)
    for bad in ("0", "64", "zz", ""):
        with pytest.raises(cli.CliError):
            cli.parse_target(bad)


def test_set_default_voltage_changes_eeprom(rig):
    frame, n = cli.set_default_voltage(rig.bus, 52.0, confirmed=True)
    assert n == 2
    assert frame == p.write_default_voltage(52.0)
    assert [u.eeprom_default_v for u in rig.units] == [52.0, 52.0]
    assert any("EEPROM default write" in line for line in rig.lines)
    # takes effect at the next logout: stop talking and let the logins expire
    for _ in range(300):
        rig.clock.sleep(0.1)
        rig.shelf.step(rig.clock.now)
    assert all(not u.logged_in and u.target_v == 52.0 for u in rig.units)


def test_set_default_voltage_refusals(rig):
    with pytest.raises(cli.CliError, match="yes-i-understand"):
        cli.set_default_voltage(rig.bus, 52.0, confirmed=False)
    with pytest.raises(cli.CliError, match="outside"):
        cli.set_default_voltage(rig.bus, 43.0, confirmed=True)
    with pytest.raises(cli.CliError, match="outside"):
        cli.set_default_voltage(rig.bus, 58.0, confirmed=True)
    with pytest.raises(cli.CliError, match="max-voltage"):
        cli.set_default_voltage(rig.bus, 54.0, confirmed=True)
    assert cli.set_default_voltage(rig.bus, 54.0, max_voltage=55.0, confirmed=True)
    assert [u.eeprom_default_v for u in rig.units] == [54.0, 54.0]


def test_set_default_voltage_refusal_sends_nothing(rig):
    with pytest.raises(cli.CliError):
        cli.set_default_voltage(rig.bus, 60.0, confirmed=True)
    assert rig.pair.simulator.recv_all() == []


def test_set_default_voltage_no_units():
    r = Rig(0)
    with pytest.raises(cli.CliError, match="no units"):
        cli.set_default_voltage(r.bus, 52.0, confirmed=True, discover_s=1.0)
    r.pair.close()


def test_allocate_ids_keeps_existing():
    a, b, c = b"a" * 6, b"b" * 6, b"c" * 6
    assert cli.allocate_ids({a: 0, b: 1, c: 0}) == {a: 2, b: 1, c: 3}


def test_service_is_up_parsing():
    up = "/service/x: up (pid 123) 45 seconds"
    down = "/service/x: down 3 seconds, normally up"
    assert cli.service_is_up(lambda a: up)
    assert not cli.service_is_up(lambda a: down)
    assert not cli.service_is_up(lambda a: "")
    assert not cli.service_is_up(lambda a: None)
    with pytest.raises(cli.CliError, match="second controller") as ei:
        cli.check_service_not_running(False, lambda a: up)
    assert ei.value.code == 2
    cli.check_service_not_running(True, lambda a: up)   # --force
    cli.check_service_not_running(False, lambda a: down)


def test_main_refuses_while_service_up(capsys):
    up = lambda a: "/service/dbus-eltek-flatpack2: up (pid 1) 5 seconds"  # noqa: E731
    assert cli.main(["--interface", "vcan0", "scan"], runner=up) == 2
    assert "second controller" in capsys.readouterr().err


def test_main_refuses_without_confirmation_or_out_of_range(capsys):
    down = lambda a: ""  # noqa: E731
    base = ["--interface", "vcan0", "set-default-voltage"]
    assert cli.main(base + ["52"], runner=down) == 2
    assert cli.main(base + ["70", "--yes-i-understand"], runner=down) == 2
    assert cli.main(base + ["54", "--yes-i-understand"], runner=down) == 2
    err = capsys.readouterr().err
    assert "yes-i-understand" in err and "max-voltage" in err


def test_main_needs_interface(capsys, monkeypatch):
    monkeypatch.setattr(cli, "_config_defaults", lambda: {})
    assert cli.main(["scan"], runner=lambda a: "") == 2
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
    assert "52.00 V" in text and "43.50 V" in text and "EXPERIMENTAL" in text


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
    up = lambda a: "/service/dbus-eltek-flatpack2: up (pid 1) 5 seconds"  # noqa: E731
    for argv in (["park", "all"], ["release", "all"], ["read-default-voltage"]):
        assert cli.main(["--interface", "vcan0"] + argv, runner=up) == 2
        assert "second controller" in capsys.readouterr().err


def test_main_park_argument_checks(capsys):
    down = lambda a: ""  # noqa: E731
    base = ["--interface", "vcan0"]
    assert cli.main(base + ["park", "all", "--seconds", "0"], runner=down) == 2
    assert cli.main(base + ["park", "all", "--park-voltage", "10"], runner=down) == 2
    assert cli.main(base + ["park", "zz"], runner=down) == 2
    assert cli.main(base + ["release", "99"], runner=down) == 2
    err = capsys.readouterr().err
    assert "--seconds" in err and "--park-voltage" in err and "cannot parse" in err


def test_set_default_voltage_records_write_in_driver_store(rig, tmp_path):
    from flatpack2.store import UnitStore
    store_path = str(tmp_path / "units.json")
    store = UnitStore(store_path)
    for i, u in enumerate(rig.units, start=1):
        store.set(u.serial, i)
    cli.set_default_voltage(rig.bus, 51.5, confirmed=True, units_file=store_path)
    again = UnitStore(store_path)
    assert [again.get_failsafe(u.serial) for u in rig.units] == [51.5, 51.5]
    assert again.lifetime_writes == 1


def test_set_default_voltage_readback_skips_the_write_when_already_held(rig, tmp_path):
    from flatpack2.store import UnitStore
    store_path = str(tmp_path / "units.json")
    for u in rig.units:
        u.eeprom_default_v = 51.5
    frame, n = cli.set_default_voltage(rig.bus, 51.5, confirmed=True, readback=True,
                                       units_file=store_path)
    assert frame is None and n == 2
    assert not any("EEPROM default write" in line for line in rig.lines)
    assert UnitStore(store_path).lifetime_writes == 0
    frame, _ = cli.set_default_voltage(rig.bus, 50.0, confirmed=True, readback=True)
    assert frame is not None and all(u.eeprom_default_v == 50.0 for u in rig.units)


def test_store_write_failure_does_not_fail_command(rig, tmp_path):
    bad = str(tmp_path / "missing-dir" / "units.json")
    frame, n = cli.set_default_voltage(rig.bus, 52.0, confirmed=True, units_file=bad)
    assert n == 2


# --- review findings (section 9): fail closed, config ceiling, strict write ------

def test_svstat_missing_fails_closed(capsys):
    missing = lambda a: None  # noqa: E731
    with pytest.raises(cli.CliError, match="svstat") as ei:
        cli.check_service_not_running(False, missing)
    assert ei.value.code == 2
    cli.check_service_not_running(True, missing)            # --force
    assert cli.main(["--interface", "vcan0", "scan"], runner=missing) == 2
    assert "svstat" in capsys.readouterr().err


def test_sniff_does_not_need_svstat(monkeypatch):
    monkeypatch.setattr(cli, "open_transport", lambda a: (_ for _ in ()).throw(
        cli.CliError("stop")))
    assert cli.main(["--interface", "vcan0", "sniff"], runner=lambda a: None) == 1


def test_default_runner_returns_none_when_command_cannot_run(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("svstat")
    monkeypatch.setattr(cli.subprocess, "run", boom)
    assert cli.default_runner(["svstat", "x"]) is None


def _fake_root(tmp_path, monkeypatch, default="", local=None):
    (tmp_path / "config.default.ini").write_text(default)
    if local is not None:
        (tmp_path / "config.ini").write_text(local)
    monkeypatch.setattr(cli, "_ROOT", str(tmp_path))


def test_config_max_voltage_layering(tmp_path, monkeypatch):
    _fake_root(tmp_path, monkeypatch, "[limits]\nmax_voltage_v = 53.5\n")
    assert cli._config_max_voltage() == 53.5
    (tmp_path / "config.ini").write_text("[limits]\nmax_voltage_v = 52.0 ; my bank\n")
    assert cli._config_max_voltage() == 52.0
    _fake_root(tmp_path, monkeypatch, "")
    (tmp_path / "config.ini").unlink()
    assert cli._config_max_voltage() == cli.DEFAULT_MAX_VOLTAGE
    (tmp_path / "config.ini").write_text("[limits]\nmax_voltage_v = high\n")
    with pytest.raises(cli.CliError, match="max_voltage_v"):
        cli._config_max_voltage()


def _main_stops_at_transport(monkeypatch):
    def stop(args):
        raise cli.CliError("reached transport", 7)
    monkeypatch.setattr(cli, "open_transport", stop)


def test_main_uses_config_ceiling_unless_explicit(tmp_path, monkeypatch, capsys):
    _fake_root(tmp_path, monkeypatch, "[limits]\nmax_voltage_v = 53.5\n", "[limits]\nmax_voltage_v = 52.5\n")
    _main_stops_at_transport(monkeypatch)
    base = ["--interface", "vcan0", "set-default-voltage", "--yes-i-understand"]
    down = lambda a: ""  # noqa: E731
    assert cli.main(base[:3] + ["53.0"] + base[3:], runner=down) == 2          # above config
    assert "max_voltage_v" in capsys.readouterr().err
    assert cli.main(base[:3] + ["52.5"] + base[3:], runner=down) == 7          # at config
    assert cli.main(base[:3] + ["54.0"] + base[3:] + ["--max-voltage", "55"], runner=down) == 7
    assert cli.main(base[:3] + ["57.0"] + base[3:] + ["--max-voltage", "57.7"], runner=down) == 2
    assert cli.main(base[:3] + ["57.7"] + base[3:] + ["--max-voltage", "57.7"], runner=down) == 2
    assert cli.main(base[:3] + ["43.5"] + base[3:], runner=down) == 2          # below the 43.7 floor
    assert cli.main(base[:3] + ["43.7"] + base[3:], runner=down) == 7


def test_lowest_voltage_is_43_7():
    cli.validate_default_voltage(43.7, 53.5)
    with pytest.raises(cli.CliError, match="outside"):
        cli.validate_default_voltage(43.69, 53.5)
    cli.validate_default_voltage(57.6, 57.6)
    with pytest.raises(cli.CliError):
        cli.validate_default_voltage(57.6, 58.0)


@pytest.mark.parametrize("name", ["can0", "can1", "vcan0", "driver:gs_usb", "slcan0.1", "a_b-c"])
def test_validate_interface_accepts(name):
    assert cli.validate_interface(name) == name


@pytest.mark.parametrize("name", ["", "-h", "--version", "can0; reboot", "can 0", "can0\n",
                                  "$(id)", "can0/../x", "driver:gs usb", "a|b"])
def test_validate_interface_rejects(name):
    with pytest.raises(cli.CliError) as ei:
        cli.validate_interface(name)
    assert ei.value.code == 2


def test_main_rejects_bad_interface(capsys, monkeypatch):
    _main_stops_at_transport(monkeypatch)
    assert cli.main(["--interface=--help-me", "scan"], runner=lambda a: "") == 2
    assert cli.main(["--interface", "can0;x", "scan"], runner=lambda a: "") == 2
    assert "invalid interface" in capsys.readouterr().err
    assert cli.main(["--interface", "driver:gs_usb", "scan"], runner=lambda a: "") == 7


def test_main_validates_interface_from_config(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_config_defaults", lambda: {"interface": "-bad"})
    assert cli.main(["scan"], runner=lambda a: "") == 2
    assert "invalid interface" in capsys.readouterr().err


def test_write_waits_for_ten_seconds_of_logins(rig):
    t0 = rig.clock.now
    sent = []
    orig = rig.bus.send
    rig.bus.send = lambda f: (sent.append(f), orig(f))[1]
    cli.set_default_voltage(rig.bus, 52.0, confirmed=True)
    write = p.write_default_voltage(52.0)
    idx = sent.index(write)
    logins = [f for f in sent[:idx] if decode_command(f) is not None
              and type(decode_command(f)).__name__ == "CmdLogin"]
    # >= 3 refresh rounds for each of the two units before the write
    assert len(logins) >= 3 * 2
    assert rig.clock.now - t0 >= cli.MIN_LOGGED_IN_S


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
        cli.set_default_voltage(r.bus, 52.0, confirmed=True)
    assert [u.eeprom_default_v for u in r.units] != [52.0, 52.0]
    assert not any("EEPROM default write" in line for line in r.lines)
    r.pair.close()


def test_precondition_status_must_follow_our_login(rig):
    ids = cli.allocate_ids(cli.discover(rig.bus, 2.0))
    # a status seen before the login phase must not count
    rig.bus.obs.status[99] = object()
    cli.verify_write_preconditions(rig.bus, ids)
    assert 99 not in rig.bus.obs.status
