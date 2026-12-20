import os
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import datetime

import pytest
from flatpack2 import config
from flatpack2.control import Decision
from flatpack2.dbusservice import (
    NETWORK_SLAVE,
    NETWORK_STANDALONE,
    SOC_SETTINGS,
    SOC_STATE_TEXT,
    EssScheduleMonitor,
    FlatpackDbusService,
    MemorySettings,
    SocInputMonitor,
    build_paths,
    empty_snapshot,
    expiry_to_datetime,
    override_expiry,
    parse_instance,
    parse_sim_schedule,
    sanitize_ifname,
    schedule_paths,
    settings_table,
    slots_from_values,
    soc_paths,
)
from flatpack2.shelf import ShelfSnapshot, UnitView
from flatpack2.soc import SocDirective, SocSettings
from flatpack2.window import ScheduleSlot, WindowState

W = WindowState(True, "schedule_open")

BASE = os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2")
CFG = config.replace_interface(config.load(base_dir=BASE, require_interface=False, require_current=False), "can1")


def uv(i, **kw):
    d = dict(serial=bytes([0x1A, 0x2B, 0x3C, 0x4D, 0, i]), unit_id=i, online=True,
             state=4, voltage_v=52.123, current_a=10.04, input_vac=230,
             intake_c=25, exhaust_c=40 + i, capability_a=41.7, model="FLATPACK2 48/2000 HE",
             part_number="241115.111", build_date="2020-01-01", warning_bits=0,
             alarm_bits=0, parked=False)
    d.update(kw)
    return UnitView(**d)


def snap(units, **kw):
    online = [u for u in units if u.online]
    d = dict(units=tuple(units), known_count=len(units), online_count=len(online),
             total_current_a=30.12, bus_voltage_v=52.123,
             total_power_w=1570.4,
             max_exhaust_c=max([u.exhaust_c for u in online] or [0]), worst_state=4,
             warning_bits=0, alarm_bits=0)
    d.update(kw)
    return ShelfSnapshot(**d)


DVCC = Decision(53.0, 30.0, "dvcc", 252)


def bp(snapshot, decision, cfg=CFG, window=W, dvcc=None):
    if dvcc is None:
        dvcc = decision.source == "dvcc"
    return build_paths(snapshot, decision, cfg, 4, window, dvcc)


def test_no_units():
    p = bp(empty_snapshot(), Decision(52.0, 0.0, "startup", 3), CFG)
    assert p["/Connected"] == 0 and p["/State"] == 0
    assert p["/Dc/0/Voltage"] is None and p["/Dc/0/Current"] is None
    assert p["/Serial"] is None and p["/Units/Count"] == 0
    assert p["/Link/NetworkStatus"] == NETWORK_STANDALONE
    assert p["/Settings/BmsPresent"] == 0
    assert all(p[f"/Units/{n}/{f}"] is None for n in range(4) for f in ("Serial", "Voltage"))
    assert p["/Alarms/HighTemperature"] == p["/Alarms/HighVoltage"] == 0
    assert p["/Mgmt/Connection"] == "CAN can1 125k"


def test_three_units_under_dvcc():
    s = snap([uv(1), uv(2), uv(3)])
    p = bp(s, DVCC, CFG)
    assert p["/Connected"] == 1 and p["/State"] == 252 and p["/ErrorCode"] == 0
    assert p["/Dc/0/Voltage"] == 52.12 and p["/Dc/0/Current"] == 30.1
    assert p["/Dc/0/Power"] == 1570.0 and p["/Dc/0/Temperature"] == 43
    assert p["/Link/NetworkStatus"] == NETWORK_SLAVE and p["/Settings/BmsPresent"] == 1
    assert p["/Control/Source"] == "dvcc"
    assert p["/Control/TargetVoltage"] == 53.0 and p["/Control/TargetCurrent"] == 30.0
    assert p["/Units/Count"] == 3 and p["/Units/NotShown"] == 0
    assert p["/Units/0/Serial"] == "1A2B3C4D0001" and p["/Units/2/Id"] == 3
    assert p["/Units/1/Online"] == 1 and p["/Units/1/AcVoltage"] == 230
    assert p["/Units/0/AlarmText"] == ""
    assert p["/Units/3/Serial"] is None and p["/Units/3/Model"] is None  # empty slot
    assert p["/Serial"] == "1A2B3C4D0001"


