"""The charge schedule source: ESS, the driver's own slots, or automatic.

Covers ScheduleRouter (pure), the internal slots reader, SocInputMonitor.ess_present,
the GX settings and /Control/ScheduleSource of the real FlatpackDbusService on a
stand-in ``vedbus`` module (so this also runs without dbus), and the entry script.
"""
import importlib.util
import math
import os
import sys
import types
from dataclasses import replace

import pytest
from flatpack2 import config
from flatpack2.control import MIN_VOLTAGE_V, ControlPolicy, Decision
from flatpack2.dbusservice import (
    GX_SETTINGS,
    SCHEDULE_SETTINGS,
    SOC_SETTINGS,
    FlatpackDbusService,
    MemorySettings,
    SocInputMonitor,
    empty_snapshot,
    internal_slots,
    settings_table,
)
from flatpack2.schedule import (
    ACTIVE_DETECTING,
    ACTIVE_ESS,
    ACTIVE_INTERNAL,
    ESS_ABSENT_HOLD_S,
    SOURCE_AUTO,
    SOURCE_ESS,
    SOURCE_INTERNAL,
    ScheduleRouter,
    ScheduleSettings,
)
from flatpack2.soc import SocInputs
from flatpack2.window import ScheduleSlot, WindowState

ESS_SLOTS = [ScheduleSlot(7, 3600, 7200, soc=90)]
OWN_SLOTS = (ScheduleSlot(7, 1800, 3600, soc=60), ScheduleSlot(1, 0, 600, soc=20))
INPUTS = SocInputs(soc=55.0, battery_current_a=-3.0, min_soc=30.0,
                   eltek_current_a=4.0, keep_charged=True)


class Env:
    """Mutable settings and ESS presence behind a router."""

    def __init__(self, source=SOURCE_ESS, slots=OWN_SLOTS, min_soc=15, present=True):
        self.st = ScheduleSettings(source, slots, min_soc)
        self.present = present
        self.router = ScheduleRouter(lambda: self.st, lambda: self.present)
        self.router.set_ess_slots(list(ESS_SLOTS))

    def set(self, **kw):
        self.st = replace(self.st, **kw)

    def update(self, now):
        return self.router.update(now)


# ---- ScheduleRouter: ESS source ----------------------------------------------

def test_ess_source_passes_slots_and_inputs_through_untouched():
    env = Env(SOURCE_ESS)
    assert env.update(0.0) == ESS_SLOTS
    assert env.router.active == ACTIVE_ESS
    assert env.router.soc_inputs(INPUTS) is INPUTS


def test_ess_source_unavailable_slots_stay_none():
    env = Env(SOURCE_ESS)
    env.router.set_ess_slots(None)
    assert env.update(0.0) is None
    assert env.router.active == ACTIVE_ESS
    env.router.set_ess_slots([])                     # readable but empty: not unavailable
    assert env.update(1.0) == []


def test_ess_source_ignores_ess_presence_and_internal_settings():
    env = Env(SOURCE_ESS, present=False)
    assert env.update(0.0) == ESS_SLOTS
    assert env.update(ESS_ABSENT_HOLD_S * 5) == ESS_SLOTS
    assert env.router.active == ACTIVE_ESS


# ---- ScheduleRouter: internal source -----------------------------------------

def test_internal_source_never_leaks_ess_values():
    env = Env(SOURCE_INTERNAL, min_soc=15)
    assert env.update(0.0) == list(OWN_SLOTS)
    assert ESS_SLOTS[0] not in env.update(1.0)
    assert env.router.active == ACTIVE_INTERNAL
    got = env.router.soc_inputs(INPUTS)
    assert got.min_soc == 15.0                       # not ESS's 30
    assert got.keep_charged is False                 # ESS's keep-charged is ignored
    assert (got.soc, got.battery_current_a, got.eltek_current_a) == (55.0, -3.0, 4.0)
    assert INPUTS.keep_charged is True and INPUTS.min_soc == 30.0   # the input is not mutated


