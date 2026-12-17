import json
import os
import select
import struct

import pytest
from flatpack2 import transport as t
from flatpack2.protocol import Frame

# --- pack / unpack ---------------------------------------------------------

def test_pack_sets_eff_flag_and_pads():
    raw = t.pack_frame(Frame(0x05FF4004, b"\x01\x02\x03"))
    assert len(raw) == 16
    can_id, dlc, data = struct.unpack("=IB3x8s", raw)
    assert can_id == 0x05FF4004 | t.CAN_EFF_FLAG
    assert dlc == 3
    assert data == b"\x01\x02\x03\x00\x00\x00\x00\x00"


def test_pack_rejects_bad_frames():
    with pytest.raises(ValueError):
        t.pack_frame(Frame(0x05000000, b"\x00" * 9))
    with pytest.raises(ValueError):
        t.pack_frame(Frame(0x20000000, b""))


def test_roundtrip_masks_eff_flag():
    f = Frame(0x0500BC02, b"\x6d\x30\x00")
    out = t.unpack_frame(t.pack_frame(f))
    assert out == f
    assert out.can_id & t.CAN_EFF_FLAG == 0


def _raw(can_id, data=b""):
    return struct.pack("=IB3x8s", can_id, len(data), data.ljust(8, b"\0"))


def test_unpack_drops_rtr_error_standard_and_short():
    assert t.unpack_frame(_raw(0x05000000 | t.CAN_EFF_FLAG | t.CAN_RTR_FLAG)) is None
    assert t.unpack_frame(_raw(t.CAN_ERR_FLAG | 0x40)) is None
    assert t.unpack_frame(_raw(0x123)) is None  # 11-bit
    assert t.unpack_frame(b"\x00" * 5) is None


def test_unpack_clamps_dlc():
    raw = struct.pack("=IB3x8s", 0x05000000 | t.CAN_EFF_FLAG, 15, b"12345678")
    assert t.unpack_frame(raw).data == b"12345678"


def test_error_frame_detection_and_description():
    raw = _raw(t.CAN_ERR_FLAG | 0x40)
    assert t.is_error_frame(raw)
    assert not t.is_error_frame(_raw(0x05000000 | t.CAN_EFF_FLAG))
    names = t.describe_error_frame(0x04 | 0x40, b"\x00\x04\x00")
    assert "bus-off" in names and "controller" in names and "ctrl:rx-warning" in names


def test_filter_payload():
    can_id, mask = struct.unpack("=II", t.build_filters())
    assert can_id == 0x05000000 | t.CAN_EFF_FLAG
    assert mask == 0x1F000000 | t.CAN_EFF_FLAG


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
    assert t.resolve_interface("can1", str(sysfs[0])) == "can1"
    assert t.resolve_interface(" vcan0 ") == "vcan0"


def test_resolve_empty():
    with pytest.raises(t.TransportError):
        t.resolve_interface("")
    with pytest.raises(t.TransportError):
        t.resolve_interface("driver:")


def test_resolve_driver_single_match(sysfs):
    root, _drivers = sysfs
    _mk_if(root, "can0", driver="m_can")
    _mk_if(root, "can1", driver="gs_usb")
    _mk_if(root, "eth0", type_=1, driver="gs_usb")  # not CAN: skipped
    _mk_if(root, "lo", type_=772)
    assert t.resolve_interface("driver:gs_usb", str(root)) == "can1"


def test_resolve_driver_zero_matches(sysfs):
    root, _drivers = sysfs
    _mk_if(root, "can0", driver="m_can")
    with pytest.raises(t.TransportError, match="no CAN interface"):
        t.resolve_interface("driver:slcan", str(root))


def test_resolve_driver_multiple_matches(sysfs):
    root, _drivers = sysfs
    _mk_if(root, "can0", driver="gs_usb")
    _mk_if(root, "can1", driver="gs_usb")
    with pytest.raises(t.TransportError, match="multiple") as ei:
        t.resolve_interface("driver:gs_usb", str(root))
    assert "can0" in str(ei.value) and "can1" in str(ei.value)


def test_resolve_missing_root(tmp_path):
    with pytest.raises(t.TransportError):
        t.resolve_interface("driver:gs_usb", str(tmp_path / "nope"))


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
            return t.CommandResult(2, "", "boom")
        return self.outputs.get(key, t.CommandResult(0, "", ""))


def test_configure_runs_down_set_up():
    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(up=False))
    assert cfg.configure("can1", 125000, 100) is True
    assert runner.calls == [
        ["ip", "link", "set", "can1", "down"],
        ["ip", "link", "set", "can1", "type", "can", "bitrate", "125000", "restart-ms", "100"],
        ["ip", "link", "set", "can1", "up"],
    ]


def test_configure_idempotent_when_matching_and_up():
    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(True, 125000))
    assert cfg.configure("can1", 125000) is False
    assert runner.calls == []


@pytest.mark.parametrize("state", [
    t.LinkState(False, 250000),
    t.LinkState(False, 125000),
    t.LinkState(True, None),
    t.LinkState(True, 125000, None, "BUS-OFF"),
])
def test_configure_reconfigures_when_mismatch(state):
    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: state)
    assert cfg.configure("can1", 125000) is True
    assert len(runner.calls) == 3


