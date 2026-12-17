from flatpack2.control import ControlPolicy, Limits
from flatpack2.driver import Driver, LinkSupervisor
from flatpack2.shelf import IdStore, ShelfConfig, ShelfManager
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units
from flatpack2.transport import LoopbackPair, TransportError


class FakeSupervisor(LinkSupervisor):
    def __init__(self):
        self.up = True
        self.recovers = 0
        self.recover_ok = True

    def is_up(self):
        return self.up

    def recover(self, now):
        self.recovers += 1
        if self.recover_ok:
            self.up = True
        return self.recover_ok


class Rig:
    def __init__(self, supervisor=None):
        self.pair = LoopbackPair()
        self.sim = SimulatedShelf(self.pair.simulator, make_units(3), BatteryModel())
        self.published = []
        self.policy = ControlPolicy(Limits())
        self.reopened = 0
        self.driver = Driver(
            self.pair.driver, ShelfManager(ShelfConfig(default_voltage_v=52.0),
                                           IdStore.in_memory()),
            self.policy, lambda s, d, n: self.published.append((n, s, d)),
            supervisor=supervisor, on_reopen=self._reopened)
        self.now = 0.0
        self._next_tick = 0.0

    def _reopened(self):
        self.reopened += 1

    def run(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.sim.step(self.now)
            self.driver.on_readable(self.now)
            if self.now >= self._next_tick:
                self._next_tick += 0.1
                self.policy.update_link(53.0, 30.0, self.now)
                self.driver.tick(self.now)
            self.now += 0.01


def test_publishes_at_one_hertz_with_live_data():
    rig = Rig()
    rig.run(10.0)
    times = [t for t, _, _ in rig.published]
    assert 10 <= len(times) <= 11
    assert all(0.99 <= b - a <= 1.11 for a, b in zip(times, times[1:]))
    _, snap, dec = rig.published[-1]
    assert snap.online_count == 3 and dec.source == "dvcc"


class FlakyTransport:
    """Wraps the driver end; raises TransportError while `broken`."""

    def __init__(self, inner):
        self.inner = inner
        self.broken = False

    def recv_all(self):
        if self.broken:
            raise TransportError("ENETDOWN")
        return self.inner.recv_all()

    def send(self, frame):
        if self.broken:
            raise TransportError("ENETDOWN")
        return self.inner.send(frame)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_recovers_after_transport_error():
    sup = FakeSupervisor()
    rig = Rig(supervisor=sup)
    flaky = FlakyTransport(rig.pair.driver)
    rig.driver.transport = flaky
    rig.run(8.0)
    assert rig.published[-1][1].online_count == 3 and sup.recovers == 0
    flaky.broken = True
    sup.up = False
    sup.recover_ok = False
    rig.run(7.0)                       # link down: recovery attempts are rate-limited
    assert not rig.driver.link_ok and 1 <= sup.recovers <= 2
    assert rig.published[-1][1].online_count == 0      # units went stale, still publishing
    flaky.broken = False
    sup.recover_ok = True
    rig.run(12.0)
    assert rig.driver.link_ok and rig.reopened == 1
    assert rig.published[-1][1].online_count == 3


def test_link_down_detected_by_supervisor_poll():
    sup = FakeSupervisor()
    rig = Rig(supervisor=sup)
    rig.run(3.0)
    sup.up = False
    rig.run(0.2)
    assert sup.recovers >= 1 and rig.driver.link_ok   # recovered immediately (fake)
    assert rig.reopened >= 1


def test_without_supervisor_error_stops_reads():
    rig = Rig()
    flaky = FlakyTransport(rig.pair.driver)
    rig.driver.transport = flaky
    rig.run(2.0)
    flaky.broken = True
    assert rig.driver.on_readable(rig.now) is False
    assert not rig.driver.link_ok
    rig.driver.tick(rig.now + 1.0)   # must not raise, still publishes
    assert rig.published


def test_mode_off_providers_are_honoured():
    rig = Rig()
    rig.driver.mode_on = lambda: False
    rig.run(2.0)
    assert rig.published[-1][2].source == "off"