def test_internal_source_ignores_an_unreadable_ess_schedule():
    env = Env(SOURCE_INTERNAL)
    env.router.set_ess_slots(None)
    assert env.update(0.0) == list(OWN_SLOTS)


def test_internal_empty_slots_are_an_empty_schedule_not_unavailable():
    env = Env(SOURCE_INTERNAL, slots=())
    assert env.update(0.0) == []


@pytest.mark.parametrize("bad", [0, 0.0, -5, math.nan, math.inf, True, False, "20", None, [1]])
def test_internal_min_soc_that_is_zero_or_bad_means_none(bad):
    env = Env(SOURCE_INTERNAL, min_soc=bad)
    env.update(0.0)
    assert env.router.soc_inputs(INPUTS).min_soc is None


@pytest.mark.parametrize("good, want", [(1, 1.0), (20, 20.0), (12.5, 12.5), (100, 100.0)])
def test_internal_min_soc_good_values(good, want):
    env = Env(SOURCE_INTERNAL, min_soc=good)
    env.update(0.0)
    assert env.router.soc_inputs(INPUTS).min_soc == want


def test_internal_unreadable_slots_park():
    env = Env(SOURCE_INTERNAL, slots=None)
    assert env.update(0.0) is None
    assert env.router.active == ACTIVE_INTERNAL


# ---- ScheduleRouter: automatic -----------------------------------------------

def test_auto_starts_detecting_and_parks():
    env = Env(SOURCE_AUTO, present=None)
    assert env.update(0.0) is None
    assert env.router.active == ACTIVE_DETECTING
    got = env.router.soc_inputs(INPUTS)
    assert got.min_soc is None and got.keep_charged is False
    assert env.update(1000.0) is None                # unknown stays unknown, however long
    assert env.router.active == ACTIVE_DETECTING


def test_auto_takes_ess_at_once_and_passes_inputs_through():
    env = Env(SOURCE_AUTO, present=True)
    assert env.update(0.0) == ESS_SLOTS
    assert env.router.active == ACTIVE_ESS
    assert env.router.soc_inputs(INPUTS) is INPUTS


def test_auto_takes_internal_only_after_the_hold():
    env = Env(SOURCE_AUTO, present=False)
    assert env.update(100.0) is None                 # absent, but not for long enough
    assert env.router.active == ACTIVE_DETECTING
    assert env.update(100.0 + ESS_ABSENT_HOLD_S - 0.1) is None
    assert env.router.active == ACTIVE_DETECTING
    assert env.update(100.0 + ESS_ABSENT_HOLD_S) == list(OWN_SLOTS)
    assert env.router.active == ACTIVE_INTERNAL
    assert env.router.soc_inputs(INPUTS).min_soc == 15.0


def test_auto_brief_absence_keeps_ess():
    env = Env(SOURCE_AUTO, present=True)
    env.update(0.0)
    env.present = False
    for t in (10.0, 40.0, 69.0):                     # shorter than the hold
        assert env.update(t) == ESS_SLOTS and env.router.active == ACTIVE_ESS
    env.present = True
    assert env.update(70.0) == ESS_SLOTS
    env.present = False                              # the timer restarted: a new absence
    assert env.update(80.0) == ESS_SLOTS
    assert env.update(80.0 + ESS_ABSENT_HOLD_S - 1) == ESS_SLOTS
    assert env.router.active == ACTIVE_ESS


def test_auto_unknown_in_between_resets_the_timer_and_keeps_the_last_source():
    env = Env(SOURCE_AUTO, present=True)
    env.update(0.0)
    env.present = False
    env.update(10.0)
    env.present = None                               # cannot tell: restart the count
    assert env.update(50.0) == ESS_SLOTS
    env.present = False
    assert env.update(60.0) == ESS_SLOTS             # 50 s since the first absence at 10 s...
    assert env.update(60.0 + ESS_ABSENT_HOLD_S - 1) == ESS_SLOTS   # ...but counting from 60
    assert env.update(60.0 + ESS_ABSENT_HOLD_S) == list(OWN_SLOTS)


