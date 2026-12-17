import json
import os

import pytest
from flatpack2 import link as lk
from flatpack2.transport import TransportError

# --- resolve_interface -----------------------------------------------------

def _mk_if(root, name, type_=280, driver=None):
    d = root / name
    d.mkdir()
    (d / "type").write_text(f"{type_}\n")
    if driver:
        target = root.parent / "drivers" / driver
        target.mkdir(exist_ok=True)
        (d / "device").mkdir()
        os.symlink(str(target), str(d / "device" / "driver"))


@pytest.fixture
def sysfs(tmp_path):
    root = tmp_path / "net"
    root.mkdir()
    drivers = tmp_path / "drivers"
    drivers.mkdir()
    return root, drivers


def test_resolve_literal(sysfs):
    assert lk.resolve_interface("can1", str(sysfs[0])) == "can1"
    assert lk.resolve_interface(" vcan0 ") == "vcan0"


def test_resolve_empty():
    with pytest.raises(TransportError):
        lk.resolve_interface("")
    with pytest.raises(TransportError):
        lk.resolve_interface("driver:")


def test_resolve_driver_single_match(sysfs):
    root, _drivers = sysfs
    _mk_if(root, "can0", driver="m_can")
    _mk_if(root, "can1", driver="gs_usb")
    _mk_if(root, "eth0", type_=1, driver="gs_usb")  # not CAN: skipped
    _mk_if(root, "lo", type_=772)
    assert lk.resolve_interface("driver:gs_usb", str(root)) == "can1"


def test_resolve_driver_zero_matches(sysfs):
    root, _drivers = sysfs
    _mk_if(root, "can0", driver="m_can")
    with pytest.raises(TransportError, match="no CAN interface"):
        lk.resolve_interface("driver:slcan", str(root))


def test_resolve_driver_multiple_matches(sysfs):
    root, _drivers = sysfs
    _mk_if(root, "can0", driver="gs_usb")
    _mk_if(root, "can1", driver="gs_usb")
    with pytest.raises(TransportError, match="multiple") as ei:
        lk.resolve_interface("driver:gs_usb", str(root))
    assert "can0" in str(ei.value) and "can1" in str(ei.value)


def test_resolve_missing_root(tmp_path):
    with pytest.raises(TransportError):
        lk.resolve_interface("driver:gs_usb", str(tmp_path / "nope"))


# --- LinkConfigurator ------------------------------------------------------

class FakeRunner:
    def __init__(self, fail_on=None, outputs=None):
        self.calls = []
        self.fail_on = fail_on
        self.outputs = outputs or {}

    def __call__(self, args):
        self.calls.append(list(args))
        key = " ".join(args)
        if self.fail_on and self.fail_on in key:
            return lk.CommandResult(2, "", "boom")
        return self.outputs.get(key, lk.CommandResult(0, "", ""))


def test_configure_runs_down_set_up():
    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(up=False))
    assert cfg.configure("can1", 125000, 100) is True
    assert runner.calls == [
        ["ip", "link", "set", "can1", "down"],
        ["ip", "link", "set", "can1", "type", "can", "bitrate", "125000", "restart-ms", "100"],
        ["ip", "link", "set", "can1", "up"],
    ]


def test_configure_idempotent_when_matching_and_up():
    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(True, 125000))
    assert cfg.configure("can1", 125000) is False
    assert runner.calls == []


@pytest.mark.parametrize("state", [
    lk.LinkState(False, 250000),
    lk.LinkState(False, 125000),
    lk.LinkState(True, None),
    lk.LinkState(True, 125000, None, "BUS-OFF"),
])
def test_configure_reconfigures_when_mismatch(state):
    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: state)
    assert cfg.configure("can1", 125000) is True
    assert len(runner.calls) == 3


def test_configure_refuses_up_at_other_bitrate():
    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner,
                             reader=lambda i: lk.LinkState(True, 250000, 100, "ERROR-ACTIVE"))
    with pytest.raises(lk.LinkRefused, match="UP at 250000"):
        cfg.configure("can1", 125000)
    assert runner.calls == []          # touched nothing


def test_configure_forced_reconfigures_up_at_other_bitrate(caplog):
    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(True, 250000),
                             force_reconfigure=True)
    assert cfg.configure("can1", 125000) is True
    assert len(runner.calls) == 3
    assert "250000" in caplog.text


def test_configure_ok_when_down_even_at_other_bitrate():
    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(False, 250000))
    assert cfg.configure("can1", 125000) is True


def test_ensure_refusal_is_logged_and_flagged(caplog):
    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(True, 250000))
    assert cfg.ensure("can1", 125000, 100, now=0.0) is False
    assert cfg.is_refused("can1") and runner.calls == []
    assert "Refusing to configure can1" in caplog.text
    # Once the link is down (or fixed) the flag clears.
    cfg2 = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(False))
    cfg2._refused.add("can1")
    assert cfg2.ensure("can1", 125000, 100, now=0.0) is True
    assert not cfg2.is_refused("can1")


