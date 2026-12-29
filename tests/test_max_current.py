"""max_current_a from config.ini must reach the rectifiers after a restart.

Runs the real FlatpackDbusService on a stand-in ``vedbus`` module, so unlike the
smoke tests this also runs where dbus-python is missing (CI).
"""
import sys
import types

import pytest
from flatpack2 import config, protocol
from flatpack2.control import ControlPolicy
from flatpack2.dbusservice import FlatpackDbusService, MemorySettings, settings_table
from flatpack2.driver import Driver
from flatpack2.shelf import ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.store import UnitStore
from flatpack2.transport import LoopbackPair
from flatpack2.window import OVERRIDE_ON, WindowController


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


class Gx:
    """A GX: config.ini and localsettings survive ``restart``, the process does not."""

    def __init__(self, tmp_path):
        self.ini = tmp_path / "config.ini"
        self.settings = None

    def restart(self, amps):
        self.ini.write_text(f"[can]\ninterface = can1\n[limits]\nmax_current_a = {amps}\n")
        self.cfg = config.load(str(self.ini))
        table = settings_table(self.cfg)
        new = MemorySettings(table)
        if self.settings is not None:           # localsettings keeps stored values
            for key in table:
                if key in self.settings._v:
                    new[key] = self.settings[key]
        self.settings = new
        self.policy = ControlPolicy(self.cfg.limits)
        self.service = FlatpackDbusService(self.cfg, self.policy, lambda: 0.0,
                                           settings=self.settings)
        return self

    @property
    def limit(self):
        assert self.service.user_current_limit == self.settings["ChargeCurrentLimit"]
        return self.service.user_current_limit


@pytest.fixture
def gx(tmp_path):
    return Gx(tmp_path)


def test_raising_and_lowering_the_config_moves_the_limit(gx):
    assert gx.restart(10).limit == 10
    assert gx.restart(60).limit == 60
    assert gx.restart(25).limit == 25


def test_limit_stuck_by_an_older_version_is_released(gx):
    # The older driver stored the first, low max_current_a and no AppliedMaxCurrent.
    gx.restart(10)
    del gx.settings._v["AppliedMaxCurrent"]
    assert gx.restart(60).limit == 60


def test_runtime_limit_survives_a_restart_with_the_same_config(gx):
    gx.restart(60)
    assert gx.service._on_current_limit("/Settings/ChargeCurrentLimit", 7.0)
    assert gx.restart(60).limit == 7
    assert gx.restart(50).limit == 50           # editing the config takes over again


@pytest.mark.parametrize("bad", [5000.0, -1.0, float("nan"), None])
def test_bad_stored_limit_is_replaced(gx, bad):
    gx.restart(60)
    gx.settings["ChargeCurrentLimit"] = bad
    assert gx.restart(60).limit == 60


def test_failed_write_is_retried_at_the_next_start(gx):
    gx.restart(10)

    class Broken(MemorySettings):
        def __setitem__(self, key, value):
            if key == "ChargeCurrentLimit":
                raise OSError("localsettings went away")
            super().__setitem__(key, value)

    gx.settings.__class__ = Broken
    svc = object.__new__(FlatpackDbusService)
    svc.cfg = config.load(_raise_to(gx, 60))
    svc.settings = gx.settings
    with pytest.raises(OSError):
        svc._reconcile_current_limit()
    assert gx.settings["AppliedMaxCurrent"] == 10
    gx.settings.__class__ = MemorySettings
    assert gx.restart(60).limit == 60


def _raise_to(gx, amps):
    gx.ini.write_text(f"[can]\ninterface = can1\n[limits]\nmax_current_a = {amps}\n")
    return str(gx.ini)


def _per_unit_setpoint(gx):
    """Run the whole driver on a simulated 2-unit shelf; the last per-unit current
    actually sent on CAN (A), with DVCC allowing far more than the config."""
    pair = LoopbackPair()
    sent = []
    real = protocol.setpoint

    def spy(amps, *args):
        sent.append(amps)
        return real(amps, *args)

    sim = SimulatedShelf(pair.simulator, make_units(2), BatteryModel())
    driver = Driver(pair.driver, ShelfManager(gx.cfg.shelf, UnitStore()), gx.policy,
                    lambda *a: None, WindowController(),
                    user_limit=lambda: gx.service.user_current_limit)
    driver.set_override(OVERRIDE_ON)
    protocol.setpoint = spy
    try:
        for i in range(600):
            now = i * 0.1
            sim.step(now)
            driver.on_readable(now)
            gx.policy.update_link(53.0, 500.0, now)
            driver.tick(now)
    finally:
        protocol.setpoint = real
        pair.close()
    return sent[-1]


def test_new_maximum_reaches_the_can_setpoint(gx):
    assert _per_unit_setpoint(gx.restart(10)) == pytest.approx(5.0)
    assert _per_unit_setpoint(gx.restart(60)) == pytest.approx(30.0)
    assert _per_unit_setpoint(gx.restart(20)) == pytest.approx(10.0)
