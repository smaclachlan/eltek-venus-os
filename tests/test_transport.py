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


def test_bus_off_logged_once_then_healthy_again(caplog):
    import struct
    now = [0.0]
    busoff = struct.pack("=IB3x8s", t.CAN_ERR_FLAG | 0x040, 8, bytes(8))
    good = t.pack_frame(Frame(0x05000000, b"\x01"))

    class Sock:
        def __init__(self):
            self.queue = []

        def recv(self, n):
            if not self.queue:
                raise BlockingIOError
            return self.queue.pop(0)

    sock = Sock()
    tr = _tr_with(sock, lambda: now[0])
    with caplog.at_level("INFO", logger=t.__name__):
        for i in range(5):
            now[0] = i * 30.0
            sock.queue.append(busoff)
            tr.recv_all()
        assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 1
        sock.queue.append(good)
        assert len(tr.recv_all()) == 1
        assert [r.levelname for r in caplog.records].count("INFO") == 1
        assert "healthy again" in caplog.records[-1].getMessage()