def test_auto_unknown_keeps_internal_once_internal():
    env = Env(SOURCE_AUTO, present=False)
    env.update(0.0)
    env.update(ESS_ABSENT_HOLD_S)
    assert env.router.active == ACTIVE_INTERNAL
    env.present = None
    assert env.update(ESS_ABSENT_HOLD_S + 10) == list(OWN_SLOTS)
    assert env.router.active == ACTIVE_INTERNAL


def test_auto_unknown_while_detecting_does_not_start_the_timer():
    env = Env(SOURCE_AUTO, present=None)
    env.update(0.0)
    env.present = False
    env.update(100.0)
    assert env.router.active == ACTIVE_DETECTING     # the hold counts from 100, not 0
    env.update(100.0 + ESS_ABSENT_HOLD_S)
    assert env.router.active == ACTIVE_INTERNAL


def test_auto_ess_returning_switches_back_at_once():
    env = Env(SOURCE_AUTO, present=False)
    env.update(0.0)
    env.update(ESS_ABSENT_HOLD_S)
    assert env.router.active == ACTIVE_INTERNAL
    env.present = True
    assert env.update(ESS_ABSENT_HOLD_S + 0.1) == ESS_SLOTS
    assert env.router.active == ACTIVE_ESS
    assert env.router.soc_inputs(INPUTS) is INPUTS


def test_presence_is_tracked_while_another_source_is_selected():
    env = Env(SOURCE_INTERNAL, present=False)
    env.update(0.0)
    env.update(ESS_ABSENT_HOLD_S)
    env.set(source=SOURCE_AUTO)                      # Automatic is ready at once
    assert env.update(ESS_ABSENT_HOLD_S + 1) == list(OWN_SLOTS)
    assert env.router.active == ACTIVE_INTERNAL


def test_runtime_switching_of_the_source():
    env = Env(SOURCE_ESS, present=True)
    assert env.update(0.0) == ESS_SLOTS
    env.set(source=SOURCE_INTERNAL)
    assert env.update(1.0) == list(OWN_SLOTS) and env.router.active == ACTIVE_INTERNAL
    assert env.router.soc_inputs(INPUTS).keep_charged is False
    env.set(source=SOURCE_AUTO)
    assert env.update(2.0) == ESS_SLOTS and env.router.active == ACTIVE_ESS
    env.set(source=SOURCE_ESS)
    assert env.update(3.0) == ESS_SLOTS
    assert env.router.soc_inputs(INPUTS) is INPUTS
    env.set(source=SOURCE_INTERNAL, min_soc=40)      # a changed minimum applies at once
    env.update(4.0)
    assert env.router.soc_inputs(INPUTS).min_soc == 40.0


@pytest.mark.parametrize("bad", [3, -1, 7, None, "1", 1.5, math.nan])
def test_invalid_source_behaves_as_ess(bad):
    env = Env(bad, present=False)
    assert env.update(0.0) == ESS_SLOTS
    assert env.router.active == ACTIVE_ESS
    assert env.router.soc_inputs(INPUTS) is INPUTS


# ---- internal_slots -----------------------------------------------------------

def _vals(**slots):
    """{n: (day, start, dur, soc)} -> the settings dict; the rest stay disabled."""
    v = {f"Schedule/{n}/{f}": d for n in range(5)
         for f, d in zip(("Day", "Start", "Duration", "Soc"), (-1, 0, 0, 100))}
    for n, fields in slots.items():
        for f, x in zip(("Day", "Start", "Duration", "Soc"), fields):
            v[f"Schedule/{n[1:]}/{f}"] = x
    return v


def test_internal_slots_defaults_are_an_empty_tuple():
    assert internal_slots({k: d[0] for k, d in SCHEDULE_SETTINGS.items()}) == ()
    assert internal_slots(_vals()) == ()