def test_dvcc_lost_state_and_error():
    p = bp(snap([uv(1)]), Decision(43.7, 0.0, "dvcc_lost", 2, 67, park=True))
    assert p["/State"] == 2 and p["/ErrorCode"] == 67
    assert p["/Link/NetworkStatus"] == NETWORK_STANDALONE and p["/Settings/BmsPresent"] == 0
    assert p["/Control/Source"] == "dvcc_lost"


@pytest.mark.parametrize("bit, path", [(5, "/Alarms/HighTemperature"),
                                       (0, "/Alarms/HighVoltage")])
def test_alarm_mapping(bit, path):
    others = {"/Alarms/HighTemperature", "/Alarms/HighVoltage"} - {path}
    p = bp(snap([uv(1, warning_bits=1 << bit)], warning_bits=1 << bit), DVCC)
    assert p[path] == 1 and all(p[o] == 0 for o in others)
    s = snap([uv(1, alarm_bits=1 << bit)], alarm_bits=1 << bit, warning_bits=1 << bit)
    p = bp(s, DVCC, CFG)
    assert p[path] == 2


def test_mains_bits_do_not_raise_victron_alarms():
    mains = (1 << 3) | (1 << 4)
    p = bp(snap([uv(1, alarm_bits=mains)], alarm_bits=mains), DVCC)
    assert p["/Alarms/HighVoltage"] == p["/Alarms/HighTemperature"] == 0
    assert "Hi Mains" in p["/Units/0/AlarmText"] and "Lo Mains" in p["/Units/0/AlarmText"]


def test_slot_overflow_ignored_but_counted():
    s = snap([uv(i) for i in range(1, 6)])
    p = build_paths(s, DVCC, CFG, 3, W, True)
    assert p["/Units/Count"] == 5 and p["/Units/NotShown"] == 2
    assert "/Units/3/Serial" not in p and p["/Units/2/Id"] == 3
    assert p["/Connected"] == 1


def test_offline_unit_still_listed():
    s = snap([uv(1), uv(2, online=False)])
    p = bp(s, DVCC, CFG)
    assert p["/Units/1/Online"] == 0 and p["/Connected"] == 1


CLOSED = Decision(43.7, 0.0, "schedule_closed", 0, park=True)


def test_window_paths_open_and_closed():
    t = datetime(2026, 12, 18, 1, 0)
    w = WindowState(True, "schedule_open", next_change=datetime(2026, 12, 18, 7, 0),
                    override_mode=1, override_expires=t)
    p = bp(snap([uv(1)], lifetime_writes=5, write_blocked=True), DVCC, window=w)
    assert p["/Control/WindowOpen"] == 1 and p["/Control/WindowReason"] == "schedule_open"
    assert p["/Control/NextChange"] == int(datetime(2026, 12, 18, 7, 0).timestamp())
    assert p["/Control/OverrideExpires"] == int(t.timestamp())
    assert p["/Control/EepromWrites"] == 5 and p["/Control/EepromBlocked"] == 1
    c = WindowState(False, "mode_off")
    p = bp(snap([uv(1)]), CLOSED, window=c)
    assert p["/Control/WindowOpen"] == 0 and p["/Control/WindowReason"] == "mode_off"
    assert p["/Control/NextChange"] is None and p["/Control/OverrideExpires"] is None
    assert p["/Control/EepromBlocked"] == 0


def test_failsafe_voltage_path():
    assert bp(snap([uv(1)]), DVCC)["/Control/FailsafeVoltage"] == 43.7
    charge = replace(CFG, failsafe_v=52.0)
    assert bp(snap([uv(1)]), DVCC, charge)["/Control/FailsafeVoltage"] == 52.0


def test_product_id_is_the_generic_alternator_id():
    from flatpack2 import dbusservice
    assert dbusservice.PRODUCT_ID == 0xB091
    assert bp(snap([uv(1)]), DVCC)["/ProductId"] == 0xB091


def test_store_healthy_path():
    assert bp(snap([uv(1)]), DVCC)["/Control/StoreHealthy"] == 1
    p = bp(snap([uv(1)], store_healthy=False), DVCC)
    assert p["/Control/StoreHealthy"] == 0


@pytest.mark.parametrize("reason", ["mode_off", "override_on", "override_off", "schedule_open",
                                    "schedule_closed", "schedule_unavailable", "no_schedule",
                                    "clock_invalid"])
def test_window_reason_values_pass_through(reason):
    w = WindowState(reason in ("override_on", "schedule_open"), reason)
    assert bp(snap([uv(1)]), DVCC, window=w)["/Control/WindowReason"] == reason


