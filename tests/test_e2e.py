"""End-to-end: ShelfManager + ControlPolicy driving the simulator over a loopback pair.

This is the same wiring the mainloop uses (minus D-Bus): frames from the bus go
to shelf.on_frame, shelf.tick runs every 100 ms, and the control decision is fed
to shelf.set_output.
"""
import pytest
from flatpack2.control import ControlPolicy, Limits
from flatpack2.shelf import IdStore, ShelfConfig, ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.transport import LoopbackPair

DT = 0.01        # simulation step
TICK = 0.1       # driver tick (matches the mainloop's 100 ms timer)


class Rig:
    def __init__(self, n_units=3, ocv=51.0, default_voltage_v=52.0, limits=None):
        self.driver_end, sim_end = LoopbackPair()
        self.units = make_units(n_units)
        self.battery = BatteryModel(ocv=ocv, r_int=0.01)
        self.sim = SimulatedShelf(sim_end, self.units, self.battery)
        self.shelf = ShelfManager(ShelfConfig(default_voltage_v=default_voltage_v),
                                  IdStore.in_memory(), wall_clock=lambda: 1.8e9 + self.now)
        self.policy = ControlPolicy(limits or Limits())
        self.now = 0.0
        self.driver_running = True
        self.mode_on = True
        self.user_limit = 100.0
        self.decision = None
        self._next_tick = 0.0

    def dvcc(self, voltage, current):
        self.policy.update_link(voltage, current, self.now)

    def run(self, seconds, dvcc=None):
        """Advance; if dvcc=(V, A), rewrite it every 5 s like systemcalc does."""
        end = self.now + seconds
        next_dvcc = self.now
        while self.now < end - 1e-9:
            self.sim.step(self.now)
            if self.driver_running:
                if dvcc is not None and self.now >= next_dvcc:
                    self.dvcc(*dvcc)
                    next_dvcc += 5.0
                for frame in self.driver_end.recv_all():
                    for reply in self.shelf.on_frame(frame, self.now):
                        self.driver_end.send(reply)
                if self.now >= self._next_tick:
                    self._next_tick += TICK
                    self.decision = self.policy.decide(self.now, self.mode_on,
                                                       self.user_limit)
                    self.shelf.set_output(self.decision.voltage_v,
                                          self.decision.current_a)
                    self.shelf.tick(self.now, self.driver_end.send)
            else:
                self.driver_end.recv_all()  # the bus keeps flowing; nobody listens
            self.now += DT

    def snap(self):
        return self.shelf.snapshot(self.now)


@pytest.fixture
def rig():
    return Rig()


def test_discovers_and_logs_in_all_units(rig):
    rig.run(3.0)
    snap = rig.snap()
    assert snap.online_count == 3 and snap.logged_in_count == 3
    ids = sorted(u.unit_id for u in snap.units)
    assert len(set(ids)) == 3 and all(1 <= i <= 0x3F for i in ids)
    assert all(u.logged_in for u in rig.units)


def test_identity_and_capability_are_polled(rig):
    rig.run(45.0)
    for u in rig.snap().units:
        assert u.model and "FLATPACK2" in u.model
        assert u.capability_a == pytest.approx(41.7)


def test_follows_dvcc_and_splits_current(rig):
    rig.run(12.0, dvcc=(53.0, 30.0))
    assert rig.decision.source == "dvcc"
    for u in rig.units:
        assert u.target_v == pytest.approx(53.0)
        assert u.limit_a == pytest.approx(10.0)
    snap = rig.snap()
    assert snap.total_current_a == pytest.approx(30.0, abs=1.0)
    assert snap.bus_voltage_v is not None and snap.bus_voltage_v < 53.0


def test_dvcc_voltage_above_ceiling_is_clamped(rig):
    rig.run(5.0, dvcc=(58.0, 30.0))
    assert all(u.target_v <= 53.5 + 1e-9 for u in rig.units)


def test_writes_safe_eeprom_default_and_units_fall_back_to_it(rig):
    rig.run(12.0, dvcc=(53.4, 30.0))
    assert all(u.eeprom_default_v == pytest.approx(52.0) for u in rig.units)
    rig.driver_running = False
    rig.run(20.0)  # > login expiry (12.8 s)
    for u in rig.units:
        assert not u.logged_in
        assert u.target_v == pytest.approx(52.0)


def test_unit_dropout_redistributes_current(rig):
    rig.run(12.0, dvcc=(53.0, 30.0))
    rig.units[0].go_silent(True)
    rig.run(6.0, dvcc=(53.0, 30.0))
    assert rig.snap().online_count == 2
    # The silent unit is still logged in (we keep refreshing its login for
    # login_seen_window_s), so the divisor stays 3: a status gap never raises
    # the per-unit share above the total.
    for u in rig.units[1:]:
        assert u.limit_a == pytest.approx(10.0)
    rig.run(70.0, dvcc=(53.0, 30.0))      # gone for good: logins stop, share rises
    for u in rig.units[1:]:
        assert u.limit_a == pytest.approx(15.0)


def test_stale_dvcc_link_goes_to_fallback():
    rig = Rig(limits=Limits(fallback_current_a=10.0))     # charging fallback (opt-in)
    rig.run(10.0, dvcc=(53.4, 40.0))
    rig.run(95.0)  # no further DVCC writes
    assert rig.decision.source == "fallback" and rig.decision.error_code != 0
    for u in rig.units:
        assert u.target_v == pytest.approx(52.0)
        assert u.limit_a == pytest.approx(10.0 / 3, abs=0.1)
    rig.driver_end.close()


def test_stale_dvcc_link_default_fallback_is_zero_amps_and_parks(rig):
    rig.run(10.0, dvcc=(53.4, 40.0))
    rig.run(105.0)                      # stale from ~100 s, then 10 s hold
    assert rig.decision.source == "zero_current" and rig.decision.park
    assert rig.decision.current_a == 0.0 and rig.decision.error_code != 0


def test_mode_off_drives_to_floor_voltage(rig):
    rig.run(10.0, dvcc=(53.0, 30.0))
    rig.mode_on = False
    rig.run(3.0, dvcc=(53.0, 30.0))
    assert all(u.target_v == pytest.approx(43.7) for u in rig.units)
    assert rig.snap().total_current_a == pytest.approx(0.0, abs=0.5)


def test_alarm_is_reported(rig):
    rig.run(5.0)
    rig.units[1].set_alarm_bits(1 << 5)  # Hi Temp
    rig.run(8.0)
    assert rig.snap().alarm_bits & (1 << 5)