def test_internal_slots_keep_the_order_and_skip_disabled():
    v = _vals(s3=(7, 100, 200, 50), s0=(1, 0, 60, 10))
    assert internal_slots(v) == (ScheduleSlot(1, 0, 60, 10), ScheduleSlot(7, 100, 200, 50))
    v = _vals(s4=(2, 5, 6, 7), s1=(3, 8, 9, 10))
    assert internal_slots(v) == (ScheduleSlot(3, 8, 9, 10), ScheduleSlot(2, 5, 6, 7))


def test_internal_slots_disabled_slot_may_have_garbage_in_other_fields():
    v = _vals(s2=(-1, None, "x", math.nan))
    assert internal_slots(v) == ()
    v = _vals(s2=(-5, None, None, None))
    assert internal_slots(v) == ()


@pytest.mark.parametrize("i", range(4))
@pytest.mark.parametrize("bad", [None, "x", math.nan, math.inf, True])
def test_internal_slots_a_bad_field_in_an_enabled_slot_is_unavailable(i, bad):
    fields = [7, 100, 200, 50]
    fields[i] = bad
    assert internal_slots(_vals(s1=tuple(fields))) is None


def test_internal_slots_a_missing_value_is_unavailable():
    v = _vals(s0=(7, 100, 200, 50))
    del v["Schedule/0/Soc"]
    assert internal_slots(v) is None


# ---- SocInputMonitor.ess_present ---------------------------------------------

class FakeMonitor:
    def __init__(self, value=None, raises=False):
        self.value, self.raises = value, raises

    def get_value(self, service, path, default=None):
        if self.raises:
            raise RuntimeError("dbus went away")
        assert (service, path) == ("com.victronenergy.system", "/Control/ScheduledChargeStatus")
        return self.value


@pytest.mark.parametrize("status, want", [
    (0, True), (1, False), (2, None), (3, True), (4, True), (5, None),
    (None, None), ("garbage", None), ("1", None), (float("nan"), None), ([], None),
])
def test_ess_present_mapping(status, want):
    assert SocInputMonitor(FakeMonitor(status)).ess_present() is want


def test_ess_present_when_the_monitor_raises_is_unknown():
    assert SocInputMonitor(FakeMonitor(raises=True)).ess_present() is None


# ---- settings on the real service ---------------------------------------------

BASE = os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2")
CFG = config.replace_interface(
    config.load(base_dir=BASE, require_interface=False, require_current=False), "can1")
SOC_CFG = replace(CFG, soc_enabled=True)


class FakeVeDbusService(dict):
    def __init__(self, name, bus=None, register=None):
        super().__init__()

    def add_path(self, path, value, *args, **kwargs):
        self[path] = value

    def register(self):
        pass


@pytest.fixture(autouse=True)
def vedbus(monkeypatch):
    mod = types.ModuleType("vedbus")
    mod.VeDbusService = FakeVeDbusService
    mod.VeDbusItemExport = object
    monkeypatch.setitem(sys.modules, "vedbus", mod)


def make_service(cfg=SOC_CFG):
    return FlatpackDbusService(cfg, ControlPolicy(cfg.limits), lambda: 0.0,
                               settings=MemorySettings(settings_table(cfg)))


def test_schedule_settings_exist_only_with_soc_enabled():
    on = settings_table(SOC_CFG)
    off = settings_table(CFG)
    assert all(name in on for name in SCHEDULE_SETTINGS)
    assert all(name in on for name in SOC_SETTINGS)
    assert not any(name.startswith("Schedule/") for name in off)
    assert not any(name in off for name in GX_SETTINGS)
    assert len([n for n in SCHEDULE_SETTINGS if n.startswith("Schedule/") and n[9].isdigit()]) == 20
    svc_on, svc_off = make_service(SOC_CFG), make_service(CFG)
    assert "/Settings/Schedule/Source" in svc_on._service
    assert "/Settings/Schedule/4/Soc" in svc_on._service
    assert not any(p.startswith("/Settings/Schedule/") for p in svc_off._service)


def test_control_schedule_source_is_published_only_with_soc_enabled():
    svc = make_service(SOC_CFG)
    assert svc._service["/Control/ScheduleSource"] == ACTIVE_DETECTING
    assert "/Control/ScheduleSource" not in make_service(CFG)._service


