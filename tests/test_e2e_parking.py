"""End-to-end phase 2: ShelfManager parking and the fail-safe default against the simulator."""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2"))

from flatpack2.shelf import IdStore, ShelfConfig, ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.transport import LoopbackPair

DT = 0.01
TICK = 0.1
ON_V = 53.0
FAILSAFE_V = 43.5


class Rig:
    """Like tests/test_e2e.py's Rig, minus ControlPolicy: output is set directly."""

    def __init__(self, n_units=2, ocv=51.0, ack_park=True, failsafe_v=FAILSAFE_V):
        self.driver_end, sim_end = LoopbackPair()
        self.units = make_units(n_units, ack_park=ack_park)
        self.battery = BatteryModel(ocv=ocv, r_int=0.01)
        self.sim = SimulatedShelf(sim_end, self.units, self.battery)
        self.shelf = ShelfManager(ShelfConfig(), IdStore.in_memory(),
                                  wall_clock=lambda: 1.8e9 + self.now)
        self.shelf.set_default_voltage(failsafe_v)
        self.now = 0.0
        self.driver_running = True
        self.voltage = ON_V
        self.current = 30.0
        self._next_tick = 0.0

    def run(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.sim.step(self.now)
            if self.driver_running:
                for frame in self.driver_end.recv_all():
                    for reply in self.shelf.on_frame(frame, self.now):
                        self.driver_end.send(reply)
                if self.now >= self._next_tick:
                    self._next_tick += TICK
                    self.shelf.set_output(self.voltage, self.current)
                    for frame in self.shelf.tick(self.now):
                        self.driver_end.send(frame)
            else:
                self.driver_end.recv_all()
            self.now += DT

    def close(self):
        self.voltage = FAILSAFE_V
        self.shelf.set_parked(True)

    def open(self):
        self.voltage = ON_V
        self.shelf.set_parked(False)

    def snap(self):
        return self.shelf.snapshot(self.now)


@pytest.fixture
def rig():
    r = Rig()
    r.run(12.0)
    return r


def test_park_gives_zero_current_and_no_eeprom_write_for_parking(rig):
    assert rig.snap().total_current_a > 10.0
    writes = rig.snap().eeprom_writes
    assert writes == 1                 # the one fail-safe write at startup
    rig.close()
    rig.run(8.0)
    snap = rig.snap()
    assert all(u.parked for u in rig.units)
    assert snap.total_current_a == pytest.approx(0.0, abs=0.2)
    assert all(v.parked and v.park_confirmed for v in snap.units)
    assert all(u.eeprom_default_v == pytest.approx(FAILSAFE_V) for u in rig.units)
    assert snap.eeprom_writes == writes


def test_park_without_ack_still_confirmed_by_current_evidence():
    r = Rig(n_units=1, ack_park=False)
    r.run(12.0)
    r.close()
    r.run(6.0)
    assert r.units[0].parked
    assert r.snap().units[0].park_confirmed


def test_open_releases_units_without_touching_the_default(rig):
    rig.close()
    rig.run(8.0)
    rig.open()
    rig.run(25.0)
    assert not any(u.parked for u in rig.units)
    assert all(u.eeprom_default_v == pytest.approx(FAILSAFE_V) for u in rig.units)
    assert all(u.target_v == pytest.approx(ON_V) for u in rig.units)
    assert rig.snap().total_current_a > 10.0
    assert not any(v.parked for v in rig.snap().units)
    assert rig.snap().eeprom_writes == 1


def test_driver_death_while_parked_settles_at_failsafe(rig):
    rig.close()
    rig.run(8.0)
    rig.driver_running = False
    rig.run(6.0)                       # keepalive lapsed: units resume at the setpoint
    assert not any(u.parked for u in rig.units)
    assert all(u.logged_in for u in rig.units)
    rig.run(10.0)                      # login expired: EEPROM default takes over
    for u in rig.units:
        assert not u.logged_in
        assert u.target_v == pytest.approx(FAILSAFE_V)
    assert rig.battery.rectifier_a == pytest.approx(0.0, abs=0.1)   # 51 V battery


def test_driver_death_in_charge_mode_settles_at_charge_voltage():
    r = Rig(failsafe_v=52.0)
    r.run(12.0)
    r.close()
    r.run(8.0)
    r.driver_running = False
    r.run(16.0)
    for u in r.units:
        assert not u.logged_in
        assert u.target_v == pytest.approx(52.0)