def test_configure_refuses_up_at_other_bitrate():
    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner,
                             reader=lambda i: t.LinkState(True, 250000, 100, "ERROR-ACTIVE"))
    with pytest.raises(t.LinkRefused, match="UP at 250000"):
        cfg.configure("can1", 125000)
    assert runner.calls == []          # touched nothing


def test_configure_forced_reconfigures_up_at_other_bitrate(caplog):
    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(True, 250000),
                             force_reconfigure=True)
    assert cfg.configure("can1", 125000) is True
    assert len(runner.calls) == 3
    assert "250000" in caplog.text


def test_configure_ok_when_down_even_at_other_bitrate():
    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(False, 250000))
    assert cfg.configure("can1", 125000) is True


def test_ensure_refusal_is_logged_and_flagged(caplog):
    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(True, 250000))
    assert cfg.ensure("can1", 125000, 100, now=0.0) is False
    assert cfg.is_refused("can1") and runner.calls == []
    assert "Refusing to configure can1" in caplog.text
    # Once the link is down (or fixed) the flag clears.
    cfg2 = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(False))
    cfg2._refused.add("can1")
    assert cfg2.ensure("can1", 125000, 100, now=0.0) is True
    assert not cfg2.is_refused("can1")


def test_configure_failure_raises():
    runner = FakeRunner(fail_on="type can")
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(up=False))
    with pytest.raises(t.TransportError, match="boom"):
        t.LinkConfigurator.configure(cfg, "can1", 125000)
    assert len(runner.calls) == 2  # never brought up


def test_ensure_rate_limited():
    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(up=False))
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
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(up=False))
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
    s = t.parse_ip_text(IP_TEXT)
    assert s == t.LinkState(True, 125000, 100, "ERROR-ACTIVE")
    down = IP_TEXT.replace("<NOARP,UP,LOWER_UP,ECHO>", "<NOARP,ECHO>")
    assert t.parse_ip_text(down).up is False
    assert t.parse_ip_text("garbage") is None


def test_parse_ip_json():
    doc = [{"flags": ["NOARP", "UP"], "linkinfo": {"info_data": {
        "state": "BUS-OFF", "restart_ms": 100, "bittiming": {"bitrate": 125000}}}}]
    assert t.parse_ip_json(json.dumps(doc)) == t.LinkState(True, 125000, 100, "BUS-OFF")
    assert t.parse_ip_json("not json") is None
    assert t.parse_ip_json("[]") is None


def test_default_reader_falls_back_json_to_text():
    runner = FakeRunner(outputs={
        "ip -details -json link show can1": t.CommandResult(1, "", "Option -json unknown"),
        "ip -details link show can1": t.CommandResult(0, IP_TEXT, ""),
    })
    cfg = t.LinkConfigurator(runner=runner)
    assert cfg.is_configured("can1", 125000) is True
    assert cfg.configure("can1", 125000) is False
    assert not any("set" in c for c in runner.calls)  # no reconfiguration


def test_default_reader_falls_back_to_sysfs(tmp_path):
    (tmp_path / "can1").mkdir()
    (tmp_path / "can1" / "flags").write_text("0x1091\n")
    runner = FakeRunner(fail_on="link show")
    cfg = t.LinkConfigurator(runner=runner, sysfs_root=str(tmp_path))
    state = cfg.read_state("can1")
    assert state.up is True and state.bitrate is None
    # Unknown bitrate: must reconfigure.
    assert cfg.configure("can1", 125000) is True


def test_default_reader_nothing_available(tmp_path):
    cfg = t.LinkConfigurator(runner=FakeRunner(fail_on="link show"), sysfs_root=str(tmp_path))
    assert cfg.read_state("can1") == t.LinkState(up=False)


def test_default_runner_handles_missing_binary():
    res = t.default_runner(["/nonexistent/definitely-not-here"])
    assert res.returncode != 0


# --- LoopbackPair ----------------------------------------------------------

def _readable(end):
    r, _, _ = select.select([end.fileno()], [], [], 0)
    return bool(r)


def test_loopback_delivers_in_order_both_ways():
    pair = t.LoopbackPair()
    d, s = pair
    f1, f2, f3 = Frame(0x05000001, b"a"), Frame(0x05000002, b"b"), Frame(0x05000003, b"c")
    assert d.send(f1) and d.send(f2)
    assert s.send(f3)
    assert s.recv_all() == [f1, f2]
    assert d.recv_all() == [f3]
    assert s.recv_all() == [] and d.recv_all() == []
    pair.close()


def test_loopback_fileno_readable_until_drained():
    d, s = t.LoopbackPair()
    assert d.fileno() != s.fileno()
    assert not _readable(s)
    d.send(Frame(0x05000001, b""))
    assert _readable(s)
    assert not _readable(d)  # sender's own end is not woken
    s.recv_all()
    assert not _readable(s)