def test_publish_reports_the_active_source():
    svc = make_service()
    dec = Decision(MIN_VOLTAGE_V, 0.0, "startup", 0)
    win = WindowState(False, "schedule_unavailable")
    svc.publish(empty_snapshot(), dec, 1.0, win)             # no driver yet
    assert svc._service["/Control/ScheduleSource"] == ACTIVE_DETECTING
    env = Env(SOURCE_INTERNAL)
    env.update(0.0)
    svc._driver = types.SimpleNamespace(schedule=env.router)
    svc.publish(empty_snapshot(), dec, 2.0, win)
    assert svc._service["/Control/ScheduleSource"] == ACTIVE_INTERNAL
    svc._driver = types.SimpleNamespace(schedule=None)       # e.g. --sim-schedule
    svc.publish(empty_snapshot(), dec, 3.0, win)
    assert svc._service["/Control/ScheduleSource"] == ACTIVE_INTERNAL


def test_publish_without_soc_has_no_schedule_source():
    svc = make_service(CFG)
    svc._driver = types.SimpleNamespace(schedule=Env().router)
    svc.publish(empty_snapshot(), Decision(MIN_VOLTAGE_V, 0.0, "startup", 0), 1.0,
                WindowState(False, "schedule_unavailable"))
    assert "/Control/ScheduleSource" not in svc._service


def _write(svc, name, value):
    return svc._on_gx_setting("/Settings/" + name, value)


@pytest.mark.parametrize("name, value, ok", [
    ("Schedule/Source", 0, True), ("Schedule/Source", 1, True), ("Schedule/Source", 2, True),
    ("Schedule/Source", 3, False), ("Schedule/Source", -1, False),
    ("Schedule/Source", 1.0, False), ("Schedule/Source", True, False),
    ("Schedule/Source", "1", False), ("Schedule/Source", None, False),
    ("Schedule/MinSoc", 0, True), ("Schedule/MinSoc", 100, True),
    ("Schedule/MinSoc", 101, False), ("Schedule/MinSoc", -1, False),
    ("Schedule/MinSoc", 20.0, False), ("Schedule/MinSoc", False, False),
    ("Schedule/0/Day", -1, True), ("Schedule/0/Day", 7, True), ("Schedule/0/Day", 11, True),
    ("Schedule/0/Day", 12, False), ("Schedule/0/Day", -2, False),
    ("Schedule/0/Day", 3.0, False), ("Schedule/0/Day", True, False),
    ("Schedule/1/Start", 0, True), ("Schedule/1/Start", 86399, True),
    ("Schedule/1/Start", 86400, False), ("Schedule/1/Start", -1, False),
    ("Schedule/1/Start", 3600.0, False), ("Schedule/1/Start", math.nan, False),
    ("Schedule/2/Duration", 0, True), ("Schedule/2/Duration", 86400, True),
    ("Schedule/2/Duration", 86401, False), ("Schedule/2/Duration", -1, False),
    ("Schedule/2/Duration", 60.5, False), ("Schedule/2/Duration", True, False),
    ("Schedule/4/Soc", 0, True), ("Schedule/4/Soc", 100, True),
    ("Schedule/4/Soc", 101, False), ("Schedule/4/Soc", -1, False),
    ("Schedule/4/Soc", 80.0, False), ("Schedule/4/Soc", True, False),
    ("Schedule/4/Soc", "80", False),
])
def test_schedule_setting_write_validation(name, value, ok):
    svc = make_service()
    before = svc.settings[name]
    assert _write(svc, name, value) is ok
    assert svc.settings[name] == (value if ok else before)