def test_control_source_zero_current_and_no_voltage():
    z = Decision(43.7, 0.0, "zero_current", 0, park=True)
    p = bp(snap([uv(1)]), z)
    assert p["/Control/Source"] == "zero_current" and p["/State"] == 0


def test_link_paths_follow_link_active_not_window():
    closed = WindowState(False, "schedule_closed")
    p = bp(snap([uv(1, parked=True)]), CLOSED, window=closed, dvcc=True)
    assert p["/Settings/BmsPresent"] == 1 and p["/Link/NetworkStatus"] == 1
    p = bp(snap([uv(1)]), DVCC, dvcc=False)
    assert p["/Settings/BmsPresent"] == 0 and p["/Link/NetworkStatus"] == 4


def test_parked_paths_and_state_zero():
    s = snap([uv(1, parked=True, current_a=0.0), uv(2, parked=True)])
    p = bp(s, CLOSED, CFG, WindowState(False, "schedule_closed"))
    assert p["/State"] == 0
    assert p["/Units/0/Parked"] == 1
    assert p["/Units/1/Parked"] == 1
    assert p["/Units/2/Parked"] is None
    # state follows the decision
    p = bp(snap([uv(1, parked=True), uv(2)]), DVCC)
    assert p["/State"] == 252
    p = bp(snap([uv(1)]), DVCC)
    assert p["/Units/0/Parked"] == 0 and p["/State"] == 252


PFX = "/Settings/CGwacs/BatteryLife/Schedule/Charge"


def test_slots_from_values():
    v = {f"{PFX}/0/Day": 7, f"{PFX}/0/Start": 3600, f"{PFX}/0/Duration": 21600,
         f"{PFX}/1/Day": -7, f"{PFX}/1/Start": 0, f"{PFX}/1/Duration": 3600,      # disabled
         f"{PFX}/2/Day": 8, f"{PFX}/2/Start": 82800.0, f"{PFX}/2/Duration": 7200,  # float
         f"{PFX}/3/Day": 11, f"{PFX}/3/Start": 0, f"{PFX}/3/Duration": 60,         # monthly
         f"{PFX}/4/Day": -1, f"{PFX}/4/Start": 0, f"{PFX}/4/Duration": 0}
    # Day 11 (monthly) is kept; -ve days are dropped. Soc/AllowDischarge default.
    assert slots_from_values(v) == [ScheduleSlot(7, 3600, 21600), ScheduleSlot(8, 82800, 7200),
                                    ScheduleSlot(11, 0, 60)]
    assert slots_from_values({}) is None                 # nothing readable: unavailable
    assert slots_from_values({f"{PFX}/0/Day": True, f"{PFX}/0/Start": 0,
                              f"{PFX}/0/Duration": 1}) is None


def test_slots_from_values_soc_and_allow_discharge():
    v = {f"{PFX}/{n}/{f}": x for n in range(5)
         for f, x in (("Day", -7), ("Start", 0), ("Duration", 60))}
    v.update({f"{PFX}/0/Day": 7, f"{PFX}/0/Soc": 80, f"{PFX}/0/AllowDischarge": 1,
              f"{PFX}/1/Day": 7, f"{PFX}/1/Soc": 55.0,            # float, no AllowDischarge
              f"{PFX}/2/Day": 7, f"{PFX}/2/Soc": "x", f"{PFX}/2/AllowDischarge": None,
              f"{PFX}/3/Day": 7})                                  # both absent
    assert slots_from_values(v) == [ScheduleSlot(7, 0, 60, 80, 1), ScheduleSlot(7, 0, 60, 55, 0),
                                    ScheduleSlot(7, 0, 60, 100, 0), ScheduleSlot(7, 0, 60, 100, 0)]
    assert f"{PFX}/0/Soc" in schedule_paths() and f"{PFX}/4/AllowDischarge" in schedule_paths()


def test_parse_sim_schedule():
    assert parse_sim_schedule("01:00+6") == ScheduleSlot(7, 3600, 21600)
    assert parse_sim_schedule("23:30+0.5") == ScheduleSlot(7, 84600, 1800)
    for bad in ("1:00", "25:00+1", "01:60+1", "01:00+0", "01:00+25", "x"):
        with pytest.raises(ValueError):
            parse_sim_schedule(bad)


