import os

import pytest
from flatpack2 import config
from flatpack2.control import Limits

BASE = os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2")


def load_with(tmp_path, text, require_interface=False):
    p = tmp_path / "config.ini"
    p.write_text(text)
    return config.load(str(p), base_dir=BASE, require_interface=require_interface)


def load_defaults():
    return config.load(base_dir=BASE, require_interface=False)


def test_defaults_load_and_validate():
    cfg = load_defaults()
    assert cfg.can.interface == "" and cfg.can.bitrate == 125000
    assert cfg.can.configure_link is True and cfg.can.restart_ms == 100
    assert cfg.max_units == 4
    assert cfg.shelf.default_voltage_v == 43.7     # fail-safe off
    assert cfg.limits == Limits()
    assert cfg.shelf.max_voltage_v == cfg.limits.max_voltage_v
    assert cfg.shelf.ovp_voltage_v == cfg.limits.ovp_voltage_v


def test_empty_interface_is_a_specific_error():
    with pytest.raises(config.InterfaceNotSetError, match=r"\[can\] interface is not set"):
        config.load(base_dir=BASE)
    # The message points at the discovery commands and the BMS warning.
    with pytest.raises(config.ConfigError, match="canbus_ports.*BMS-Can"):
        config.load(base_dir=BASE)


def test_interface_set_in_config_ini_loads(tmp_path):
    cfg = load_with(tmp_path, "[can]\ninterface = can2\n", require_interface=True)
    assert cfg.can.interface == "can2"


def test_other_errors_are_not_interface_not_set(tmp_path):
    with pytest.raises(config.ConfigError) as ei:
        load_with(tmp_path, "[can]\ninterface = can1\nbitrate = 0\n", require_interface=True)
    assert not isinstance(ei.value, config.InterfaceNotSetError)


def test_force_reconfigure_option(tmp_path):
    assert load_defaults().can.force_reconfigure is False
    cfg = load_with(tmp_path, "[can]\nforce_reconfigure = true\n")
    assert cfg.can.force_reconfigure is True


def test_window_defaults():
    cfg = load_defaults()
    w = cfg.window
    assert w.no_schedule_policy == "off" and not hasattr(w, "respect_ess_soc_target")
    assert not hasattr(w, "eeprom_swap") and not hasattr(w, "off_default_voltage_v")
    assert cfg.shelf.park_voltage_v == 45.6
    assert cfg.shelf.eeprom_lifetime_cap == 100
    assert cfg.shelf.park_keepalive_s == 3.5 and cfg.shelf.release_repeats == 3


def test_window_overrides(tmp_path):
    cfg = load_with(tmp_path, "[window]\nno_schedule_policy = on\n"
                              "[shelf]\npark_voltage_v = 46\n"
                              "eeprom_lifetime_cap = 20\n"
                              "[timing]\npark_keepalive_s = 2.5\nrelease_repeats = 2\n")
    assert cfg.window.no_schedule_policy == "on"
    assert cfg.shelf.eeprom_lifetime_cap == 20
    assert cfg.shelf.park_voltage_v == 46.0
    assert cfg.shelf.park_keepalive_s == 2.5 and cfg.shelf.release_repeats == 2


def test_respect_ess_soc_target_is_deprecated_and_ignored(tmp_path, caplog):
    cfg = load_with(tmp_path, "[window]\nrespect_ess_soc_target = true\n")
    assert not hasattr(cfg.window, "respect_ess_soc_target")
    assert "respect_ess_soc_target is DEPRECATED" in caplog.text


def test_override_merges(tmp_path):
    cfg = load_with(tmp_path, "[can]\ninterface = driver:gs_usb\n"
                              "[limits]\nmax_voltage_v = 54.0\novp_voltage_v = 56.0\n"
                              "standalone_allowed = true\n[timing]\nstale_s = 5\n"
                              "[shelf]\nmax_units = 6\n")
    assert cfg.can.interface == "driver:gs_usb" and cfg.can.bitrate == 125000
    assert cfg.limits.max_voltage_v == 54.0 and cfg.limits.standalone_allowed is True
    assert cfg.shelf.stale_s == 5.0 and cfg.shelf.max_voltage_v == 54.0
    assert cfg.max_units == 6


def test_failsafe_defaults():
    cfg = load_defaults()
    assert cfg.failsafe == config.FailsafeConfig("off", 52.0, False, True)
    assert cfg.failsafe_voltage == 43.7 and cfg.shelf.default_voltage_v == 43.7


def test_failsafe_charge_mode(tmp_path):
    cfg = load_with(tmp_path, "[failsafe]\nmode = charge\ncharge_voltage = 52.5\n")
    assert cfg.failsafe.mode == "charge" and cfg.failsafe_voltage == 52.5
    assert cfg.shelf.default_voltage_v == 52.5


