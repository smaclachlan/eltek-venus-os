import os

import pytest
from flatpack2 import config
from flatpack2.schedule import SOURCE_AUTO, SOURCE_ESS, SOURCE_INTERNAL

BASE = os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2")


def load_with(tmp_path, text, require_interface=False, require_current=None):
    p = tmp_path / "config.ini"
    p.write_text(text)
    rc = require_interface if require_current is None else require_current
    return config.load(str(p), base_dir=BASE, require_interface=require_interface,
                       require_current=rc)


def load_defaults():
    return config.load(base_dir=BASE, require_interface=False, require_current=False)


def test_defaults():
    cfg = load_defaults()
    assert cfg.interface == "" and cfg.readback
    assert (cfg.limits.max_voltage_v, cfg.limits.max_current_a) == (53.5, 100.0)
    assert cfg.failsafe_v == 43.7
    assert cfg.shelf.failsafe_v == 43.7 and cfg.shelf.ovp_voltage_v == 55.5   # max + 2 V
    assert cfg.shelf.max_voltage_v == 53.5 and cfg.shelf.readback
    assert cfg.limits.park_on_zero_current is False


def test_park_on_zero_current_option(tmp_path):
    assert load_with(tmp_path, "[limits]\npark_on_zero_current = true\n"
                     ).limits.park_on_zero_current is True
    with pytest.raises(config.ConfigError, match="park_on_zero_current"):
        load_with(tmp_path, "[limits]\npark_on_zero_current = maybe\n")


def test_empty_interface_is_a_specific_error():
    with pytest.raises(config.InterfaceNotSetError, match=r"sys/class/net.*BMS-Can"):
        config.load(base_dir=BASE)


def test_user_values_merge_over_the_defaults(tmp_path):
    cfg = load_with(tmp_path, "[can]\ninterface = driver:gs_usb\n"
                              "[limits]\nmax_voltage_v = 54.0   ; ceiling\nmax_current_a = 60\n"
                              "[failsafe]\nvoltage = 52.5\nreadback = true\n",
                    require_interface=True)
    assert cfg.interface == "driver:gs_usb"
    assert (cfg.limits.max_voltage_v, cfg.limits.max_current_a) == (54.0, 60.0)
    assert cfg.shelf.ovp_voltage_v == 56.0 and cfg.shelf.failsafe_v == 52.5
    assert cfg.readback and cfg.shelf.readback


@pytest.mark.parametrize("value", ["", "off", "OFF"])
def test_failsafe_off(tmp_path, value):
    assert load_with(tmp_path, f"[failsafe]\nvoltage = {value}\n").failsafe_v == 43.7


@pytest.mark.parametrize("text, msg", [
    ("[can]\nbitrate = 125000\n", "unknown key 'bitrate'"),
    ("[shelf]\nmax_units = 4\n", "unknown section"),
    ("[window]\nno_schedule_policy = off\n", "unknown section"),
    ("[limits]\novp_voltage_v = 54.0\n", "unknown key 'ovp_voltage_v'"),
    ("[limits]\nmax_voltage_v = nan\n", "finite"),
    ("[limits]\nmax_voltage_v = 43\n", "max_voltage_v"),
    ("[limits]\nmax_voltage_v = 58\n", "max_voltage_v"),
    ("[limits]\nmax_current_a = -1\n", "max_current_a"),
    ("[limits]\nmax_current_a = lots\n", "not a number"),
    ("[failsafe]\nvoltage = 43.0\n", "voltage must be"),
    ("[failsafe]\nvoltage = 53.6\n", "voltage must be"),      # > max_voltage_v
    ("[failsafe]\nvoltage = nan\n", "voltage must be"),
    ("[failsafe]\nvoltage = high\n", "not a number"),
    ("[failsafe]\nreadback = maybe\n", "readback"),
])
def test_invalid_rejected(tmp_path, text, msg):
    with pytest.raises(config.ConfigError, match=msg):
        load_with(tmp_path, text)


def test_stub_config_parses_to_defaults(tmp_path):
    import re
    sh = open(os.path.join(BASE, "install.sh")).read()
    stub = re.search(r"<<'STUB'\n(.*?)\nSTUB\n", sh, re.S).group(1)
    assert load_with(tmp_path, stub + "\n") == load_defaults()


def test_keys_outside_a_section_are_a_clear_error(tmp_path):
    with pytest.raises(config.ConfigError) as exc:
        load_with(tmp_path, "# note\ninterface = vecan0\n")
    msg = str(exc.value)
    assert "config.ini" in msg and "line 2" in msg
    assert "[can]" in msg and "[limits]" in msg and "[failsafe]" in msg