def test_override_expiry_and_roundtrip():
    assert override_expiry(1, 3600, 1000.0) == 4600.0
    assert override_expiry(2, 60, 1000.0) == 1060.0
    assert override_expiry(0, 3600, 1000.0) == 0.0       # auto never expires
    assert override_expiry(1, 0, 1000.0) == 0.0          # 0 = no timeout
    assert override_expiry(1, None, 1000.0) == 0.0
    assert override_expiry(1, float("nan"), 1000.0) == 0.0
    assert expiry_to_datetime(0) is None and expiry_to_datetime(None) is None
    t = datetime(2026, 12, 18, 3, 0)
    assert expiry_to_datetime(t.timestamp()) == t


class FakeMonitor:
    def __init__(self):
        self.values = {}

    def get_value(self, service, path, default=None):
        v = self.values.get((service, path))
        return default if v is None else v


def test_ess_monitor_reports_changes_only():
    fm = FakeMonitor()
    sched = []
    mon = EssScheduleMonitor(sched.append, monitor=fm)
    assert sched == [None]                               # services absent: UNAVAILABLE
    mon.refresh()
    assert len(sched) == 1                               # unchanged: no callbacks
    for n in range(5):                                   # slot 0 enabled, 1..4 disabled
        for f, v in (("Day", 7 if n == 0 else -7), ("Start", 3600), ("Duration", 21600)):
            fm.values[("com.victronenergy.settings", f"{PFX}/{n}/{f}")] = v
    mon.refresh()
    assert sched[-1] == [ScheduleSlot(7, 3600, 21600)]
    n = len(sched)
    mon.refresh()
    assert len(sched) == n
    del fm.values[("com.victronenergy.settings", f"{PFX}/3/Start")]   # one value unreadable
    mon.refresh()
    assert sched[-1] is None
    fm.values.clear()                                    # services vanish
    mon.refresh()
    assert sched[-1] is None


def test_ess_monitor_returning_none_or_raising_means_schedule_unavailable():
    # the monitor (velib DbusMonitor) returns None for every path: unavailable
    fm = FakeMonitor()
    got = []
    EssScheduleMonitor(got.append, monitor=fm)
    assert got == [None]

    class Exploding:
        calls = 0

        def get_value(self, service, path, default=None):
            Exploding.calls += 1
            raise RuntimeError("dbus hiccup")

    got2 = []
    mon = EssScheduleMonitor(got2.append, monitor=Exploding())
    assert got2 == [None]                                 # never raises; parks
    mon._changed()                                        # the DbusMonitor callbacks too
    mon._device_event("svc", "name")
    assert got2 == [None]


def test_slots_from_values_none_when_any_value_missing_or_bad():
    full = {f"{PFX}/{n}/{f}": v for n in range(5)
            for f, v in (("Day", -7), ("Start", 0), ("Duration", 0))}
    assert slots_from_values(full) == []                 # all disabled: known, empty
    for bad in (None, "x", float("nan")):
        d = dict(full)
        d[f"{PFX}/2/Duration"] = bad
        assert slots_from_values(d) is None


def test_helpers():
    assert sanitize_ifname("driver:gs_usb") == "driver_gs_usb"
    assert sanitize_ifname("can1") == "can1"
    assert parse_instance("alternator:42") == 42 and parse_instance("junk") == 40


# --- SOC-aware control -------------------------------------------------------

SOC_CFG = replace(CFG, soc_enabled=True)
SOC_PATHS = ("State", "Reason", "Actual", "Target", "Minimum", "NetCurrent",
             "TargetNetCurrent", "CommandedCurrent", "Maintaining")


def test_soc_paths_absent_when_disabled():
    p = build_paths(snap([uv(1)]), DVCC, CFG, 4, W, True, SocDirective("park", 1, "x"))
    assert not [k for k in p if k.startswith("/Soc/")]


def test_soc_paths_when_enabled_without_and_with_directive():
    args = (snap([uv(1)]), DVCC, SOC_CFG, 4, W, True)
    empty = build_paths(*args)
    assert sorted(k for k in empty if k.startswith("/Soc/")) == sorted(f"/Soc/{n}" for n in SOC_PATHS)
    assert all(empty[f"/Soc/{n}"] is None for n in SOC_PATHS)
    d = SocDirective("maintain", 3, "maintain_dc_loads", 4.26, 80.0, 20.0, 80.4, 0.123, 0.0, True)
    p = build_paths(*args, d)
    assert p["/Soc/State"] == 3 and p["/Soc/Reason"] == "maintain_dc_loads"
    assert (p["/Soc/Actual"], p["/Soc/Target"], p["/Soc/Minimum"]) == (80.4, 80.0, 20.0)
    assert (p["/Soc/NetCurrent"], p["/Soc/TargetNetCurrent"]) == (0.1, 0.0)
    assert p["/Soc/CommandedCurrent"] == 4.3 and p["/Soc/Maintaining"] == 1
    # unknown values stay invalid, not 0
    p = soc_paths(SocDirective("park", 1, "schedule_closed"))
    assert p["/Soc/Target"] is None and p["/Soc/CommandedCurrent"] is None
    assert p["/Soc/Maintaining"] == 0


