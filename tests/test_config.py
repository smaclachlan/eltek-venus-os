import os

import pytest
from flatpack2 import config
from flatpack2.control import Limits

BASE = os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2")


def load_with(tmp_path, text):
    p = tmp_path / "config.ini"
    p.write_text(text)
    return config.load(str(p), base_dir=BASE)


def test_defaults_load_and_validate():
    cfg = config.load(base_dir=BASE)
    assert cfg.can.interface == "can1" and cfg.can.bitrate == 125000
    assert cfg.can.configure_link is True and cfg.can.restart_ms == 100
    assert cfg.max_units == 4
    assert cfg.shelf.default_voltage_v == 52.0
    assert cfg.limits == Limits()
    assert cfg.shelf.max_voltage_v == cfg.limits.max_voltage_v
    assert cfg.shelf.ovp_voltage_v == cfg.limits.ovp_voltage_v


def test_override_merges(tmp_path):
    cfg = load_with(tmp_path, "[can]\ninterface = driver:gs_usb\n"
                              "[limits]\nmax_voltage_v = 54.0\novp_voltage_v = 56.0\n"
                              "standalone_allowed = true\n[timing]\nstale_s = 5\n"
                              "[shelf]\nmax_units = 6\n")
    assert cfg.can.interface == "driver:gs_usb" and cfg.can.bitrate == 125000
    assert cfg.limits.max_voltage_v == 54.0 and cfg.limits.standalone_allowed is True
    assert cfg.shelf.stale_s == 5.0 and cfg.shelf.max_voltage_v == 54.0
    assert cfg.max_units == 6


def test_empty_default_voltage_disables(tmp_path):
    cfg = load_with(tmp_path, "[shelf]\ndefault_voltage =\n")
    assert cfg.shelf.default_voltage_v is None


@pytest.mark.parametrize("text, msg", [
    ("[can]\nbogus = 1\n", "unknown key 'bogus'"),
    ("[nope]\nx = 1\n", "unknown section"),
    ("[limits]\novp_voltage_v = 54.0\n", "ovp_voltage_v"),
    ("[limits]\nmax_voltage_v = nan\novp_voltage_v = 60\n", "finite"),
    ("[limits]\nfallback_voltage_v = 60\n", "fallback_voltage_v"),
    ("[shelf]\nmax_units = 0\n", "max_units"),
    ("[shelf]\nmax_units = 17\n", "max_units"),
    ("[shelf]\ndefault_voltage = 60\n", "default_voltage"),
    ("[shelf]\ndefault_voltage = 54.0\n", "default_voltage"),   # > max_voltage_v 53.5
    ("[can]\nbitrate = fast\n", "bitrate"),
    ("[can]\nconfigure_link = maybe\n", "configure_link"),
    ("[timing]\nstale_s = 0\n", "stale_s"),
])
def test_invalid_rejected(tmp_path, text, msg):
    with pytest.raises(config.ConfigError, match=msg):
        load_with(tmp_path, text)


def test_missing_explicit_file(tmp_path):
    with pytest.raises(config.ConfigError, match="not found"):
        config.load(str(tmp_path / "nope.ini"), base_dir=BASE)


def test_user_config_next_to_default_is_picked_up(tmp_path):
    (tmp_path / "config.default.ini").write_text(
        open(os.path.join(BASE, "config.default.ini")).read())
    (tmp_path / "config.ini").write_text("[can]\ninterface = can0\n")
    assert config.load(base_dir=str(tmp_path)).can.interface == "can0"


def test_replace_interface():
    cfg = config.replace_interface(config.load(base_dir=BASE), "vcan0")
    assert cfg.can.interface == "vcan0"
