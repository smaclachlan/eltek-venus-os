import os
import shutil
import subprocess
import sys

import pytest
from flatpack2 import config
from flatpack2.control import Decision
from flatpack2.dbusservice import (
    NETWORK_SLAVE,
    NETWORK_STANDALONE,
    build_paths,
    empty_snapshot,
    parse_instance,
    sanitize_ifname,
)
from flatpack2.shelf import ShelfSnapshot, UnitView

BASE = os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2")
CFG = config.load(base_dir=BASE)


def uv(i, **kw):
    d = dict(serial=bytes([0x1A, 0x2B, 0x3C, 0x4D, 0, i]), unit_id=i, online=True,
             logged_in=True, state=4, voltage_v=52.123, current_a=10.04, input_vac=230,
             intake_c=25, exhaust_c=40 + i, capability_a=41.7, model="FLATPACK2 48/2000 HE",
             part_number="241115.111", build_date="2020-01-01", warning_bits=0,
             alarm_bits=0, parked=False)
    d.update(kw)
    return UnitView(**d)


def snap(units, **kw):
    online = [u for u in units if u.online]
    d = dict(units=tuple(units), known_count=len(units), online_count=len(online),
             logged_in_count=len(online), total_current_a=30.12, bus_voltage_v=52.123,
             total_power_w=1570.4, ac_input_v=230.0, max_intake_c=25,
             max_exhaust_c=max([u.exhaust_c for u in online] or [0]), worst_state=4,
             warning_bits=0, alarm_bits=0, total_capability_a=125.1)
    d.update(kw)
    return ShelfSnapshot(**d)


DVCC = Decision(53.0, 30.0, "dvcc", 252)


def test_no_units():
    p = build_paths(empty_snapshot(), Decision(52.0, 0.0, "startup", 3), CFG, 4)
    assert p["/Connected"] == 0 and p["/State"] == 0
    assert p["/Dc/0/Voltage"] is None and p["/Dc/0/Current"] is None
    assert p["/Serial"] is None and p["/Units/Count"] == 0
    assert p["/Link/NetworkStatus"] == NETWORK_STANDALONE
    assert p["/Settings/BmsPresent"] == 0
    assert all(p[f"/Units/{n}/{f}"] is None for n in range(4) for f in ("Serial", "Voltage"))
    assert p["/Alarms/HighTemperature"] == p["/Alarms/LowVoltage"] == 0
    assert p["/Mgmt/Connection"] == "CAN can1 125k"


def test_three_units_under_dvcc():
    s = snap([uv(1), uv(2), uv(3)])
    p = build_paths(s, DVCC, CFG, 4)
    assert p["/Connected"] == 1 and p["/State"] == 252 and p["/ErrorCode"] == 0
    assert p["/Dc/0/Voltage"] == 52.12 and p["/Dc/0/Current"] == 30.1
    assert p["/Dc/0/Power"] == 1570.0 and p["/Dc/0/Temperature"] == 43
    assert p["/Link/NetworkStatus"] == NETWORK_SLAVE and p["/Settings/BmsPresent"] == 1
    assert p["/Control/Source"] == "dvcc"
    assert p["/Control/TargetVoltage"] == 53.0 and p["/Control/TargetCurrent"] == 30.0
    assert p["/Units/Count"] == 3 and p["/Units/Ignored"] == 0
    assert p["/Units/0/Serial"] == "1A2B3C4D0001" and p["/Units/2/Id"] == 3
    assert p["/Units/1/Online"] == 1 and p["/Units/1/AcVoltage"] == 230
    assert p["/Units/0/AlarmText"] == ""
    assert p["/Units/3/Serial"] is None and p["/Units/3/Model"] is None  # empty slot
    assert p["/Serial"] == "1A2B3C4D0001"


def test_fallback_state_and_error():
    p = build_paths(snap([uv(1)]), Decision(52.0, 10.0, "fallback", 2, 67), CFG, 4)
    assert p["/State"] == 2 and p["/ErrorCode"] == 67
    assert p["/Link/NetworkStatus"] == NETWORK_STANDALONE and p["/Settings/BmsPresent"] == 0
    assert p["/Control/Source"] == "fallback"


@pytest.mark.parametrize("bit, path", [(5, "/Alarms/HighTemperature"),
                                       (12, "/Alarms/LowVoltage"), (0, "/Alarms/HighVoltage")])
def test_alarm_mapping(bit, path):
    others = {"/Alarms/HighTemperature", "/Alarms/LowVoltage", "/Alarms/HighVoltage"} - {path}
    p = build_paths(snap([uv(1, warning_bits=1 << bit)], warning_bits=1 << bit), DVCC, CFG, 4)
    assert p[path] == 1 and all(p[o] == 0 for o in others)
    s = snap([uv(1, alarm_bits=1 << bit)], alarm_bits=1 << bit, warning_bits=1 << bit)
    p = build_paths(s, DVCC, CFG, 4)
    assert p[path] == 2


def test_mains_bits_do_not_raise_victron_alarms():
    mains = (1 << 3) | (1 << 4)
    p = build_paths(snap([uv(1, alarm_bits=mains)], alarm_bits=mains), DVCC, CFG, 4)
    assert p["/Alarms/HighVoltage"] == p["/Alarms/LowVoltage"] == 0
    assert "Hi Mains" in p["/Units/0/AlarmText"] and "Lo Mains" in p["/Units/0/AlarmText"]


def test_slot_overflow_ignored_but_counted():
    s = snap([uv(i) for i in range(1, 6)])
    p = build_paths(s, DVCC, CFG, 3)
    assert p["/Units/Count"] == 5 and p["/Units/Ignored"] == 2
    assert "/Units/3/Serial" not in p and p["/Units/2/Id"] == 3
    assert p["/Connected"] == 1


def test_offline_unit_still_listed():
    s = snap([uv(1), uv(2, online=False)])
    p = build_paths(s, DVCC, CFG, 4)
    assert p["/Units/1/Online"] == 0 and p["/Connected"] == 1


def test_helpers():
    assert sanitize_ifname("driver:gs_usb") == "driver_gs_usb"
    assert sanitize_ifname("can1") == "can1"
    assert parse_instance("alternator:42") == 42 and parse_instance("junk") == 40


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
import dbus, dbus.mainloop.glib
from gi.repository import GLib
dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
from flatpack2 import config
from flatpack2.control import ControlPolicy, Decision
from flatpack2.dbusservice import FlatpackDbusService, MemorySettings, empty_snapshot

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
res["v"] = call("/Link/ChargeVoltage", 53.0)
res["i"] = call("/Link/ChargeCurrent", 30.0)
res["i_again"] = call("/Link/ChargeCurrent", 30.0)
res["lim_bad"] = call("/Settings/ChargeCurrentLimit", 1e6)
res["inst"] = int(get("/DeviceInstance"))
print(json.dumps(res))
'''

cfg = config.load(base_dir=%(base)r)
policy = ControlPolicy(cfg.limits)
calls = []
real = policy.update_link
policy.update_link = lambda v, i, now: (calls.append((v, i)), real(v, i, now))
svc = FlatpackDbusService(cfg, policy, lambda: 1.0,
                          settings=MemorySettings(FlatpackDbusService.default_settings(cfg)))
svc.publish(empty_snapshot(), Decision(52.0, 0.0, "startup", 0), 1.0)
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
assert res["v"] == 0 and res["i"] == 0 and res["i_again"] == 0, res
assert res["lim_bad"] != 0, res
assert res["inst"] == 40, res
assert calls == [(53.0, None), (None, 30.0), (None, 30.0)], calls  # unchanged write notifies
assert svc.mode_on is False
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