def test_soc_state_text_covers_every_state():
    assert sorted(SOC_STATE_TEXT) == list(range(1, 9))
    assert SOC_STATE_TEXT[2] == "Scheduled charging"


def test_settings_table_soc_only_when_enabled():
    assert not [k for k in settings_table(CFG) if k.startswith("Soc/")]
    t = settings_table(SOC_CFG)
    assert t["Soc/ScheduledMode"] == ["", 0, 0, 1] and t["Soc/MinSocMode"] == ["", 0, 0, 1]
    assert t["Soc/ScheduledHysteresis"] == ["", 5.0, 1.0, 20.0]
    assert t["Soc/MinSocHysteresis"] == ["", 3.0, 1.0, 20.0]
    assert t["Soc/MinSocExitMargin"] == ["", 3.0, 1.0, 20.0]
    assert set(SOC_SETTINGS) == {k for k in t if k.startswith("Soc/")}


def _bare_service(values):
    """A FlatpackDbusService without velib: only the SOC setting plumbing."""
    svc = object.__new__(FlatpackDbusService)
    svc._service = {"/Settings/" + k: v for k, v in values.items()}
    svc.settings = MemorySettings(settings_table(SOC_CFG))
    return svc


def test_soc_settings_provider_maps_values_and_sanitises():
    defaults = {k: v[0] for k, v in SOC_SETTINGS.items()}
    assert _bare_service(defaults).soc_settings() == SocSettings()
    got = _bare_service(dict(defaults, **{"Soc/ScheduledMode": 1, "Soc/MinSocMode": 1,
                                          "Soc/ScheduledHysteresis": 8, "Soc/MinSocHysteresis": 2.5,
                                          "Soc/MinSocExitMargin": 4})).soc_settings()
    assert got == SocSettings(1, 1, 8.0, 2.5, 4.0)
    bad = _bare_service({k: None for k in SOC_SETTINGS}).soc_settings()   # invalid on D-Bus
    assert bad == SocSettings()
    nan = _bare_service(dict(defaults, **{"Soc/ScheduledHysteresis": float("nan"),
                                          "Soc/MinSocMode": 7})).soc_settings()
    assert nan == SocSettings()


@pytest.mark.parametrize("name, value, ok", [
    ("Soc/ScheduledMode", 1, True), ("Soc/ScheduledMode", 2, False),
    ("Soc/ScheduledMode", 0.5, False), ("Soc/MinSocMode", True, False),
    ("Soc/ScheduledHysteresis", 1, True), ("Soc/ScheduledHysteresis", 20.0, True),
    ("Soc/MinSocHysteresis", 0.5, False), ("Soc/MinSocHysteresis", 21, False),
    ("Soc/MinSocExitMargin", float("nan"), False), ("Soc/MinSocExitMargin", "3", False),
])
def test_soc_setting_write_validation(name, value, ok):
    svc = _bare_service({})
    assert svc._on_soc_setting("/Settings/" + name, value) is ok
    assert (svc.settings[name] == value) is ok or svc.settings[name] == SOC_SETTINGS[name][0]


class SocFakeMonitor:
    def __init__(self, values=None):
        self.values = dict(values or {})

    def get_value(self, service, path, default=None):
        return self.values.get((service, path), default)


SYS = "com.victronenergy.system"
MIN = ("com.victronenergy.settings", "/Settings/CGwacs/BatteryLife/MinimumSocLimit")


ACTIVE = (SYS, "/Control/ActiveSocLimit")
ESS = (SYS, "/Control/EssState")