def test_configure_failure_raises():
    runner = FakeRunner(fail_on="type can")
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(up=False))
    with pytest.raises(TransportError, match="boom"):
        lk.LinkConfigurator.configure(cfg, "can1", 125000)
    assert len(runner.calls) == 2  # never brought up


def test_ensure_rate_limited():
    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(up=False))
    assert cfg.ensure("can1", 125000, 100, now=1000.0) is True
    n = len(runner.calls)
    assert cfg.ensure("can1", 125000, 100, now=1010.0) is False
    assert cfg.ensure("can1", 125000, 100, now=1029.9) is False
    assert len(runner.calls) == n
    assert cfg.ensure("can1", 125000, 100, now=1030.0) is True
    assert len(runner.calls) == 2 * n
    # Other interfaces are independent.
    assert cfg.ensure("can0", 125000, 100, now=1031.0) is True


def test_ensure_swallows_errors_and_still_rate_limits():
    runner = FakeRunner(fail_on="down")
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(up=False))
    assert cfg.ensure("can1", 125000, 100, now=0.0) is False
    calls = len(runner.calls)
    assert cfg.ensure("can1", 125000, 100, now=5.0) is False
    assert len(runner.calls) == calls


IP_TEXT = """\
5: can1: <NOARP,UP,LOWER_UP,ECHO> mtu 16 qdisc pfifo_fast state UP mode DEFAULT group default qlen 10
    link/can  promiscuity 0
    can state ERROR-ACTIVE restart-ms 100
          bitrate 125000 sample-point 0.875
"""


def test_parse_ip_text():
    s = lk.parse_ip_text(IP_TEXT)
    assert s == lk.LinkState(True, 125000, 100, "ERROR-ACTIVE")
    down = IP_TEXT.replace("<NOARP,UP,LOWER_UP,ECHO>", "<NOARP,ECHO>")
    assert lk.parse_ip_text(down).up is False
    assert lk.parse_ip_text("garbage") is None


def test_parse_ip_json():
    doc = [{"flags": ["NOARP", "UP"], "linkinfo": {"info_data": {
        "state": "BUS-OFF", "restart_ms": 100, "bittiming": {"bitrate": 125000}}}}]
    assert lk.parse_ip_json(json.dumps(doc)) == lk.LinkState(True, 125000, 100, "BUS-OFF")
    assert lk.parse_ip_json("not json") is None
    assert lk.parse_ip_json("[]") is None


def test_default_reader_falls_back_json_to_text():
    runner = FakeRunner(outputs={
        "ip -details -json link show can1": lk.CommandResult(1, "", "Option -json unknown"),
        "ip -details link show can1": lk.CommandResult(0, IP_TEXT, ""),
    })
    cfg = lk.LinkConfigurator(runner=runner)
    assert cfg.is_configured("can1", 125000) is True
    assert cfg.configure("can1", 125000) is False
    assert not any("set" in c for c in runner.calls)  # no reconfiguration


def test_default_reader_falls_back_to_sysfs(tmp_path):
    (tmp_path / "can1").mkdir()
    (tmp_path / "can1" / "flags").write_text("0x1091\n")
    runner = FakeRunner(fail_on="link show")
    cfg = lk.LinkConfigurator(runner=runner, sysfs_root=str(tmp_path))
    state = cfg.read_state("can1")
    assert state.up is True and state.bitrate is None
    # Unknown bitrate: must reconfigure.
    assert cfg.configure("can1", 125000) is True


def test_default_reader_nothing_available(tmp_path):
    cfg = lk.LinkConfigurator(runner=FakeRunner(fail_on="link show"), sysfs_root=str(tmp_path))
    assert cfg.read_state("can1") == lk.LinkState(up=False)


def test_default_runner_handles_missing_binary():
    res = lk.default_runner(["/nonexistent/definitely-not-here"])
    assert res.returncode != 0



def test_supervisor_does_not_open_refused_interface():
    from flatpack2.driver import SocketCanSupervisor

    runner = FakeRunner()
    cfg = lk.LinkConfigurator(runner=runner, reader=lambda i: lk.LinkState(True, 250000))
    opened = []

    class FakeTransport:
        ifname = "can1"

        def close(self):
            pass

        def open(self):
            opened.append(1)

    sup = SocketCanSupervisor(FakeTransport(), cfg, 125000, 100)
    assert sup.recover(0.0) is False
    assert opened == []


def test_default_runner_timeout_is_short_and_kills_hung_commands():
    import time
    assert lk.IP_TIMEOUT_S == 2.0
    start = time.monotonic()
    res = lk.default_runner(["sleep", "5"], timeout=0.2)
    assert res.returncode == 127 and "timed out" in res.stderr
    assert time.monotonic() - start < 2.0
