"""Tests for flatpack2.shelf: ShelfManager driven with hand-built frames and a fake clock."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2"))

from flatpack2 import protocol as p
from flatpack2.protocol import Frame
from flatpack2.shelf import IdStore, ShelfConfig, ShelfManager

S1 = bytes.fromhex("193800123456")
S2 = bytes.fromhex("193800123457")
S3 = bytes.fromhex("193800123458")


# ---------------------------------------------------------------- helpers

def hello(serial):
    return Frame(0x05001234, b"\x1b" + serial + b"\x00")


def login_req(serial, uid=0):
    return Frame(0x05004400 | (uid << 16), serial + b"\x00\x00")


def status(uid, state=0x04, intake=28, i=12.5, v=53.5, vin=230, exhaust=41):
    ri = 0xFFFF if i is None else round(i * 10)
    rv = round(v * 100)
    data = bytes([intake, ri & 0xFF, ri >> 8, rv & 0xFF, rv >> 8, vin & 0xFF, vin >> 8, exhaust])
    return Frame(0x05000000 | (uid << 16) | 0x4000 | state, data)


def capability(uid, amps):
    r = round(amps * 10)
    return Frame(0x05000000 | (uid << 16) | 0x9C00, bytes([0x23, 1, 0, r & 0xFF, r >> 8]))


def alarm_bits(uid, kind, bits):
    return Frame(0x05000000 | (uid << 16) | 0xBFFC,
                 bytes([0x0E, 0x04 if kind == "warning" else 0x08, 0, bits & 0xFF, bits >> 8]))


def identity(uid, sel, payload):
    chunks = [payload[i:i + 5] for i in range(0, len(payload), 5)]
    n = len(chunks)
    out = []
    for k, c in enumerate(chunks):
        seq = n - k
        if k == 0:
            seq |= 0x80
        out.append(Frame(0x05000000 | (uid << 16) | 0xBC00, bytes([0x53, sel, seq]) + c))
    return out


def make(**kw):
    cfg = ShelfConfig(**kw)
    return ShelfManager(cfg, IdStore.in_memory()), cfg


def bring_up(m, serial, t=0.0, uid=None):
    """Hello -> login; then a status frame so the unit is online. Returns the id."""
    out = m.on_frame(hello(serial), t)
    assert out
    uid = m.units[serial].unit_id
    m.on_frame(status(uid), t)
    return uid


def sp(frame):
    """Decode a setpoint frame -> (current_a|None, measured, target, ovp)."""
    assert frame.can_id == 0x05FF4004
    d = frame.data
    vals = [d[i] | (d[i + 1] << 8) for i in range(0, 8, 2)]
    return (None if vals[0] == 0xFFFF else vals[0] / 10, vals[1] / 100, vals[2] / 100,
            vals[3] / 100)


def tick_frames(m, t, can_id=None):
    out = m.tick(t)
    return [f for f in out if can_id is None or f.can_id == can_id]


def settle(m, t0=0.0):
    """Run ticks until the startup enumeration prompts are used up; return the time."""
    for k in range(10):
        m.tick(t0 + k * 0.5)
    return t0 + 10 * 0.5


# ---------------------------------------------------------------- discovery / login

def test_hello_triggers_immediate_login_with_lowest_id():
    m, _ = make()
    out = m.on_frame(hello(S1), 0.0)
    assert out == [p.login(1, S1)]
    out = m.on_frame(hello(S2), 0.0)
    assert out == [p.login(2, S2)]
    assert m.units[S1].unit_id == 1 and m.units[S2].unit_id == 2
    assert m.units[S1].logged_in_at == 0.0


def test_login_request_discovery_and_garbage_ignored():
    m, _ = make()
    assert m.on_frame(Frame(0x12345678, b"\x00" * 8), 0.0) == []
    assert m.on_frame(Frame(0x05004400, b"\x01"), 0.0) == []  # short login request
    assert m.on_frame(login_req(S1, 0), 0.0) == [p.login(1, S1)]


def test_status_from_unknown_id_is_ignored():
    m, _ = make()
    assert m.on_frame(status(5), 0.0) == []
    assert m.units == {}


def test_reported_id_is_honoured():
    m, _ = make()
    assert m.on_frame(login_req(S1, 7), 0.0) == [p.login(7, S1)]
    assert m.units[S1].unit_id == 7
    # next new unit takes the lowest free id, not 8
    assert m.on_frame(hello(S2), 0.0) == [p.login(1, S2)]


def test_reported_id_conflict_allocates_another():
    m, _ = make()
    m.on_frame(login_req(S1, 3), 0.0)
    out = m.on_frame(login_req(S2, 3), 0.0)  # id 3 taken by S1
    assert out == [p.login(1, S2)]
    assert m.units[S1].unit_id == 3 and m.units[S2].unit_id == 1


def test_reported_id_out_of_range_ignored():
    m, _ = make()
    assert m.on_frame(login_req(S1, 0x40), 0.0) == []  # undecodable as a login request
    assert m.on_frame(hello(S1), 0.0) == [p.login(1, S1)]


def test_store_id_used_and_avoided_for_others():
    store = IdStore.in_memory()
    store.set(S1, 9)
    m = ShelfManager(ShelfConfig(), store)
    assert m.on_frame(hello(S2), 0.0) == [p.login(1, S2)]
    assert m.on_frame(hello(S1), 0.0) == [p.login(9, S1)]
    # lowest-free allocation skips ids reserved for absent serials
    store2 = IdStore.in_memory()
    store2.set(S1, 1)
    m2 = ShelfManager(ShelfConfig(), store2)
    assert m2.on_frame(hello(S2), 0.0) == [p.login(2, S2)]


def test_rediscovery_keeps_id():
    m, _ = make()
    m.on_frame(hello(S1), 0.0)
    assert m.on_frame(hello(S1), 20.0) == [p.login(1, S1)]
    assert len(m.units) == 1


def test_id_exhaustion():
    m, _ = make()
    for i in range(63):
        serial = bytes([0, 0, 0, 0, 0, i])
        assert m.on_frame(hello(serial), 0.0) != []
    assert m.on_frame(hello(S1), 0.0) == []


# ---------------------------------------------------------------- login refresh

def test_login_refresh_cadence():
    m, _ = make(enum_startup_count=0, enum_interval_s=1e9)
    m.on_frame(hello(S1), 0.0)
    logins = lambda t: [f for f in m.tick(t) if f.can_id == 0x05004804]  # noqa: E731
    assert logins(1.0) == [] and logins(4.9) == []
    assert logins(5.0) == [p.login(1, S1)]
    assert logins(9.9) == []
    assert logins(10.0) == [p.login(1, S1)]


def test_login_stops_for_units_long_gone():
    m, _ = make(enum_startup_count=0, enum_interval_s=1e9)
    m.on_frame(hello(S1), 0.0)
    m.on_frame(status(1), 0.0)
    assert any(f.can_id == 0x05004804 for f in m.tick(55.0))
    assert not any(f.can_id == 0x05004804 for f in m.tick(61.0))
    assert not any(f.can_id == 0x05004804 for f in m.tick(100.0))
    # sighting again resumes immediately
    assert m.on_frame(hello(S1), 120.0) == [p.login(1, S1)]


# ---------------------------------------------------------------- enumeration

def test_enumeration_cadence():
    m, _ = make()
    enum = p.enumeration_prompt()
    times = [t * 0.1 for t in range(0, 400)]
    sent = [round(t, 1) for t in times if enum in m.tick(t)]
    assert sent[:3] == [0.0, 0.5, 1.0]
    assert sent[3:] == [31.0]  # 30 s after the last startup prompt


def test_enumeration_second_cycle():
    m, _ = make()
    enum = p.enumeration_prompt()
    sent = [t for t in range(0, 100) if enum in m.tick(float(t))]
    assert sent == [0, 1, 2, 32, 62, 92]


# ---------------------------------------------------------------- setpoint

def online_shelf(n=2, **kw):
    kw.setdefault("enum_startup_count", 0)
    kw.setdefault("enum_interval_s", 1e9)
    m, cfg = make(**kw)
    serials = [S1, S2, S3][:n]
    for s in serials:
        bring_up(m, s)
    return m, cfg


def test_no_setpoint_before_set_output():
    m, _ = online_shelf(1)
    assert tick_frames(m, 1.0, 0x05FF4004) == []


def test_no_setpoint_without_logged_in_unit():
    m, _ = make(enum_startup_count=0)
    m.set_output(52.0, 10.0)
    assert tick_frames(m, 1.0, 0x05FF4004) == []


def test_setpoint_split_and_cadence():
    m, cfg = online_shelf(2)
    m.set_output(52.0, 40.0)
    f = tick_frames(m, 1.0, 0x05FF4004)
    assert len(f) == 1
    assert sp(f[0]) == (20.0, 53.5, 52.0, cfg.ovp_voltage_v)
    assert tick_frames(m, 1.5, 0x05FF4004) == []
    assert len(tick_frames(m, 2.0, 0x05FF4004)) == 1


def test_setpoint_capability_cap_uses_minimum():
    m, _ = online_shelf(2)
    m.on_frame(capability(1, 25.5), 0.0)
    m.on_frame(capability(2, 42.2), 0.0)
    m.set_output(52.0, 100.0)
    cur, *_ = sp(tick_frames(m, 1.0, 0x05FF4004)[0])
    assert cur == 25.5
    m.set_output(52.0, 30.0)
    cur, *_ = sp(tick_frames(m, 2.0, 0x05FF4004)[0])
    assert cur == 15.0


def test_capability_out_of_range_ignored():
    m, _ = online_shelf(1)
    m.on_frame(capability(1, 0.5), 0.0)
    m.on_frame(capability(1, 99.0), 0.0)
    assert m.units[S1].capability_a is None


def test_setpoint_total_none():
    m, _ = online_shelf(1, max_unit_current_a=41.7)
    m.set_output(52.0, None)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[0] == 41.7
    m2, _ = online_shelf(1, allow_unlimited_current=True)
    m2.set_output(52.0, None)
    assert sp(tick_frames(m2, 1.0, 0x05FF4004)[0])[0] is None


def test_setpoint_zero_current_and_invalid_current():
    m, _ = online_shelf(1)
    m.set_output(50.0, 0.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[0] == 0.0
    m.set_output(50.0, -5.0)
    assert sp(tick_frames(m, 2.0, 0x05FF4004)[0])[0] == 0.0
    m.set_output(50.0, float("nan"))
    assert sp(tick_frames(m, 3.0, 0x05FF4004)[0])[0] == 0.0


def test_max_voltage_clamped(caplog):
    m, cfg = online_shelf(1)
    m.set_output(60.0, 10.0)
    _, _, target, ovp = sp(tick_frames(m, 1.0, 0x05FF4004)[0])
    assert target == cfg.max_voltage_v and ovp == cfg.ovp_voltage_v
    assert "clamping" in caplog.text


def test_invalid_voltage_refused():
    m, _ = online_shelf(1)
    m.set_output(52.0, 10.0)
    for bad in (float("nan"), float("inf"), -1.0):
        m.set_output(bad, 10.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[2] == 52.0


def test_measured_v_is_median_of_fresh_else_target():
    m, _ = online_shelf(3)
    m.on_frame(status(1, v=52.0), 0.0)
    m.on_frame(status(2, v=53.0), 0.0)
    m.on_frame(status(3, v=60.0), 0.0)
    m.set_output(51.0, 30.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[1] == 53.0
    # all stale: falls back to the target
    m.set_output(51.0, 30.0)
    out = tick_frames(m, 10.0, 0x05FF4004)
    assert sp(out[0])[1] == 51.0


def test_none_voltage_excluded_from_median():
    m, _ = online_shelf(2)
    m.on_frame(status(1, v=52.0), 0.0)
    m.on_frame(status(2, v=65.0 + 6), 0.0)  # > 70 V -> None
    assert m.units[S2].voltage_v is None
    m.set_output(50.0, 10.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[1] == 52.0


# ---------------------------------------------------------------- staleness

def test_staleness_and_carrying_split():
    m, _ = online_shelf(2)
    m.set_output(52.0, 40.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[0] == 20.0
    m.on_frame(status(1), 3.9)  # only unit 1 stays fresh
    snap = m.snapshot(4.0)
    assert snap.online_count == 1 and snap.known_count == 2
    assert not m.units[S2].online
    assert sp(tick_frames(m, 4.0, 0x05FF4004)[0])[0] == 40.0
    m.on_frame(status(2), 4.1)
    assert m.snapshot(4.1).online_count == 2


def test_carrying_units_excludes_parked():
    m, _ = online_shelf(2)
    m.units[S2].parked = True
    m.set_output(52.0, 40.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[0] == 40.0
    assert [u.serial for u in m._carrying_units(1.0)] == [S1]


# ---------------------------------------------------------------- default voltage

def default_shelf(**kw):
    kw.setdefault("default_voltage_v", 48.0)
    kw.setdefault("enum_startup_count", 0)
    kw.setdefault("enum_interval_s", 1e9)
    return make(**kw)


DEFAULT_FRAME = p.write_default_voltage(48.0)


def test_default_voltage_written_once_after_login():
    m, _ = default_shelf()
    assert DEFAULT_FRAME not in m.tick(0.0)  # nobody discovered
    m.on_frame(hello(S1), 1.0)
    assert DEFAULT_FRAME in m.tick(1.0)
    for t in range(2, 200):
        assert DEFAULT_FRAME not in m.tick(float(t))
        m.on_frame(status(1), float(t))


def test_default_voltage_not_resent_on_rediscovery_same_serial():
    m, _ = default_shelf()
    m.on_frame(hello(S1), 1.0)
    assert DEFAULT_FRAME in m.tick(1.0)
    m.on_frame(hello(S1), 40.0)
    assert DEFAULT_FRAME not in m.tick(40.0)


def test_default_voltage_new_serial_triggers_again_rate_limited_burst():
    m, _ = default_shelf()
    m.on_frame(hello(S1), 1.0)
    assert DEFAULT_FRAME in m.tick(1.0)
    m.on_frame(hello(S2), 20.0)
    m.on_frame(hello(S3), 20.0)
    assert m.tick(20.0).count(DEFAULT_FRAME) == 1  # burst -> one write
    assert DEFAULT_FRAME not in m.tick(21.0)


def test_default_voltage_rate_limit_defers_not_drops():
    m, _ = default_shelf()
    m.on_frame(hello(S1), 1.0)
    assert DEFAULT_FRAME in m.tick(1.0)
    m.on_frame(hello(S2), 3.0)
    assert DEFAULT_FRAME not in m.tick(3.0)   # within min interval
    assert DEFAULT_FRAME in m.tick(11.5)      # S2 still logged in (refreshed by tick)


def test_default_voltage_requires_logged_in_unit():
    m, _ = default_shelf()
    m.on_frame(hello(S1), 0.0)
    # login lapsed (never refreshed because no tick ran): nothing written
    assert DEFAULT_FRAME not in m.tick(100.0)


def test_default_voltage_validation(caplog):
    for bad in (43.0, 58.0, 54.0):  # below min, above 57.6, above max_voltage_v (53.5)
        m, _ = default_shelf(default_voltage_v=bad)
        m.on_frame(hello(S1), 0.0)
        out = m.tick(0.0)
        assert not any(f.can_id == 0x05009C00 and f.data[:3] == b"\x29\x15\x00" for f in out)
    m, _ = make(enum_startup_count=0)  # unset
    m.on_frame(hello(S1), 0.0)
    assert not any(f.data[:3] == b"\x29\x15\x00" for f in m.tick(0.0))


# ---------------------------------------------------------------- polling

def test_frame_budget_per_tick():
    m, _ = default_shelf()
    for i in range(8):
        bring_up(m, bytes([0, 0, 0, 0, 0, i]))
    m.set_output(52.0, 40.0)
    t = 0.0
    seen = []
    for _ in range(200):
        out = m.tick(t)
        assert len(out) <= 4
        seen.extend(out)
        for u in m.units.values():
            m.on_frame(status(u.unit_id), t)
        t += 0.1
    # eventually every unit got a login refresh despite the budget
    assert {f.can_id for f in seen if (f.can_id & 0xFFFFFF00) == 0x05004800}


def test_poll_one_per_tick_and_capability_then_identity():
    m, _ = online_shelf(1)
    out = [f for f in m.tick(0.0)]
    polls = [f for f in out if f.can_id in (0x05019C00, 0x0501BC00, 0x0501BFFC)]
    assert polls == [p.read_capability(1)]
    seen = []
    for k in range(1, 12):
        seen.extend(f for f in m.tick(k * 0.1) if f.can_id in (0x0501BC00, 0x0501BFFC))
    assert p.read_identity(1, 0x00) in seen
    assert p.read_identity(1, 0x04) in seen
    assert p.read_identity(1, 0x14) in seen and p.read_identity(1, 0x18) in seen
    assert p.read_identity(1, 0x1C) in seen
    assert p.read_warnings(1) in seen and p.read_alarms(1) in seen


def test_capability_repolled_every_30s_and_identity_stops_when_known():
    m, _ = online_shelf(1)
    for k in range(20):
        m.tick(k * 0.1)
        m.on_frame(status(1), k * 0.1)
    for sel, payload in ((0x00, b"FLATPACK2 48/2000 HE"), (0x04, b"241115.105"),
                         (0x14, b"\xe3\x07"), (0x18, b"\x05"), (0x1C, b"\x1f")):
        for fr in identity(1, sel, payload):
            m.on_frame(fr, 2.0)
    u = m.units[S1]
    assert (u.model, u.part_number, u.build_date) == ("FLATPACK2 48/2000 HE", "241115.105",
                                                      "2019-05-31")
    seen = []
    for k in range(20, 400):
        t = k * 0.1
        m.on_frame(status(1), t)
        seen.extend(m.tick(t))
    assert not [f for f in seen if f.data[:2] == b"\x50\x00"]
    caps = [f for f in seen if f == p.read_capability(1)]
    assert len(caps) >= 1  # re-polled around t=30 (and again at 60 beyond this window)


def test_identity_gives_up_after_max_attempts():
    m, _ = online_shelf(1, identity_max_attempts=2, identity_retry_s=1.0)
    seen = []
    for k in range(600):
        t = k * 0.1
        m.on_frame(status(1), t)
        seen.extend(m.tick(t))
    assert len([f for f in seen if f == p.read_identity(1, 0x04)]) == 2


def test_alarm_polling_faster_when_state_active_and_bits_cleared_on_recovery():
    m, _ = online_shelf(1)
    m.on_frame(status(1, state=0x08), 0.0)
    m.on_frame(alarm_bits(1, "warning", 0x80), 0.0)
    m.on_frame(alarm_bits(1, "alarm", 0x20), 0.0)
    assert m.units[S1].warning_bits == 0x80 and m.units[S1].alarm_bits == 0x20
    seen = []
    for k in range(0, 200):
        t = k * 0.1
        m.on_frame(status(1, state=0x08), t)
        seen.extend(m.tick(t))
    assert len([f for f in seen if f == p.read_warnings(1)]) >= 3  # ~every 5 s over 20 s
    m.on_frame(status(1, state=0x04), 21.0)
    assert m.units[S1].warning_bits == 0 and m.units[S1].alarm_bits == 0


def test_poll_only_for_online_units():
    m, _ = make(enum_startup_count=0, enum_interval_s=1e9)
    m.on_frame(hello(S1), 0.0)  # discovered, no status yet
    assert [f for f in m.tick(0.0) if f.can_id in (0x05019C00, 0x0501BC00, 0x0501BFFC)] == []


def test_identity_chunks_ignored_for_unknown_unit_and_orphans():
    m, _ = online_shelf(1)
    for fr in identity(9, 0x00, b"FLATPACK2 48/2000 HE"):
        assert m.on_frame(fr, 0.0) == []
    chunks = identity(1, 0x00, b"FLATPACK2 48/2000 HE")
    m.on_frame(chunks[1], 0.0)  # orphan continuation
    assert m.units[S1].model is None


# ---------------------------------------------------------------- snapshot

def test_snapshot_empty():
    m, _ = make()
    s = m.snapshot(0.0)
    assert s.units == () and s.online_count == 0 and s.known_count == 0
    assert s.total_current_a is None and s.bus_voltage_v is None
    assert s.total_power_w is None and s.ac_input_v is None
    assert s.max_exhaust_c is None and s.worst_state is None
    assert s.total_capability_a is None and s.warning_bits == 0 and s.alarm_bits == 0


def test_snapshot_aggregation():
    m, _ = online_shelf(3)
    m.on_frame(status(1, i=10.0, v=52.0, vin=230, intake=20, exhaust=40), 1.0)
    m.on_frame(status(2, state=0x08, i=20.0, v=54.0, vin=240, intake=25, exhaust=50), 1.0)
    m.on_frame(status(3, i=5.0, v=53.0, vin=220, intake=22, exhaust=45), 1.0)
    m.on_frame(capability(1, 25.0), 1.0)
    m.on_frame(capability(2, 30.0), 1.0)
    m.on_frame(alarm_bits(1, "warning", 0x01), 1.0)
    m.on_frame(alarm_bits(2, "warning", 0x80), 1.0)
    m.on_frame(alarm_bits(3, "alarm", 0x200), 1.0)
    s = m.snapshot(1.5)
    assert s.online_count == 3 and s.known_count == 3 and s.logged_in_count == 3
    assert s.total_current_a == 35.0
    assert s.bus_voltage_v == 53.0
    assert s.total_power_w == 10 * 52 + 20 * 54 + 5 * 53
    assert s.ac_input_v == 230.0
    assert s.max_intake_c == 25 and s.max_exhaust_c == 50
    assert s.worst_state == p.STATE_WARNING
    assert s.warning_bits == 0x81 and s.alarm_bits == 0x200
    assert s.total_capability_a == 55.0
    assert [v.unit_id for v in s.units] == [1, 2, 3]
    assert s.units[1].state == p.STATE_WARNING


def test_snapshot_worst_state_ordering():
    m, _ = online_shelf(3)
    m.on_frame(status(1, state=0x10), 1.0)
    m.on_frame(status(2, state=0x0C), 1.0)
    m.on_frame(status(3, state=0x08), 1.0)
    assert m.snapshot(1.0).worst_state == p.STATE_ALARM


def test_snapshot_none_voltages_and_currents():
    m, _ = online_shelf(2)
    m.on_frame(status(1, v=80.0, i=None), 1.0)   # implausible V -> None; I FFFF -> None
    m.on_frame(status(2, v=52.0, i=8.0), 1.0)
    s = m.snapshot(1.0)
    assert s.bus_voltage_v == 52.0
    assert s.total_current_a == 8.0
    assert s.total_power_w == 8.0 * 52.0
    m.on_frame(status(2, v=80.0, i=8.0), 1.5)
    s = m.snapshot(1.5)
    assert s.bus_voltage_v is None and s.total_power_w is None
    assert s.units[1].voltage_v is None


def test_snapshot_excludes_stale_units_and_is_immutable():
    m, _ = online_shelf(2)
    m.on_frame(status(1, i=10.0), 5.0)
    s = m.snapshot(5.0)
    assert s.online_count == 1 and s.total_current_a == 10.0
    assert s.units[1].online is False
    try:
        s.online_count = 5  # type: ignore[misc]
    except AttributeError:
        pass
    else:
        raise AssertionError("snapshot must be frozen")


# ---------------------------------------------------------------- IdStore

def test_idstore_persistence_roundtrip(tmp_path):
    path = str(tmp_path / "sub" / "units.json")
    s = IdStore(path)
    assert s.get(S1) is None
    s.set(S1, 4)
    s.set(S2, 5)
    s2 = IdStore(path)
    assert s2.get(S1) == 4 and s2.get(S2) == 5
    assert json.load(open(path)) == {S1.hex(): 4, S2.hex(): 5}
    assert [f for f in os.listdir(os.path.dirname(path)) if f.endswith(".tmp")] == []


def test_idstore_set_unique_ids(tmp_path):
    s = IdStore(str(tmp_path / "u.json"))
    s.set(S1, 4)
    s.set(S2, 4)
    assert s.get(S1) is None and s.get(S2) == 4


def test_idstore_corrupt_and_invalid_entries(tmp_path):
    path = tmp_path / "units.json"
    path.write_text("{not json")
    s = IdStore(str(path))
    assert s.items() == {}
    s.set(S1, 2)  # recovers by overwriting
    assert IdStore(str(path)).get(S1) == 2
    path.write_text(json.dumps([1, 2]))
    assert IdStore(str(path)).items() == {}
    path.write_text(json.dumps({S1.hex(): 99, "zz": 1, "ZZZZZZZZZZZZ": 3, S2.hex(): True,
                                S3.hex(): 6}))
    assert IdStore(str(path)).items() == {S3.hex(): 6}


def test_idstore_missing_file_and_in_memory(tmp_path):
    assert IdStore(str(tmp_path / "nope.json")).items() == {}
    s = IdStore.in_memory()
    s.set(S1, 3)
    assert s.get(S1) == 3


def test_idstore_unwritable_path_does_not_raise(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    s = IdStore(str(blocker / "units.json"))  # parent is a file
    s.set(S1, 3)
    assert s.get(S1) == 3


def test_manager_persists_ids_across_restart(tmp_path):
    path = str(tmp_path / "units.json")
    m = ShelfManager(ShelfConfig(), IdStore(path))
    m.on_frame(hello(S1), 0.0)
    m.on_frame(hello(S2), 0.0)
    m2 = ShelfManager(ShelfConfig(), IdStore(path))
    assert m2.on_frame(hello(S2), 0.0) == [p.login(2, S2)]
    assert m2.on_frame(hello(S1), 0.0) == [p.login(1, S1)]