def test_soc_input_monitor_maps_values_and_missing_to_none():
    fm = SocFakeMonitor()
    mon = SocInputMonitor(fm)
    i = mon.inputs()
    assert i.soc is None and i.min_soc is None and not i.keep_charged   # services absent
    fm.values.update({(SYS, "/Dc/Battery/Soc"): 55, (SYS, "/Dc/Battery/Current"): -3.5,
                      MIN: 20})
    i = mon.inputs()
    assert (i.soc, i.battery_current_a, i.min_soc) == (55.0, -3.5, 20.0)
    assert i.eltek_current_a is None                     # the driver fills this one
    fm.values.update({(SYS, "/Dc/Battery/Soc"): "x", (SYS, "/Dc/Battery/Current"): float("nan")})
    i = mon.inputs()
    assert i.soc is None and i.battery_current_a is None


def test_soc_input_monitor_min_soc_prefers_the_active_limit():
    fm = SocFakeMonitor({MIN: 20})
    mon = SocInputMonitor(fm)
    assert mon.inputs().min_soc == 20.0                   # no active limit: the setting
    fm.values[ACTIVE] = 35                                # BatteryLife's limit
    assert mon.inputs().min_soc == 35.0
    fm.values[ACTIVE] = 0
    assert mon.inputs().min_soc == 0.0                    # zero is a value, not a fallback
    fm.values[ACTIVE] = None
    assert mon.inputs().min_soc == 20.0


@pytest.mark.parametrize("state,keep", [(9, True), (1, False), (0, False), (10, False),
                                        (None, False), ("9", False)])
def test_soc_input_monitor_ess_state_keep_charged(state, keep):
    fm = SocFakeMonitor({ESS: state})
    assert SocInputMonitor(fm).inputs().keep_charged is keep


def test_soc_input_monitor_survives_a_failing_monitor():
    class Exploding:
        def get_value(self, service, path, default=None):
            raise RuntimeError("dbus hiccup")

    i = SocInputMonitor(Exploding()).inputs()
    assert i.soc is None and i.battery_current_a is None and i.min_soc is None


# --- smoke test of the velib-backed class on a private session bus ----------

def _have_dbus():
    try:
        import dbus  # noqa: F401
        import gi  # noqa: F401
        return shutil.which("dbus-run-session") is not None
    except Exception:
        return False