def test_missing_explicit_file(tmp_path):
    with pytest.raises(config.ConfigError, match="not found"):
        config.load(str(tmp_path / "nope.ini"), base_dir=BASE)


def test_user_config_next_to_default_is_picked_up(tmp_path):
    (tmp_path / "config.default.ini").write_text(
        open(os.path.join(BASE, "config.default.ini")).read())
    (tmp_path / "config.ini").write_text("[can]\ninterface = can0\n"
                                         "[limits]\nmax_current_a = 60\n")
    assert config.load(base_dir=str(tmp_path)).interface == "can0"


@pytest.mark.parametrize("name", ["can0", "vcan0", "driver:gs_usb", "driver:slcan", "can-1",
                                  "a.b_c", "CAN0"])
def test_interface_names_accepted(tmp_path, name):
    cfg = load_with(tmp_path, f"[can]\ninterface = {name}\n[limits]\nmax_current_a = 60\n",
                    require_interface=True)
    assert cfg.interface == name
    assert config.replace_interface(cfg, name).interface == name


@pytest.mark.parametrize("name", ["-h", "--version", "-can0", "can 0", "can0;reboot",
                                  "can0/../x", "can0$(id)", "ca\u00f1"])
def test_interface_names_rejected(tmp_path, name):
    with pytest.raises(config.ConfigError, match="invalid CAN interface"):
        config.replace_interface(load_defaults(), name)
    with pytest.raises(config.ConfigError, match="invalid CAN interface"):
        load_with(tmp_path, f"[can]\ninterface = {name}\n")
    with pytest.raises(config.ConfigError, match="invalid CAN interface"):
        config.validate_interface(name)


def test_max_current_required_for_the_service(tmp_path):
    with pytest.raises(config.ConfigError, match="max_current_a is not set"):
        load_with(tmp_path, "[can]\ninterface = can0\n", require_interface=True)
    cfg = load_with(tmp_path, "[can]\ninterface = can0\n[limits]\nmax_current_a = 60\n",
                    require_interface=True)
    assert cfg.limits.max_current_a == 60


def test_max_current_not_required_for_simulate(tmp_path):
    # --simulate (require_interface=False) runs without site settings.
    assert load_with(tmp_path, "", require_interface=False).limits.max_current_a > 0


def test_max_current_required_even_with_interface_override(tmp_path):
    # --interface supplies the port, but the service still needs a current limit.
    with pytest.raises(config.ConfigError, match="max_current_a is not set"):
        load_with(tmp_path, "", require_interface=False, require_current=True)


def test_soc_disabled_by_default_and_opt_in(tmp_path):
    assert load_defaults().soc_enabled is False
    assert load_with(tmp_path, "[soc]\nenabled = true\n").soc_enabled is True
    assert load_with(tmp_path, "[soc]\nenabled = false\n").soc_enabled is False


def test_soc_bad_value_and_unknown_key(tmp_path):
    with pytest.raises(config.ConfigError, match="enabled"):
        load_with(tmp_path, "[soc]\nenabled = maybe\n")
    with pytest.raises(config.ConfigError, match="unknown key 'target'"):
        load_with(tmp_path, "[soc]\ntarget = 80\n")


def test_schedule_source(tmp_path):
    assert load_defaults().schedule_source is None
    for text, want in (("ess", SOURCE_ESS), ("internal", SOURCE_INTERNAL), ("auto", SOURCE_AUTO),
                       ("Internal", SOURCE_INTERNAL), ("", None)):
        cfg = load_with(tmp_path, f"[soc]\nenabled = true\nschedule_source = {text}\n")
        assert cfg.schedule_source == want, text
    for bad in ("1", "both"):
        with pytest.raises(config.ConfigError, match="schedule_source"):
            load_with(tmp_path, f"[soc]\nenabled = true\nschedule_source = {bad}\n")


def test_schedule_source_without_soc_is_an_error(tmp_path):
    for name in ("internal", "auto"):
        with pytest.raises(config.ConfigError, match="needs .* enabled = true"):
            load_with(tmp_path, f"[soc]\nschedule_source = {name}\n")
    assert load_with(tmp_path, "[soc]\nschedule_source = ess\n").soc_enabled is False


def test_output_offset(tmp_path):
    assert load_defaults().shelf.output_offset_v == 0.0
    assert load_with(tmp_path, "[limits]\noutput_offset_v = 0.14\n").shelf.output_offset_v == 0.14
    for bad in ("0.31", "-0.31", "nan", "inf", "x"):
        with pytest.raises(config.ConfigError, match="output_offset_v"):
            load_with(tmp_path, f"[limits]\noutput_offset_v = {bad}\n")