def test_loopback_many_frames_wakeup_drained():
    d, s = t.LoopbackPair(max_queue=100000)
    for i in range(5000):
        assert d.send(Frame(0x05000000 | i, b""))
    assert _readable(s)
    assert len(s.recv_all()) == 5000
    assert not _readable(s)


def test_loopback_queue_limit_returns_false():
    d, s = t.LoopbackPair(max_queue=2)
    assert d.send(Frame(0x05000001, b""))
    assert d.send(Frame(0x05000002, b""))
    assert d.send(Frame(0x05000003, b"")) is False
    assert len(s.recv_all()) == 2


def test_loopback_validates_frames_and_close():
    pair = t.LoopbackPair()
    d, s = pair
    with pytest.raises(ValueError):
        d.send(Frame(0x05000000, b"\x00" * 9))
    s.close()
    assert d.send(Frame(0x05000001, b"")) is False
    with pytest.raises(t.TransportError):
        s.recv_all()
    with pytest.raises(t.TransportError):
        s.open()
    pair.close()  # idempotent


# --- SocketCanTransport (no hardware) --------------------------------------

def test_socketcan_requires_bitrate_to_configure():
    with pytest.raises(ValueError):
        t.SocketCanTransport("can1", configure_link=True)


def test_socketcan_not_open_errors():
    tr = t.SocketCanTransport("can1")
    with pytest.raises(t.TransportError):
        tr.send(Frame(0x05000000, b""))
    with pytest.raises(t.TransportError):
        tr.recv_all()
    with pytest.raises(t.TransportError):
        tr.fileno()
    tr.close()


def test_is_link_up(tmp_path):
    (tmp_path / "can1").mkdir()
    tr = t.SocketCanTransport("can1", sysfs_root=str(tmp_path))
    assert tr.is_link_up() is False
    for state, expected in (("up", True), ("unknown", True), ("down", False)):
        (tmp_path / "can1" / "operstate").write_text(state + "\n")
        assert tr.is_link_up() is expected


class FakeSock:
    def __init__(self, send_exc=None):
        self.send_exc = send_exc
        self.sent = []

    def send(self, raw):
        if self.send_exc:
            raise self.send_exc
        self.sent.append(raw)


def _tr_with(sock, clock):
    tr = t.SocketCanTransport("can1", clock=clock)
    tr._sock = sock
    return tr


def test_send_full_returns_false_and_logs_rate_limited(caplog):
    import errno
    now = [0.0]
    tr = _tr_with(FakeSock(OSError(errno.ENOBUFS, "full")), lambda: now[0])
    f = Frame(0x05000000, b"")
    with caplog.at_level("WARNING", logger=t.__name__):
        assert tr.send(f) is False
        assert tr.send(f) is False
        now[0] = 9.0
        assert tr.send(f) is False
        assert len([r for r in caplog.records if "queue full" in r.message]) == 1
        now[0] = 10.5
        tr.send(f)
        assert len([r for r in caplog.records if "queue full" in r.message]) == 2


def test_send_errors_raise():
    import errno
    for code in (errno.ENETDOWN, errno.EIO):
        tr = _tr_with(FakeSock(OSError(code, "x")), lambda: 0.0)
        with pytest.raises(t.TransportError):
            tr.send(Frame(0x05000000, b""))


def test_send_ok():
    sock = FakeSock()
    tr = _tr_with(sock, lambda: 0.0)
    assert tr.send(Frame(0x05000001, b"\x01")) is True
    assert len(sock.sent) == 1


# --- optional vcan integration ---------------------------------------------

@pytest.mark.skipif(not os.path.exists("/sys/class/net/vcan0"), reason="no vcan0")
def test_vcan_roundtrip():
    a = t.SocketCanTransport("vcan0")
    b = t.SocketCanTransport("vcan0")
    a.open()
    b.open()
    try:
        f = Frame(0x05FF4004, b"\x01\x02\x03\x04")
        assert a.send(f)
        select.select([b.fileno()], [], [], 1.0)
        assert f in b.recv_all()
        # Non-class-0x05 traffic is filtered by the kernel.
        a.send(Frame(0x12000000, b"\x00"))
        select.select([b.fileno()], [], [], 0.1)
        assert b.recv_all() == []
    finally:
        a.close()
        b.close()


def test_supervisor_does_not_open_refused_interface():
    from flatpack2.driver import SocketCanSupervisor

    runner = FakeRunner()
    cfg = t.LinkConfigurator(runner=runner, reader=lambda i: t.LinkState(True, 250000))
    opened = []

    class FakeTransport:
        ifname = "can1"

        def close(self):
            pass

        def open(self):
            opened.append(1)

    sup = SocketCanSupervisor(FakeTransport(), cfg, 125000, 100, True)
    assert sup.recover(0.0) is False
    assert opened == []


def test_default_runner_timeout_is_short_and_kills_hung_commands():
    import time
    assert t.IP_TIMEOUT_S == 2.0
    start = time.monotonic()
    res = t.default_runner(["sleep", "5"], timeout=0.2)
    assert res.returncode == 127 and "timed out" in res.stderr
    assert time.monotonic() - start < 2.0