SMOKE = r"""
import json, subprocess, sys
from dataclasses import replace
from datetime import datetime
import dbus, dbus.mainloop.glib
from gi.repository import GLib
dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
from flatpack2 import config
from flatpack2.control import ControlPolicy, Decision
from flatpack2.dbusservice import FlatpackDbusService, MemorySettings, empty_snapshot, settings_table
from flatpack2.window import WindowState
W = WindowState(True, 'schedule_open')

CLIENT = '''
import json, dbus
bus = dbus.SessionBus()
name = "com.victronenergy.alternator.eltek_can1"
def call(path, v):
    o = bus.get_object(name, path)
    return int(o.SetValue(v, dbus_interface="com.victronenergy.BusItem"))
def get(path):
    o = bus.get_object(name, path)
    return o.GetValue(dbus_interface="com.victronenergy.BusItem")
res = {}
res["mode_bad"] = call("/Mode", 3)
res["mode_ok"] = call("/Mode", 4)
res["fsv_ro"] = call("/Control/FailsafeVoltage", 50.0)
res["v"] = call("/Link/ChargeVoltage", 53.0)
res["i"] = call("/Link/ChargeCurrent", 30.0)
res["i_again"] = call("/Link/ChargeCurrent", 30.0)
res["lim_bad"] = call("/Settings/ChargeCurrentLimit", 1e6)
res["name_boom"] = call("/CustomName", "x")      # callback raises: rejected, process survives
res["after_boom"] = call("/Link/ChargeCurrent", 31.0)
res["inst"] = int(get("/DeviceInstance"))
res["ov_bad"] = call("/Control/Override", 3)
res["ov_bad_str"] = call("/Control/Override", 1.5)
res["to_bad"] = call("/Control/OverrideTimeout", -5)
res["to_ok"] = call("/Control/OverrideTimeout", 600)
res["ov_on"] = call("/Control/Override", 1)
res["ov_on_again"] = call("/Control/Override", 1)       # same value: still notifies
res["ov_off"] = call("/Control/Override", 2)
res["ov_auto"] = call("/Control/Override", 0)
res["ov_value"] = int(get("/Control/Override"))
print(json.dumps(res))
'''

cfg = config.replace_interface(config.load(base_dir=%(base)r, require_interface=False, require_current=False), "can1")
policy = ControlPolicy(cfg.limits)
calls = []
real = policy.update_link
policy.update_link = lambda v, i, now: (calls.append((v, i)), real(v, i, now))
class FakeDriver:
    def __init__(self):
        self.calls = []
        self.policy = policy

    def set_override(self, mode, expires):
        self.calls.append((mode, expires))

class FlakySettings(MemorySettings):
    # localsettings that refuses CustomName writes (e.g. the settings service died)
    def __setitem__(self, key, value):
        if key == "CustomName":
            raise OSError("localsettings went away")
        super().__setitem__(key, value)

mem = FlakySettings(settings_table(cfg))
mem["ChargeCurrentLimit"] = 5000.0     # stored before the config's max_current_a was lowered
svc = FlatpackDbusService(cfg, policy, lambda: 1.0, settings=mem, time_fn=lambda: 1000.0)
# the stored limit is re-clamped to max_current_a at start, in settings and on D-Bus
assert mem["ChargeCurrentLimit"] == cfg.limits.max_current_a, mem["ChargeCurrentLimit"]
assert svc._service["/Settings/ChargeCurrentLimit"] == cfg.limits.max_current_a
drv = FakeDriver()
svc.bind(drv)
assert drv.calls == []                  # nothing is restored: an override never survives a restart
svc.publish(empty_snapshot(), Decision(52.0, 0.0, "startup", 0), 1.0, W)
assert svc._service["/Control/Override"] == 0
assert svc._service["/Control/OverrideTimeout"] == 0
assert svc._service["/ProductId"] == 0xB091
assert svc._service["/Control/StoreHealthy"] == 1
assert svc._service["/Control/FailsafeVoltage"] == 43.7
# The EEPROM state comes straight from the shelf snapshot
from dataclasses import replace
svc.publish(replace(empty_snapshot(), lifetime_writes=3), Decision(52.0, 0.0, "startup", 0), 2.0, W)
assert svc._service["/Control/EepromWrites"] == 3
svc.publish(replace(empty_snapshot(), lifetime_writes=9, store_healthy=False),
            Decision(52.0, 0.0, "startup", 0), 2.5, W)
assert svc._service["/Control/EepromWrites"] == 9 and svc._service["/Control/StoreHealthy"] == 0
assert svc._service["/Control/EepromBlocked"] == 1       # an unhealthy store blocks writes
# BmsPresent follows the policy's link state, not the (closed-window) decision
real(52.0, 10.0, 2.0)
svc.publish(empty_snapshot(), Decision(43.5, 0.0, "schedule_closed", 0, park=True), 3.0, W)
assert svc._service["/Settings/BmsPresent"] == 1 and svc._service["/Link/NetworkStatus"] == 1
svc.publish(empty_snapshot(), Decision(43.5, 0.0, "schedule_closed", 0, park=True), 500.0, W)
assert svc._service["/Settings/BmsPresent"] == 0 and svc._service["/Link/NetworkStatus"] == 4
loop = GLib.MainLoop()
proc = subprocess.Popen([sys.executable, "-c", CLIENT], stdout=subprocess.PIPE, text=True)
def poll():
    if proc.poll() is None:
        return True
    loop.quit()
    return False
GLib.timeout_add(50, poll)
GLib.timeout_add(20000, loop.quit)
loop.run()
res = json.loads(proc.stdout.read())
assert res["mode_bad"] != 0 and res["mode_ok"] == 0, res
assert res["fsv_ro"] != 0, res      # the fail-safe path is read-only
assert res["v"] == 0 and res["i"] == 0 and res["i_again"] == 0, res
assert res["lim_bad"] != 0, res
assert res["name_boom"] != 0 and res["after_boom"] == 0, res
assert res["inst"] == 40, res
assert calls == [(53.0, None), (None, 30.0), (None, 30.0), (None, 31.0)], calls  # unchanged write notifies
assert svc.mode_on is False
assert res["ov_bad"] != 0 and res["ov_bad_str"] != 0 and res["to_bad"] != 0, res
assert res["to_ok"] == 0 and res["ov_on"] == 0 and res["ov_on_again"] == 0, res
assert res["ov_off"] == 0 and res["ov_auto"] == 0 and res["ov_value"] == 0, res
assert mem["OverrideTimeout"] == 600
assert drv.calls == [(1, datetime.fromtimestamp(1600)), (1, datetime.fromtimestamp(1600)),
                     (2, datetime.fromtimestamp(1600)), (0, None)], drv.calls
# publishing follows the window: an override that expired there reads back as auto
svc._service["/Control/Override"] = 1
svc.publish(empty_snapshot(), Decision(43.7, 0.0, "schedule_closed", 0, park=True), 600.0,
            WindowState(False, "schedule_closed"))
assert svc._service["/Control/Override"] == 0 and svc._service["/Control/OverrideExpires"] is None
print("OK")
"""