def test_failsafe_off_ignores_charge_voltage(tmp_path):
    cfg = load_with(tmp_path, "[failsafe]\nmode = off\ncharge_voltage = 50\n")
    assert cfg.failsafe_voltage == 43.7


def test_legacy_default_voltage_maps_to_charge(tmp_path, caplog):
    cfg = load_with(tmp_path, "[shelf]\ndefault_voltage = 51.5\n")
    assert cfg.failsafe.mode == "charge" and cfg.failsafe_voltage == 51.5
    assert "deprecated" in caplog.text


def test_failsafe_wins_over_legacy(tmp_path, caplog):
    cfg = load_with(tmp_path, "[shelf]\ndefault_voltage = 51.5\n"
                              "[failsafe]\nmode = off\n")
    assert cfg.failsafe.mode == "off" and cfg.failsafe_voltage == 43.7
    assert "ignored because [failsafe] is set" in caplog.text


def test_legacy_empty_default_voltage_never_writes(tmp_path, caplog):
    cfg = load_with(tmp_path, "[shelf]\ndefault_voltage =\n")
    assert cfg.failsafe_voltage is None and cfg.shelf.default_voltage_v is None
    assert "deprecated" in caplog.text


@pytest.mark.parametrize("text, msg", [
    ("[can]\nbogus = 1\n", "unknown key 'bogus'"),
    ("[nope]\nx = 1\n", "unknown section"),
    ("[limits]\novp_voltage_v = 54.0\n", "ovp_voltage_v"),
    ("[limits]\nmax_voltage_v = nan\novp_voltage_v = 60\n", "finite"),
    ("[limits]\nfallback_voltage_v = 60\n", "fallback_voltage_v"),
    ("[shelf]\nmax_units = 0\n", "max_units"),
    ("[shelf]\nmax_units = 17\n", "max_units"),
    ("[shelf]\ndefault_voltage = 60\n", "charge_voltage"),
    ("[shelf]\ndefault_voltage = 54.0\n", "charge_voltage"),   # > max_voltage_v 53.5
    ("[shelf]\ndefault_voltage = abc\n", "not a number"),
    ("[failsafe]\nmode = maybe\n", "mode must be"),
    ("[failsafe]\ncharge_voltage = 43.0\n", "charge_voltage"),     # < 43.5
    ("[failsafe]\ncharge_voltage = 53.6\n", "charge_voltage"),     # > max_voltage_v
    ("[failsafe]\ncharge_voltage = nan\n", "charge_voltage"),
    ("[failsafe]\nbogus = 1\n", "unknown key"),
    ("[can]\nbitrate = fast\n", "bitrate"),
    ("[can]\nconfigure_link = maybe\n", "configure_link"),
    ("[timing]\nstale_s = 0\n", "stale_s"),
    ("[window]\nno_schedule_policy = maybe\n", "no_schedule_policy"),
    ("[window]\neeprom_swap = true\n", "unknown key"),
    ("[window]\noff_default_voltage_v = 44\n", "unknown key"),
    ("[shelf]\npark_voltage_v = 30\n", "park_voltage_v"),
    ("[shelf]\neeprom_lifetime_cap = 0\n", "eeprom_lifetime_cap"),
    ("[timing]\nrelease_repeats = 0\n", "release_repeats"),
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
    cfg = config.replace_interface(load_defaults(), "vcan0")
    assert cfg.can.interface == "vcan0"


@pytest.mark.parametrize("text, msg", [
    ("[timing]\nlogin_refresh_s = 9\n", "login_refresh_s.*too long"),
    ("[timing]\nlogin_refresh_s = 13\n", "login_refresh_s.*too long"),
    ("[timing]\npark_keepalive_s = 5\n", "park_keepalive_s.*too long"),
    ("[timing]\npark_keepalive_s = 4.6\n", "park_keepalive_s.*too long"),
])
def test_lapsing_keepalive_timings_rejected(tmp_path, text, msg):
    with pytest.raises(config.ConfigError, match=msg):
        load_with(tmp_path, text)


def test_marginal_keepalive_timings_warn(tmp_path, caplog):
    cfg = load_with(tmp_path, "[timing]\nlogin_refresh_s = 7\npark_keepalive_s = 4.2\n")
    assert cfg.shelf.login_refresh_s == 7 and cfg.shelf.park_keepalive_s == 4.2
    text = caplog.text
    assert "login_refresh_s = 7" in text and "park_keepalive_s = 4.2" in text


def test_limit_timings_accepted_without_warning(tmp_path, caplog):
    load_with(tmp_path, "[timing]\nlogin_refresh_s = 6\npark_keepalive_s = 4.0\n")
    assert "little margin" not in caplog.text


def test_login_valid_below_shortest_expiry():
    from flatpack2.shelf import LOGIN_EXPIRY_MIN_S, ShelfConfig
    assert ShelfConfig().login_valid_s < LOGIN_EXPIRY_MIN_S


def test_inline_semicolon_and_hash_comments_accepted(tmp_path):
    # The docs show INI snippets with ';' inline comments; they must parse.
    cfg = load_with(tmp_path, "[limits]\nmax_voltage_v = 53.2        ; ceiling\n"
                              "ovp_voltage_v = 54.2 # rectifier OVP\n"
                              "[failsafe]\nmode = off   ; off | charge\n")
    assert cfg.limits.max_voltage_v == 53.2 and cfg.limits.ovp_voltage_v == 54.2
    assert cfg.failsafe.mode == "off"


# ---------------------------------------------------------------- review findings (ARCHITECTURE 9)

def test_units_file_defaults_to_the_shelf_store_path_and_migrates_legacy(tmp_path):
    from flatpack2 import shelf
    cfg = load_defaults()
    assert cfg.units_file == shelf.DEFAULT_STORE_PATH
    assert cfg.legacy_units_file == shelf.LEGACY_STORE_PATH
    custom = load_with(tmp_path, "[shelf]\nunits_file = /tmp/x/units.json\n")
    assert custom.units_file == "/tmp/x/units.json" and custom.legacy_units_file is None
    old = load_with(tmp_path, f"[shelf]\nunits_file = {shelf.LEGACY_STORE_PATH}\n")
    assert old.legacy_units_file is None          # already the old place: nothing to migrate


def test_readback_option_and_deprecated_alias(tmp_path, caplog):
    assert load_defaults().failsafe.readback is False
    assert load_defaults().shelf.readback is False
    cfg = load_with(tmp_path, "[failsafe]\nreadback = true\n")
    assert cfg.failsafe.readback is True and cfg.shelf.readback is True
    assert cfg.failsafe.mode == "off" and cfg.failsafe_voltage == 43.7
    cfg = load_with(tmp_path, "[failsafe]\nverify_readback = true\n")
    assert cfg.shelf.readback is True and "verify_readback is DEPRECATED" in caplog.text


def test_dropped_eeprom_guards_are_deprecated_and_ignored(tmp_path, caplog):
    cfg = load_with(tmp_path, "[shelf]\neeprom_write_budget_per_day = 0\n"
                              "[timing]\ndefault_write_min_interval_s = -5\n")
    assert not hasattr(cfg.shelf, "eeprom_write_budget_per_day")
    assert not hasattr(cfg.shelf, "default_write_min_interval_s")
    assert "eeprom_write_budget_per_day is DEPRECATED" in caplog.text
    assert "default_write_min_interval_s is DEPRECATED" in caplog.text


def test_zero_current_hysteresis_keys(tmp_path):
    lim = load_defaults().limits
    assert (lim.park_below_a, lim.park_hold_s, lim.release_above_a) == (0.5, 10.0, 1.0)
    assert lim.fallback_current_a == 0.0 and lim.off_voltage_v == 43.7
    cfg = load_with(tmp_path, "[limits]\npark_below_a = 0.2\npark_hold_s = 30\n"
                              "release_above_a = 2\n")
    assert (cfg.limits.park_below_a, cfg.limits.park_hold_s,
            cfg.limits.release_above_a) == (0.2, 30.0, 2.0)
    with pytest.raises(config.ConfigError, match="release_above_a"):
        load_with(tmp_path, "[limits]\npark_below_a = 2\nrelease_above_a = 1\n")


@pytest.mark.parametrize("name", ["can0", "can1", "vcan0", "driver:gs_usb", "driver:slcan",
                                  "can-1", "a.b_c", "CAN0"])
def test_interface_names_accepted(tmp_path, name):
    cfg = load_with(tmp_path, f"[can]\ninterface = {name}\n", require_interface=True)
    assert cfg.can.interface == name
    assert config.replace_interface(cfg, name).can.interface == name


@pytest.mark.parametrize("name", ["-h", "--version", "-can0", "can 0", "can0;reboot",
                                  "can0/../x", "can0$(id)", "can0\\n", "ca\u00f1"])
def test_interface_names_rejected(tmp_path, name):
    cfg = load_defaults()
    with pytest.raises(config.ConfigError, match="invalid CAN interface"):
        config.replace_interface(cfg, name)
    if "\n" not in name and "\\" not in name:     # ini can carry it; a newline cannot
        with pytest.raises(config.ConfigError, match="invalid CAN interface"):
            load_with(tmp_path, f"[can]\ninterface = {name}\n")


def test_default_ini_has_no_soc_target_and_names_install_doc():
    text = open(os.path.join(BASE, "config.default.ini")).read()
    assert "\nrespect_ess_soc_target" not in text
    assert "docs/INSTALL.md" in text and "schedule_unavailable" in text