def test_schedule_settings_reflect_written_values():
    svc = make_service()
    assert svc.schedule_settings() == ScheduleSettings(SOURCE_ESS, (), 0)
    values = {"Schedule/Source": 2, "Schedule/MinSoc": 25, "Schedule/0/Day": 7,
              "Schedule/0/Start": 82800, "Schedule/0/Duration": 7200, "Schedule/0/Soc": 70,
              "Schedule/3/Day": 1, "Schedule/3/Start": 600, "Schedule/3/Duration": 60,
              "Schedule/3/Soc": 10}
    for name, value in values.items():
        assert _write(svc, name, value)
        svc._service["/Settings/" + name] = value        # what VeDbusService does on accept
    assert svc.schedule_settings() == ScheduleSettings(
        SOURCE_AUTO, (ScheduleSlot(7, 82800, 7200, 70), ScheduleSlot(1, 600, 60, 10)), 25)


def test_config_source_is_a_starting_value():
    """One localsettings store over several driver starts."""
    store = MemorySettings(settings_table(SOC_CFG))

    def start(source):
        cfg = replace(SOC_CFG, schedule_source=source)
        return FlatpackDbusService(cfg, ControlPolicy(cfg.limits), lambda: 0.0, settings=store)

    def source_of(svc):
        assert svc._service["/Settings/Schedule/Source"] == store["Schedule/Source"]
        return svc.schedule_settings().source

    assert source_of(start(None)) == SOURCE_ESS                  # never set anywhere
    svc = start(SOURCE_INTERNAL)
    assert source_of(svc) == SOURCE_INTERNAL                     # applied from config.ini
    assert _write(svc, "Schedule/Source", SOURCE_AUTO)           # GUI / MQTT
    assert source_of(start(SOURCE_INTERNAL)) == SOURCE_AUTO      # kept over a restart
    assert source_of(start(SOURCE_ESS)) == SOURCE_ESS            # config.ini edited: applied
    svc = start(SOURCE_ESS)
    assert _write(svc, "Schedule/Source", SOURCE_INTERNAL)
    assert source_of(start(None)) == SOURCE_INTERNAL             # key removed: left alone
    assert source_of(start(SOURCE_ESS)) == SOURCE_ESS            # added again: applied


def test_schedule_settings_with_an_invalid_value_on_dbus_make_slots_unavailable():
    svc = make_service()
    svc._service["/Settings/Schedule/0/Day"] = 7
    svc._service["/Settings/Schedule/0/Soc"] = None
    assert svc.schedule_settings().slots is None


def test_gx_setting_defaults_are_inside_their_ranges():
    for name, (default, lo, hi) in SCHEDULE_SETTINGS.items():
        assert lo <= default <= hi, name


# ---- entry script ---------------------------------------------------------------

@pytest.fixture(scope="module")
def entry():
    if BASE not in sys.path:
        sys.path.insert(0, BASE)
    spec = importlib.util.spec_from_file_location(
        "flatpack2_entry_schedule", os.path.join(BASE, "dbus-eltek-flatpack2.py"))
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except ImportError as exc:
        pytest.skip(f"entry script needs dbus bindings: {exc}")
    return mod


def test_make_schedule_without_a_monitor_resolves_automatic_to_internal(entry):
    svc = types.SimpleNamespace(schedule_settings=lambda: ScheduleSettings(
        SOURCE_AUTO, OWN_SLOTS, 10))
    router = entry.make_schedule(svc, None)
    assert isinstance(router, ScheduleRouter)
    assert router.update(0.0) is None and router.active == ACTIVE_DETECTING
    assert router.update(ESS_ABSENT_HOLD_S - 1) is None
    assert router.update(ESS_ABSENT_HOLD_S) == list(OWN_SLOTS)
    assert router.active == ACTIVE_INTERNAL


def test_make_schedule_with_a_monitor_follows_its_ess_present(entry):
    present = [None]

    class Mon:
        ess_present = staticmethod(lambda: present[0])

    svc = types.SimpleNamespace(schedule_settings=lambda: ScheduleSettings(
        SOURCE_AUTO, OWN_SLOTS, 10))
    router = entry.make_schedule(svc, Mon())
    router.set_ess_slots(list(ESS_SLOTS))
    assert router.update(0.0) is None
    present[0] = True
    assert router.update(1.0) == ESS_SLOTS