@pytest.mark.skipif(not _have_dbus(), reason="dbus-python/PyGObject/dbus-run-session not available")
def test_service_smoke_on_private_bus(tmp_path):
    script = tmp_path / "smoke.py"
    script.write_text(SMOKE % {"base": BASE})
    root = os.path.join(os.path.dirname(__file__), "..")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([
        os.path.join(root, "dbus-eltek-flatpack2"), os.path.join(root, "ext", "velib_python")]))
    r = subprocess.run(["dbus-run-session", "--", sys.executable, str(script)], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK" in r.stdout


# Fake com.victronenergy.settings / .system live in another process: DbusMonitor
# makes blocking GetItems calls, which would deadlock against our own mainloop.
ESS_SERVICES = r"""
import os, sys
import dbus, dbus.bus, dbus.mainloop.glib
from gi.repository import GLib
dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
from vedbus import VeDbusService

def conn():     # one private connection per service (each exports the root path)
    return dbus.bus.BusConnection(os.environ["DBUS_SESSION_BUS_ADDRESS"])

PFX = "/Settings/CGwacs/BatteryLife/Schedule/Charge"
settings = VeDbusService("com.victronenergy.settings", conn(), register=False)
for n, (d, st, du) in enumerate([(7, 3600, 21600), (-7, 0, 0), (-7, 0, 0), (-7, 0, 0), (-7, 0, 0)]):
    settings.add_path(f"{PFX}/{n}/Day", d, writeable=True)
    settings.add_path(f"{PFX}/{n}/Start", st, writeable=True)
    settings.add_path(f"{PFX}/{n}/Duration", du, writeable=True)
settings.register()
system = VeDbusService("com.victronenergy.system", conn(), register=False)
system.add_path("/DeviceInstance", 0)
system.register()
print("ready", flush=True)

def change():
    settings[PFX + "/1/Day"] = 8
    settings[PFX + "/1/Start"] = 0
    settings[PFX + "/1/Duration"] = 1800
    return False
GLib.timeout_add(1500, change)
GLib.timeout_add(5000, lambda: sys.exit(0))
GLib.MainLoop().run()
"""

SMOKE_ESS = r"""
import subprocess, sys
import dbus, dbus.mainloop.glib
from gi.repository import GLib
dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
from flatpack2.dbusservice import EssScheduleMonitor
from flatpack2.window import ScheduleSlot

proc = subprocess.Popen([sys.executable, "-c", %(services)r], stdout=subprocess.PIPE, text=True)
assert proc.stdout.readline().strip() == "ready"

sched = []
loop = GLib.MainLoop()
mon = EssScheduleMonitor(sched.append)
assert sched[0] == [ScheduleSlot(7, 3600, 21600)], sched
GLib.timeout_add(3000, loop.quit)
loop.run()
proc.terminate()
assert sched[-1] == [ScheduleSlot(7, 3600, 21600), ScheduleSlot(8, 0, 1800)], sched
print("OK")
"""


@pytest.mark.skipif(not _have_dbus(), reason="dbus-python/PyGObject/dbus-run-session not available")
def test_ess_monitor_against_fake_victron_services(tmp_path):
    script = tmp_path / "smoke_ess.py"
    script.write_text(SMOKE_ESS % {"services": ESS_SERVICES})
    root = os.path.join(os.path.dirname(__file__), "..")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([
        os.path.join(root, "dbus-eltek-flatpack2"), os.path.join(root, "ext", "velib_python")]))
    r = subprocess.run(["dbus-run-session", "--", sys.executable, str(script)], env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "OK" in r.stdout


def test_low_output_voltage_raises_no_victron_alarm():
    # A parked shelf sits at the 43.7 V floor, so units set "Low Output Voltage".
    # That must not raise a GX notification (it would beep every night).
    low = 1 << 12
    p = bp(snap([uv(1, warning_bits=low, alarm_bits=low)], warning_bits=low, alarm_bits=low), DVCC)
    assert "/Alarms/LowVoltage" not in p
    assert p["/Alarms/HighVoltage"] == p["/Alarms/HighTemperature"] == 0
    assert "Low Output Voltage" in p["/Units/0/AlarmText"]
