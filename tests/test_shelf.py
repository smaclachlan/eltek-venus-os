"""Tests for flatpack2.shelf: ShelfManager driven with hand-built frames and a fake clock."""
import json
import os
import sys

import pytest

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


WALL0 = 1.8e9   # a plausible wall clock; tests run on simulated seconds from here


class TimedManager(ShelfManager):
    """ShelfManager whose wall clock follows the ``now`` last passed in."""

    def __init__(self, cfg, store, **kw):
        self._t = 0.0
        super().__init__(cfg, store, wall_clock=lambda: WALL0 + self._t, **kw)

    def tick(self, now, send=None):
        self._t = now
        # Default to an always-successful send so EEPROM writes are produced.
        return super().tick(now, send or (lambda f: True))

    def on_frame(self, frame, now):
        self._t = now
        return super().on_frame(frame, now)

    def snapshot(self, now):
        self._t = now
        return super().snapshot(now)


def make(**kw):
    # Most tests are not about the strict fail-safe settle rules (tested in
    # their own section below), so those default to "no wait" here.
    kw.setdefault("failsafe_min_refreshes", 0)
    kw.setdefault("failsafe_min_logged_in_s", 0.0)
    cfg = ShelfConfig(**kw)
    return TimedManager(cfg, IdStore.in_memory()), cfg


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


def test_reported_id_is_ignored_and_unit_logged_in_with_our_id():
    # Upstream register_rectifier logs the unit in at OUR slot address
    # (0x05004800 | slot*4) whatever address it reported, which reassigns it.
    m, _ = make()
    out = m.on_frame(login_req(S1, 7), 0.0)
    assert out == [p.login(1, S1)]            # logged in (not dropped), with OUR id
    assert out[0].can_id == 0x05004804
    assert m.units[S1].unit_id == 1
    assert m.on_frame(hello(S2), 0.0) == [p.login(2, S2)]
    assert 7 not in m._by_id


def test_reported_id_conflict_is_irrelevant():
    m, _ = make()
    m.on_frame(login_req(S1, 3), 0.0)
    out = m.on_frame(login_req(S2, 3), 0.0)   # both report 3: we hand out 1 and 2
    assert out == [p.login(2, S2)]
    assert m.units[S1].unit_id == 1 and m.units[S2].unit_id == 2


def test_unit_reporting_other_id_ends_up_addressable_at_ours():
    m, _ = make()
    m.on_frame(login_req(S1, 9), 0.0)
    # its status at the (old) reported address is not ours; at our id it is
    m.on_frame(status(9), 0.1)
    assert m.units[S1].last_status_at is None
    m.on_frame(status(1), 0.2)
    assert m.units[S1].last_status_at == 0.2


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
    assert sent[:3] == [4.0, 5.5, 7.0]   # 4 s delay, then 3 prompts 1.5 s apart
    assert sent[3:] == [37.0]            # then every 30 s


def test_enumeration_second_cycle():
    m, _ = make()
    enum = p.enumeration_prompt()
    sent = [t / 2 for t in range(0, 200) if enum in m.tick(t / 2)]
    assert sent == [4.0, 5.5, 7.0, 37.0, 67.0, 97.0]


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
    assert sp(f[0]) == (20.0, 52.0, 52.0, cfg.ovp_voltage_v)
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
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[0] == 0.1    # floored, never 0
    m.set_output(50.0, -5.0)
    assert sp(tick_frames(m, 2.0, 0x05FF4004)[0])[0] == 0.1
    m.set_output(50.0, float("nan"))
    assert sp(tick_frames(m, 3.0, 0x05FF4004)[0])[0] == 0.1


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


def test_field2_is_target_not_measured():
    # Upstream sends the TARGET in the "measured" field (field 2).
    m, _ = online_shelf(3)
    m.on_frame(status(1, v=52.0), 0.0)
    m.on_frame(status(2, v=53.0), 0.0)
    m.on_frame(status(3, v=60.0), 0.0)
    m.set_output(51.0, 30.0)
    cur, f2, f3, _ = sp(tick_frames(m, 1.0, 0x05FF4004)[0])
    assert f2 == 51.0 and f3 == 51.0
    # also with every unit stale or reporting garbage
    m.on_frame(status(2, v=71.0), 9.0)
    m.set_output(49.5, 30.0)
    out = tick_frames(m, 10.0, 0x05FF4004)
    assert sp(out[0])[1] == 49.5


def test_tiny_current_share_is_floored_in_the_frame():
    m, _ = online_shelf(2)
    m.set_output(52.0, 0.05)        # 0.025 A each
    f = tick_frames(m, 1.0, 0x05FF4004)[0]
    assert sp(f)[0] == 0.1 and f.data[:2] == b"\x01\x00"


def test_output_voltage_floor_43_7():
    m, _ = online_shelf(1)
    m.set_output(43.5, 10.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[2] == 43.7
    m.set_output(20.0, 10.0)
    assert sp(tick_frames(m, 2.0, 0x05FF4004)[0])[1:3] == (43.7, 43.7)


# ---------------------------------------------------------------- staleness

def test_staleness_and_carrying_split():
    m, _ = online_shelf(2)
    m.set_output(52.0, 40.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[0] == 20.0
    m.on_frame(status(1), 3.9)  # only unit 1 stays fresh
    snap = m.snapshot(4.0)
    assert snap.online_count == 1 and snap.known_count == 2
    assert not m.units[S2].online
    # the stale unit is still logged in, so the divisor stays 2: a brief
    # status gap must not raise the per-unit share above the total
    assert sp(tick_frames(m, 4.0, 0x05FF4004)[0])[0] == 20.0
    m.on_frame(status(2), 4.1)
    assert m.snapshot(4.1).online_count == 2


def test_divisor_counts_logged_in_unparked_units():
    m, _ = online_shelf(3)
    m.set_output(52.0, 30.0)
    assert sp(tick_frames(m, 1.0, 0x05FF4004)[0])[0] == 10.0
    m.units[S3].parked = True                     # parked: out of the divisor
    assert sp(tick_frames(m, 2.0, 0x05FF4004)[0])[0] == 15.0
    m.units[S3].parked = False
    m.units[S3].logged_in_at = -100.0             # login lapsed: out of the divisor
    assert sp(tick_frames(m, 3.0, 0x05FF4004)[0])[0] == 15.0


def test_divisor_drops_a_unit_silent_longer_than_login_valid_s():
    m, _ = online_shelf(2)
    m.set_output(52.0, 40.0)
    m.on_frame(status(1), 0.5)
    m.on_frame(status(2), 0.5)
    for t in (3.0, 6.0, 9.0, 12.0):               # unit 2 goes silent; unit 1 keeps reporting
        m.on_frame(status(1), t)
        m.tick(t)                                 # logins keep being refreshed for both
    assert m._is_logged_in(m.units[S2], 12.0)
    assert len(m._carrying_units(12.4)) == 2      # 11.9 s since its last status: counted
    m.on_frame(status(1), 13.0)
    assert [u.serial for u in m._carrying_units(13.0)] == [S1]       # 12.5 s > login_valid_s
    assert sp(tick_frames(m, 14.0, 0x05FF4004)[0])[0] == 40.0
    m.on_frame(status(2), 14.5)                   # it speaks again: counted again
    assert sp(tick_frames(m, 15.5, 0x05FF4004)[0])[0] == 20.0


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
    assert DEFAULT_FRAME not in m.tick(1.0)  # no status yet: not settled
    m.on_frame(status(1), 1.0)
    assert DEFAULT_FRAME in m.tick(1.0)
    for t in range(2, 200):
        assert DEFAULT_FRAME not in m.tick(float(t))
        m.on_frame(status(1), float(t))


def test_default_voltage_not_resent_on_rediscovery_same_serial():
    m, _ = default_shelf()
    m.on_frame(hello(S1), 1.0)
    m.on_frame(status(1), 1.0)
    assert DEFAULT_FRAME in m.tick(1.0)
    m.on_frame(hello(S1), 40.0)
    m.on_frame(status(1), 40.0)
    assert DEFAULT_FRAME not in m.tick(40.0)


def test_default_voltage_new_serial_triggers_again_rate_limited_burst():
    m, _ = default_shelf()
    m.on_frame(hello(S1), 1.0)
    m.on_frame(status(1), 1.0)
    assert DEFAULT_FRAME in m.tick(1.0)
    m.on_frame(hello(S2), 20.0)
    m.on_frame(hello(S3), 20.0)
    for uid in (1, 2, 3):
        m.on_frame(status(uid), 20.0)
    assert m.tick(20.0).count(DEFAULT_FRAME) == 1  # burst -> one write
    assert DEFAULT_FRAME not in m.tick(21.0)


def test_default_voltage_rate_limit_defers_not_drops():
    m, _ = default_shelf()
    m.on_frame(hello(S1), 1.0)
    m.on_frame(status(1), 1.0)
    assert DEFAULT_FRAME in m.tick(1.0)
    m.on_frame(hello(S2), 3.0)
    m.on_frame(status(1), 3.0)
    m.on_frame(status(2), 3.0)
    assert DEFAULT_FRAME not in m.tick(3.0)   # within min interval
    m.on_frame(status(1), 11.4)
    m.on_frame(status(2), 11.4)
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
    assert json.load(open(path)) == {
        "version": 4, "eeprom_write_times": [], "eeprom_lifetime_writes": 0,
        "eeprom_invalid_clock_writes": 0,
        "units": {S1.hex(): {"id": 4}, S2.hex(): {"id": 5}}}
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


# ---------------------------------------------------------------- phase 2: parking

def run_shelf(m, t0, t1, step=0.1, feed=True, log=None):
    """Tick from t0 to t1, feeding fresh status frames; returns [(t, frame)]."""
    out = []
    t = t0
    while t < t1 - 1e-9:
        if feed:
            for u in m.units.values():
                m.on_frame(status(u.unit_id, i=0.0 if u.parked else 12.5), t)
        out.extend((t, f) for f in m.tick(t, lambda f: True))
        t = round(t + step, 6)
    return out


def is_park(f, uid=None):
    return ((f.can_id & 0xFF00FFFF) == 0x0500AC02 and f.data[3:5] != b"\x00\x00"
            and (uid is None or (f.can_id >> 16) & 0xFF == uid))


def is_release(f, uid=None):
    return ((f.can_id & 0xFF00FFFF) == 0x0500AC02 and f.data[3:5] == b"\x00\x00"
            and (uid is None or (f.can_id >> 16) & 0xFF == uid))


def is_default_write(f):
    return f.can_id == 0x05009C00 and f.data[:3] == b"\x29\x15\x00"


def test_park_keepalive_cadence():
    m, _ = online_shelf(2)
    m.set_output(43.5, 0.0)
    m.set_parked(True)
    out = run_shelf(m, 0.0, 12.0)
    for uid in (1, 2):
        ts = [t for t, f in out if is_park(f, uid)]
        assert ts[0] <= 0.2
        gaps = [b - a for a, b in zip(ts, ts[1:])]
        assert gaps and all(3.4 <= g <= 3.7 for g in gaps)
    assert not [1 for _, f in out if is_release(f)]
    assert all(u.parked for u in m.units.values())
    assert p.decode_command(next(f for _, f in out if is_park(f))).voltage_v == 45.6


def test_release_repeats_three_times_one_second_apart():
    m, _ = online_shelf(1)
    m.set_parked(True)
    run_shelf(m, 0.0, 2.0)
    m.set_parked(False)
    assert not m.units[S1].parked
    out = run_shelf(m, 2.0, 8.0)
    rel = [t for t, f in out if is_release(f, 1)]
    assert len(rel) == 3
    assert [round(b - a, 1) for a, b in zip(rel, rel[1:])] == [1.0, 1.0]
    assert not [1 for _, f in out if is_park(f)]


def test_set_parked_false_without_park_sends_no_release():
    m, _ = online_shelf(1)
    m.set_parked(False)
    assert not [1 for _, f in run_shelf(m, 0.0, 5.0) if is_release(f)]


def test_parked_units_excluded_from_current_split_but_setpoints_continue():
    m, _ = online_shelf(2)
    m.set_output(43.5, 40.0)
    m.set_parked(True)
    out = run_shelf(m, 0.0, 5.0)
    sps = [f for _, f in out if f.can_id == 0x05FF4004]
    assert len(sps) >= 4                       # logins stay alive
    assert m._carrying_units(5.0) == []
    m.units[S1].parked = False                 # one unit back
    assert [u.serial for u in m._carrying_units(5.0)] == [S1]
    out = run_shelf(m, 5.0, 7.0)
    assert sp(next(f for _, f in out if f.can_id == 0x05FF4004))[0] == 40.0


def test_park_confirmed_by_ack_and_by_current_evidence():
    m, _ = online_shelf(2)
    m.set_parked(True)
    run_shelf(m, 0.0, 1.0, feed=False)
    assert not m.units[S1].park_confirmed
    # unit 1: ack
    m.on_frame(Frame(0x0501AC00, bytes([0x33, 0x05, 0x00, 0x01, 0xC8, 1, 1])), 1.0)
    assert m.units[S1].park_confirmed and m.units[S1].parked
    # unit 2: ~0 A, state alternating
    m.on_frame(status(2, state=0x10, i=0.0), 1.0)
    assert not m.units[S2].park_confirmed
    m.on_frame(status(2, state=0x04, i=0.0), 1.1)
    assert m.units[S2].park_confirmed
    snap = m.snapshot(1.2)
    assert all(v.parked and v.park_confirmed for v in snap.units)


def test_park_without_ack_or_evidence_is_not_a_failure_and_not_confirmed():
    m, _ = online_shelf(1)
    m.set_parked(True)
    m.on_frame(status(1, state=0x04, i=12.5), 0.5)   # still carrying
    run_shelf(m, 0.0, 5.0, feed=False)
    u = m.units[S1]
    assert u.parked and not u.park_confirmed


def test_zero_volt_ack_does_not_confirm():
    m, _ = online_shelf(1)
    m.set_parked(True)
    m.on_frame(Frame(0x0501AC00, bytes([0x33, 0x05, 0x00, 0x00, 0x00, 1, 1])), 1.0)
    assert not m.units[S1].park_confirmed


def test_new_unit_while_parked_gets_parked():
    m, _ = online_shelf(1)
    m.set_parked(True)
    run_shelf(m, 0.0, 1.0)
    m.on_frame(hello(S2), 1.0)
    assert m.units[S2].parked
    out = run_shelf(m, 1.0, 2.0)
    assert [1 for _, f in out if is_park(f, m.units[S2].unit_id)]


# ---------------------------------------------------------------- phase 2: EEPROM default

def test_set_default_voltage_writes_on_change_only_and_none_never():
    m, _ = default_shelf()
    m.on_frame(hello(S1), 0.0)
    out = run_shelf(m, 0.0, 3.0)
    assert [f for _, f in out if is_default_write(f)] == [DEFAULT_FRAME]
    m.set_default_voltage(48.0)    # same value: nothing
    assert not [1 for _, f in run_shelf(m, 3.0, 20.0) if is_default_write(f)]
    m.set_default_voltage(50.0)
    out = run_shelf(m, 20.0, 25.0)
    assert [f for _, f in out if is_default_write(f)] == [p.write_default_voltage(50.0)]
    assert m.snapshot(25.0).eeprom_writes == 2
    m.set_default_voltage(None)
    assert not [1 for _, f in run_shelf(m, 25.0, 60.0) if is_default_write(f)]


def test_off_default_43_7_allowed_and_invalid_refused():
    m, _ = default_shelf(default_voltage_v=None)
    m.on_frame(hello(S1), 0.0)
    m.set_default_voltage(43.7)
    assert [f for _, f in run_shelf(m, 0.0, 2.0) if is_default_write(f)] == [
        p.write_default_voltage(43.7)]
    m.set_default_voltage(43.5)      # below the 43.7 V floor: refused
    m.set_default_voltage(54.0)
    assert not [1 for _, f in run_shelf(m, 2.0, 40.0) if is_default_write(f)]


def test_initial_eeprom_write_count():
    cfg = ShelfConfig(default_voltage_v=48.0, enum_startup_count=0,
                      failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
    m = TimedManager(cfg, IdStore.in_memory(), initial_eeprom_writes=5)
    m.on_frame(hello(S1), 0.0)
    run_shelf(m, 0.0, 2.0)
    assert m.snapshot(2.0).eeprom_writes == 6


def test_eeprom_budget_is_two_per_day_by_default():
    assert ShelfConfig().eeprom_write_budget_per_day == 4
    assert ShelfConfig().eeprom_lifetime_cap == 100


def test_eeprom_budget_skips_fifth_write_and_recovers(caplog):
    m, _ = default_shelf(default_write_min_interval_s=1.0)
    m.on_frame(hello(S1), 0.0)
    t = 0.0
    for k in range(4):
        m.set_default_voltage(44.0 + k)
        out = run_shelf(m, t, t + 3.0)
        assert [1 for _, f in out if is_default_write(f)], k
        t += 3.0
    assert m.snapshot(t).eeprom_writes == 4
    assert not m.snapshot(t).eeprom_budget_exceeded
    m.set_default_voltage(52.0)
    with caplog.at_level("ERROR"):
        out = run_shelf(m, t, t + 2 * 3600.0, step=10.0)   # logins stay alive via ticks
    assert not [1 for _, f in out if is_default_write(f)]
    assert m.snapshot(t + 100.0).eeprom_writes == 4
    assert m.snapshot(t + 100.0).eeprom_budget_exceeded
    errs = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errs) == 2                      # once per hour over 2 h
    # window rolls: the first writes are > 24 h old
    out = run_shelf(m, t + 2 * 3600.0, 86400.0 + 15.0, step=10.0)
    writes = [(tt, f) for tt, f in out if is_default_write(f)]
    assert len(writes) == 1 and writes[0][1] == p.write_default_voltage(52.0)
    now = 86400.0 + 15.0
    assert m.snapshot(now).eeprom_writes == 5
    assert not m.snapshot(now).eeprom_budget_exceeded


def test_lifetime_cap_blocks_101st_write_and_raises_flag(caplog):
    m, store = default_shelf(eeprom_write_budget_per_day=1000, default_write_min_interval_s=0.0)
    m.on_frame(hello(S1), 0.0)
    t = 0.0
    for k in range(100):
        m.set_default_voltage(43.7 + 0.08 * k)
        out = run_shelf(m, t, t + 2.0)
        assert [1 for _, f in out if is_default_write(f)], k
        t += 2.0
    assert m.id_store.lifetime_writes == 100
    assert not m.snapshot(t).eeprom_budget_exceeded
    m.set_default_voltage(53.45)
    with caplog.at_level("ERROR"):
        out = run_shelf(m, t, t + 600.0, step=10.0)
    assert not [1 for _, f in out if is_default_write(f)]
    assert m.snapshot(t + 600.0).eeprom_budget_exceeded
    assert m.snapshot(t + 600.0).eeprom_writes == 100
    assert any("lifetime cap" in r.getMessage() for r in caplog.records)
    # never recovers on its own, even days later (rolling budget has long expired)
    out = run_shelf(m, 3 * 86400.0, 3 * 86400.0 + 60.0, step=10.0)
    assert not [1 for _, f in out if is_default_write(f)]


def test_lifetime_cap_survives_restart(tmp_path):
    path = str(tmp_path / "units.json")
    clk = [WALL0]
    for i in range(3):
        clk[0] = WALL0 + i * 100000.0     # days apart: the daily budget never bites
        _, w = restart(path, clk, desired=44.0 + i, eeprom_lifetime_cap=3)
        assert len(w) == 1
    assert IdStore(path).lifetime_writes == 3
    clk[0] += 100000.0
    m, w = restart(path, clk, desired=50.0, eeprom_lifetime_cap=3)
    assert w == [] and m.snapshot(3.0).eeprom_budget_exceeded


def test_parking_and_default_are_independent_when_budget_exhausted():
    m, _ = default_shelf(eeprom_write_budget_per_day=0)
    m.on_frame(hello(S1), 0.0)
    m.set_default_voltage(43.7)
    m.set_parked(True)
    out = run_shelf(m, 0.0, 5.0)
    assert [1 for _, f in out if is_park(f)] and not [1 for _, f in out if is_default_write(f)]
    assert m.snapshot(5.0).eeprom_budget_exceeded
    m.set_parked(False)
    out = run_shelf(m, 5.0, 10.0)
    assert len([1 for _, f in out if is_release(f)]) == 3


def test_apply_off_state_is_gone():
    assert not hasattr(ShelfManager, "apply_off_state")


# ---------------------------------------------------------------- phase 2: park vs default

def first_index(frames, pred):
    return next(i for i, f in enumerate(frames) if pred(f))


def test_park_and_release_do_not_wait_for_the_default_write():
    m, _ = default_shelf(default_voltage_v=53.0, default_write_min_interval_s=0.0)
    for s in (S1, S2):
        bring_up(m, s)
    m.set_parked(True)
    frames = [f for _, f in run_shelf(m, 0.0, 6.0)]
    assert [f for f in frames if is_park(f, 1)] and [f for f in frames if is_park(f, 2)]
    m.set_default_voltage(50.0)          # a pending write never delays the release
    m.set_parked(False)
    frames = [f for _, f in run_shelf(m, 6.0, 12.0)]
    assert len([f for f in frames if is_release(f)]) == 6
    assert p.write_default_voltage(50.0) in frames


def test_open_when_write_unchanged_releases_immediately():
    m, _ = default_shelf(default_voltage_v=48.0)
    bring_up(m, S1)
    m.set_parked(True)
    run_shelf(m, 0.0, 2.0)
    m.set_parked(False)
    out = run_shelf(m, 2.0, 3.0)
    assert [1 for _, f in out if is_release(f)]


# ---------------------------------------------------------------- persisted EEPROM state

def restart(path, clk, desired=48.0, **kw):
    """A fresh process: new store + manager on the same file; returns writes seen."""
    kw.setdefault("enum_startup_count", 0)
    kw.setdefault("enum_interval_s", 1e9)
    kw.setdefault("failsafe_min_refreshes", 0)
    kw.setdefault("failsafe_min_logged_in_s", 0.0)
    cfg = ShelfConfig(default_voltage_v=desired, **kw)
    m = ShelfManager(cfg, IdStore(path), wall_clock=lambda: clk[0])
    m.on_frame(hello(S1), 0.0)
    writes = [f for _, f in run_shelf(m, 0.0, 3.0) if is_default_write(f)]
    return m, writes


def test_restart_loop_writes_eeprom_once(tmp_path):
    path = str(tmp_path / "units.json")
    clk = [WALL0]
    total = []
    for i in range(20):
        clk[0] = WALL0 + i * 5.0          # crash-looping every few seconds
        _, w = restart(path, clk)
        total += w
    assert total == [DEFAULT_FRAME]
    data = json.load(open(path))
    assert data["units"][S1.hex()]["default_v"] == 48.0
    assert len(data["eeprom_write_times"]) == 1


def test_no_file_rewrite_without_change(tmp_path):
    path = str(tmp_path / "units.json")
    clk = [WALL0]
    restart(path, clk)
    mtime = os.stat(path).st_mtime_ns
    clk[0] += 100.0
    restart(path, clk)
    assert os.stat(path).st_mtime_ns == mtime


def test_default_change_after_restart_writes_once(tmp_path):
    path = str(tmp_path / "units.json")
    clk = [WALL0]
    restart(path, clk)
    clk[0] += 3600.0
    _, w = restart(path, clk, desired=50.0)
    assert w == [p.write_default_voltage(50.0)]
    clk[0] += 3600.0
    _, w = restart(path, clk, desired=50.002)   # within 0.005 V: same value
    assert w == []
    assert IdStore(path).get_default(S1) == 50.0


def test_budget_persists_across_restarts(tmp_path):
    path = str(tmp_path / "units.json")
    clk = [WALL0]
    for i in range(4):                   # 4 changes, one per restart
        clk[0] = WALL0 + i * 600.0
        _, w = restart(path, clk, desired=44.0 + i)
        assert len(w) == 1
    clk[0] += 600.0
    m, w = restart(path, clk, desired=52.0)   # the 5th within 24 h is blocked
    assert w == []
    assert m.snapshot(3.0).eeprom_budget_exceeded
    clk[0] = WALL0 + 86400.0 + 1.0       # the oldest write has aged out
    _, w = restart(path, clk, desired=52.0)
    assert len(w) == 1


def test_persisted_min_interval_guard(tmp_path):
    path = str(tmp_path / "units.json")
    clk = [WALL0]
    restart(path, clk, desired=44.0)
    clk[0] += 4.0                        # restart 4 s later, value changed
    _, w = restart(path, clk, desired=45.0)
    assert w == []                       # < default_write_min_interval_s
    clk[0] += 20.0
    _, w = restart(path, clk, desired=45.0)
    assert w == [p.write_default_voltage(45.0)]


def test_old_format_migrates_transparently(tmp_path):
    path = tmp_path / "units.json"
    path.write_text(json.dumps({S1.hex(): 3}))
    store = IdStore(str(path))
    assert store.get(S1) == 3 and store.get_default(S1) is None
    assert store.write_times == []
    m, w = restart(str(path), [WALL0])     # no default_v yet: one write
    assert w == [DEFAULT_FRAME]
    assert m.units[S1].unit_id == 3
    data = json.load(open(path))
    assert data["version"] == 4 and data["units"][S1.hex()]["id"] == 3
    assert data["eeprom_lifetime_writes"] == 1


def test_version2_store_migrates_lifetime_count_from_timestamps(tmp_path):
    path = tmp_path / "units.json"
    path.write_text(json.dumps({
        "version": 2, "units": {S1.hex(): {"id": 3, "default_v": 48.0,
                                            "default_t": WALL0 - 100.0}},
        "eeprom_write_times": [WALL0 - 300.0, WALL0 - 200.0, WALL0 - 100.0]}))
    store = IdStore(str(path))
    assert store.lifetime_writes == 3
    store.record_write([S1], 49.0, WALL0, store.write_times + [WALL0])
    assert json.load(open(path))["eeprom_lifetime_writes"] == 4
    assert IdStore(str(path)).lifetime_writes == 4


def test_lifetime_count_never_decreases_below_timestamps(tmp_path):
    path = tmp_path / "units.json"
    path.write_text(json.dumps({"version": 3, "units": {},
                                "eeprom_write_times": [WALL0, WALL0 + 1],
                                "eeprom_lifetime_writes": 1}))
    assert IdStore(str(path)).lifetime_writes == 2


def test_corrupt_store_is_empty_and_logged(tmp_path, caplog):
    path = tmp_path / "units.json"
    path.write_text("{not json")
    assert IdStore(str(path)).items() == {}
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_invalid_clock_counts_all_persisted_writes(tmp_path):
    path = str(tmp_path / "units.json")
    clk = [WALL0]
    for i in range(4):
        clk[0] = WALL0 + i * 600.0
        restart(path, clk, desired=44.0 + i)
    clk[0] = 1000.0                      # RTC-less boot: 1970
    m, w = restart(path, clk, desired=53.0)
    assert w == []                       # nothing pruned: budget exhausted
    assert len(IdStore(path).write_times) == 4


def test_invalid_clock_blocks_automatic_write(tmp_path, caplog):
    path = str(tmp_path / "units.json")
    clk = [1000.0]
    _, w = restart(path, clk, desired=44.0)
    assert w == []                       # strict: clock must be valid
    assert IdStore(path).lifetime_writes == 0


def test_invalid_clock_write_counts_in_separate_never_pruned_counter(tmp_path):
    path = str(tmp_path / "units.json")
    s = IdStore(path)
    s.set(S1, 1)
    s.record_write([S1], 44.0, None, [])
    s2 = IdStore(path)
    assert s2.invalid_clock_writes == 1 and s2.lifetime_writes == 1
    assert s2.write_times == [] and s2.get_default(S1) == 44.0
    # the budget includes it: with a budget of 2, one more write fits
    clk = [WALL0]
    m, w = restart(path, clk, desired=45.0, eeprom_write_budget_per_day=2)
    assert len(w) == 1
    clk[0] += 100.0
    m, w = restart(path, clk, desired=46.0, eeprom_write_budget_per_day=2)
    assert w == [] and m.snapshot(3.0).eeprom_budget_exceeded
    # still counted days later (never pruned)
    clk[0] += 10 * 86400.0
    m, w = restart(path, clk, desired=47.0, eeprom_write_budget_per_day=2)
    assert len(w) == 1


# ================================================================ ARCHITECTURE 9 (review findings)

import stat  # noqa: E402

from flatpack2 import shelf as shelf_mod  # noqa: E402


def strict(path=None, clk=None, **kw):
    """A plain ShelfManager with the strict (default) settle rules."""
    kw.setdefault("default_voltage_v", 48.0)
    kw.setdefault("enum_startup_count", 0)
    kw.setdefault("enum_interval_s", 1e9)
    clk = clk if clk is not None else [WALL0]
    store = IdStore(path) if path else IdStore.in_memory()
    return ShelfManager(ShelfConfig(**kw), store, wall_clock=lambda: clk[0]), clk


def drive(m, t0, t1, send=None, step=0.1, status_from=0.0, clk=None):
    """Tick with status frames; returns the frames that were sent OK."""
    sent = []
    send = send or (lambda f: sent.append(f) or True)
    t = t0
    while t < t1 - 1e-9:
        if t >= status_from:
            for u in list(m.units.values()):
                m.on_frame(status(u.unit_id), t)
        if clk is not None:
            clk[0] = WALL0 + t
        m.tick(t, send)
        t = round(t + step, 6)
    return sent


# ---- send contract

def test_legacy_tick_never_produces_eeprom_writes():
    m, _ = strict()
    m.on_frame(hello(S1), 0.0)
    for k in range(400):
        m.on_frame(status(1), k * 0.1)
        assert not any(is_default_write(f) for f in m.tick(k * 0.1))


def test_failed_send_is_not_recorded_and_retried_later(tmp_path):
    path = str(tmp_path / "units.json")
    m, clk = strict(path, failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
    m.on_frame(hello(S1), 0.0)
    m.on_frame(status(1), 0.0)
    attempts = []

    def failing(f):
        if is_default_write(f):
            attempts.append(f)
            return False
        return True
    for k in range(5):
        m.tick(1.0 + k * 0.1, failing)
    assert len(attempts) >= 2                       # retried every tick
    assert m.snapshot(2.0).eeprom_writes == 0
    store = IdStore(path)
    assert store.get_default(S1) is None and store.lifetime_writes == 0
    ok = []
    m.on_frame(status(1), 3.0)
    m.tick(3.0, lambda f: ok.append(f) or True)
    assert [f for f in ok if is_default_write(f)] == [DEFAULT_FRAME]
    store = IdStore(path)
    assert store.get_default(S1) == 48.0 and store.lifetime_writes == 1
    assert m.snapshot(3.0).eeprom_writes == 1


def test_failed_send_of_other_frames_is_retried_and_stops_the_tick():
    m, _ = online_shelf(1)
    m.set_output(52.0, 10.0)
    seen = []
    assert m.tick(1.0, lambda f: seen.append(f) or False) == []
    assert len(seen) == 1                           # stopped after the first failure
    out = m.tick(1.1, lambda f: True)
    assert any(f.can_id == 0x05FF4004 for f in out)  # setpoint was still due


def test_send_raising_counts_as_failure():
    m, _ = online_shelf(1)
    m.set_output(52.0, 10.0)

    def boom(f):
        raise RuntimeError("x")
    assert m.tick(1.0, boom) == []
    assert any(f.can_id == 0x05FF4004 for f in m.tick(1.1, lambda f: True))


# ---- strict preconditions

def test_write_deferred_until_status_after_login_and_three_refreshes():
    m, clk = strict()
    m.on_frame(hello(S1), 0.0)
    writes = lambda a, b, **kw: [f for f in drive(m, a, b, clk=clk, **kw)  # noqa: E731
                                 if is_default_write(f)]
    # no status for 20 s -> never settled (and the unit is not online)
    assert writes(0.0, 20.0, status_from=999.0) == []
    m2, clk2 = strict()
    m2.on_frame(hello(S1), 0.0)
    sent = drive(m2, 0.0, 9.9, clk=clk2)
    assert not any(is_default_write(f) for f in sent)       # < 10 s logged in
    # login refreshes happen at 5, 10, 15 s: 3 refreshes + >= 10 s -> ~15 s
    first = None
    t = 9.9
    while t < 30 and first is None:
        out = [f for f in drive(m2, t, t + 0.1, clk=clk2) if is_default_write(f)]
        first = t if out else None
        t = round(t + 0.1, 6)
    assert first is not None and 14.9 <= first <= 15.2


def test_write_waits_for_every_target_unit():
    m, clk = strict()
    m.on_frame(hello(S1), 0.0)
    drive(m, 0.0, 14.0, clk=clk)                     # S1 settled
    m.on_frame(hello(S2), 14.0)                      # S2 joins: a new session
    sent = drive(m, 14.0, 20.0, clk=clk)
    assert not any(is_default_write(f) for f in sent)    # S2 not settled
    # and S1 was written? No: it was held back until now (S1 alone settled at 15 s)
    # so the first write may have gone out at ~15 s, before S2: that one covers S1 only.


def test_status_before_login_session_does_not_count():
    m, clk = strict(failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
    m.on_frame(hello(S1), 0.0)
    m.on_frame(status(1), 0.0)
    drive(m, 0.0, 4.0, clk=clk, status_from=999.0)   # unit then goes quiet
    # lapse + re-announce: a new session needs a new status
    m.on_frame(hello(S1), 100.0)
    out = m.tick(100.0, lambda f: True)
    assert not any(is_default_write(f) for f in out)
    assert m.units[S1].session_status_seen is False
    m.on_frame(status(1), 100.0)
    assert m.units[S1].session_status_seen is True


def test_write_blocked_with_invalid_clock_and_unhealthy_store(tmp_path):
    m, clk = strict(failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
    clk[0] = 1000.0
    m.on_frame(hello(S1), 0.0)
    assert not [f for f in drive(m, 0.0, 3.0) if is_default_write(f)]
    # unhealthy store: corrupt main and backup
    path = tmp_path / "units.json"
    path.write_text("{bad")
    (tmp_path / "units.json.bak").write_text("{bad")
    m, clk = strict(str(path), failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
    m.on_frame(hello(S1), 0.0)
    assert not [f for f in drive(m, 0.0, 3.0, clk=clk) if is_default_write(f)]
    snap = m.snapshot(3.0)
    assert snap.store_healthy is False and snap.eeprom_budget_exceeded is True


# ---- store health

def test_store_fresh_when_nothing_exists_is_healthy(tmp_path):
    s = IdStore(str(tmp_path / "d" / "units.json"), legacy_path=None)
    assert s.loaded_ok and s.last_save_ok and s.healthy and s.loaded_from is None


def test_backup_written_before_each_save(tmp_path):
    path = tmp_path / "units.json"
    s = IdStore(str(path))
    s.set(S1, 3)
    assert not (tmp_path / "units.json.bak").exists()   # nothing to back up yet
    s.set(S2, 4)
    bak = json.load(open(tmp_path / "units.json.bak"))
    assert list(bak["units"]) == [S1.hex()]             # the state before the 2nd save
    assert set(json.load(open(path))["units"]) == {S1.hex(), S2.hex()}


def test_corrupt_main_with_good_backup_loads_backup_healthy(tmp_path):
    path = tmp_path / "units.json"
    s = IdStore(str(path))
    s.set(S1, 3)
    s.set(S2, 4)
    path.write_text("{garbage")
    s2 = IdStore(str(path))
    assert s2.healthy and s2.loaded_from == "backup" and s2.get(S1) == 3
    s2.set(S3, 5)                                       # saving keeps the good .bak
    assert json.load(open(tmp_path / "units.json.bak"))["units"].keys() == {S1.hex()}


def test_main_missing_with_good_backup_loads_backup(tmp_path):
    path = tmp_path / "units.json"
    s = IdStore(str(path))
    s.set(S1, 3)
    s.set(S2, 4)
    os.unlink(path)
    s2 = IdStore(str(path))
    assert s2.healthy and s2.get(S1) == 3


def test_both_corrupt_is_unhealthy_and_blocks(tmp_path):
    path = tmp_path / "units.json"
    path.write_text("{x")
    (tmp_path / "units.json.bak").write_text("[1]")
    s = IdStore(str(path))
    assert not s.loaded_ok and not s.healthy


def test_corrupt_main_without_backup_is_unhealthy(tmp_path):
    path = tmp_path / "units.json"
    path.write_text("nope")
    assert not IdStore(str(path)).healthy


def test_failed_save_marks_unhealthy_and_recovers(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    s = IdStore(str(blocker / "units.json"), legacy_path=None)
    s.set(S1, 3)
    assert not s.last_save_ok and not s.healthy and s.loaded_ok
    blocker.unlink()
    s.set(S2, 4)
    assert s.last_save_ok and s.healthy


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0,
                    reason="needs POSIX permissions and a non-root user")
def test_restart_loop_with_unwritable_directory_writes_nothing(tmp_path):
    d = tmp_path / "ro"
    d.mkdir()
    d.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        path = str(d / "sub" / "units.json")
        total = []
        for i in range(10):
            m, clk = strict(path, failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
            clk[0] = WALL0 + i
            m.on_frame(hello(S1), 0.0)
            total += [f for f in drive(m, 0.0, 3.0, clk=clk) if is_default_write(f)]
            snap = m.snapshot(3.0)
            assert not snap.store_healthy and snap.eeprom_budget_exceeded
        assert total == []
    finally:
        d.chmod(stat.S_IRWXU)


def test_restart_loop_with_unwritable_directory_no_chmod(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    path = str(blocker / "units.json")               # directory can never be created
    total = []
    for _ in range(10):
        m, clk = strict(path, failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
        m.on_frame(hello(S1), 0.0)
        total += [f for f in drive(m, 0.0, 3.0, clk=clk) if is_default_write(f)]
        snap = m.snapshot(3.0)
        assert not snap.store_healthy and snap.eeprom_budget_exceeded
    assert total == []


def test_restart_loop_with_unwritable_store_writes_nothing_even_when_ids_known(tmp_path):
    # Store file readable (valid) but the directory refuses writes: probe fails.
    path = tmp_path / "units.json"
    s = IdStore(str(path))
    s.set(S1, 1)
    blocked = IdStore(str(path))
    blocked.path = str(tmp_path / "nofile" / "x" / "units.json")   # parent is not creatable
    (tmp_path / "nofile").write_text("x")
    m = ShelfManager(ShelfConfig(default_voltage_v=48.0, enum_startup_count=0,
                                 failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0),
                     blocked, wall_clock=lambda: WALL0)
    m.on_frame(hello(S1), 0.0)
    assert not [f for f in drive(m, 0.0, 3.0) if is_default_write(f)]
    assert m.snapshot(3.0).store_healthy is False


def test_id_collision_moves_id_only_and_keeps_default_v(tmp_path):
    path = str(tmp_path / "units.json")
    s = IdStore(path)
    s.set(S1, 3)
    s.record_write([S1], 50.0, WALL0, [WALL0])
    s.set(S2, 3)                                    # S2 takes S1's id
    assert s.get(S1) is None and s.get(S2) == 3
    assert s.get_default(S1) == 50.0
    s2 = IdStore(path)
    assert s2.get(S1) is None and s2.get_default(S1) == 50.0 and s2.get(S2) == 3


def test_external_lifetime_count_max_of_both():
    m, _ = strict(failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0,
                  eeprom_lifetime_cap=10)
    m.set_external_lifetime_writes(10)
    m.on_frame(hello(S1), 0.0)
    assert not [f for f in drive(m, 0.0, 3.0) if is_default_write(f)]
    snap = m.snapshot(3.0)
    assert snap.eeprom_writes == 10 and snap.store_lifetime_writes == 0
    assert snap.eeprom_budget_exceeded
    m.set_external_lifetime_writes(3)               # never goes down
    assert m.snapshot(3.0).eeprom_writes == 10


def test_snapshot_exposes_store_count_after_write():
    m, _ = strict(failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
    m.on_frame(hello(S1), 0.0)
    drive(m, 0.0, 3.0)
    snap = m.snapshot(3.0)
    assert snap.store_lifetime_writes == 1 and snap.store_healthy


# ---- legacy migration

def test_legacy_store_migrated_and_healthy(tmp_path):
    legacy = tmp_path / "etc" / "units.json"
    legacy.parent.mkdir()
    old = IdStore(str(legacy), legacy_path=None)
    old.set(S1, 4)
    old.record_write([S1], 50.0, WALL0, [WALL0])
    new = tmp_path / "conf" / "units.json"
    s = IdStore(str(new), legacy_path=str(legacy))
    assert s.healthy and s.migrated and s.loaded_from == "legacy"
    assert s.get(S1) == 4 and s.get_default(S1) == 50.0 and s.lifetime_writes == 1
    assert new.exists() and not legacy.exists()
    assert (tmp_path / "etc" / "units.json.migrated").exists()
    again = IdStore(str(new), legacy_path=str(legacy))
    assert again.get_default(S1) == 50.0 and not again.migrated


def test_legacy_corrupt_is_unhealthy_and_blocks(tmp_path):
    legacy = tmp_path / "units.json.old"
    legacy.write_text("{broken")
    s = IdStore(str(tmp_path / "conf" / "units.json"), legacy_path=str(legacy))
    assert not s.healthy and not s.loaded_ok
    assert legacy.exists()                                  # untouched
    m = ShelfManager(ShelfConfig(default_voltage_v=48.0, enum_startup_count=0,
                                 failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0),
                     s, wall_clock=lambda: WALL0)
    m.on_frame(hello(S1), 0.0)
    assert not [f for f in drive(m, 0.0, 3.0) if is_default_write(f)]


def test_new_path_wins_when_both_exist(tmp_path):
    legacy = tmp_path / "old.json"
    IdStore(str(legacy), legacy_path=None).set(S1, 9)
    new = tmp_path / "units.json"
    IdStore(str(new), legacy_path=None).set(S1, 2)
    s = IdStore(str(new), legacy_path=str(legacy))
    assert s.get(S1) == 2 and not s.migrated and legacy.exists()


def test_legacy_default_constants_and_default_path_pairing():
    assert shelf_mod.DEFAULT_STORE_PATH == "/data/conf/dbus-eltek-flatpack2/units.json"
    assert shelf_mod.LEGACY_STORE_PATH == "/data/etc/dbus-eltek-flatpack2/units.json"
    assert IdStore(None).legacy_path is None


# ---- enumeration at boot

def test_boot_enumeration_4s_delay_3_prompts_1_5s_apart_then_30s():
    m, _ = make()
    enum = p.enumeration_prompt()
    sent = []
    for k in range(0, 1000):
        t = k * 0.1
        if enum in m.tick(t):
            sent.append(round(t, 1))
    assert sent == [4.0, 5.5, 7.0, 37.0, 67.0, 97.0]


def test_enumeration_send_failure_is_retried():
    m, _ = make()
    enum = p.enumeration_prompt()
    m.tick(0.0, lambda f: True)
    m.tick(4.0, lambda f: f != enum)                # send fails: not counted
    assert m._enum_sent == 0
    assert enum in m.tick(4.1, lambda f: True)
    assert m._enum_sent == 1


# ---- unit IDs

def test_unit_id_never_adopted_from_report_even_if_free_or_in_store():
    store = IdStore.in_memory()
    store.set(S1, 5)
    m = ShelfManager(ShelfConfig(), store)
    assert m.on_frame(login_req(S1, 2), 0.0) == [p.login(5, S1)]   # persisted map wins
    assert m.on_frame(login_req(S2, 5), 0.0) == [p.login(1, S2)]   # first free


def test_departed_unit_id_is_not_reused_for_30s():
    store = IdStore.in_memory()
    for i in range(1, 64):                       # every id reserved by a persisted serial
        store.set(bytes([0, 0, 0, 0, 0, i]), i)
    m = ShelfManager(ShelfConfig(), store)
    m.tick(0.0)                                   # start-up reference
    assert m.on_frame(hello(S1), 1.0) == []       # nothing safe to reuse yet
    # one of the departed units is heard at id 7: it is not reusable either
    m.on_frame(status(7), 20.0)
    assert m.on_frame(hello(S1), 29.9) == []
    out = m.on_frame(hello(S1), 31.0)             # quiet >= 30 s everywhere but 7
    assert len(out) == 1 and out[0].can_id != 0x05004800 | (7 << 2)
    uid = m.units[S1].unit_id
    assert uid != 7 and store.get(S1) == uid
    # the previous owner of that id keeps nothing but loses the id
    prev = bytes([0, 0, 0, 0, 0, uid])
    assert store.get(prev) is None


def test_free_id_with_recent_traffic_is_skipped():
    m, _ = make()
    m.on_frame(status(1), 0.0)                    # stray unit talking at id 1
    assert m.on_frame(hello(S1), 1.0) == [p.login(2, S1)]
    assert m.on_frame(hello(S2), 40.0) == [p.login(1, S2)]     # quiet for 30 s now


# ---- read-back

def readback_shelf(**kw):
    kw.setdefault("verify_readback", True)
    kw.setdefault("failsafe_min_refreshes", 0)
    kw.setdefault("failsafe_min_logged_in_s", 0.0)
    kw.setdefault("default_write_min_interval_s", 0.0)
    return strict(**kw)


def dv_reply(uid, v):
    c = round(v * 100)
    return Frame(0x05000000 | (uid << 16) | 0x9C00, bytes([0x2B, 0x15, 0x00, c & 0xFF, c >> 8]))


def test_readback_off_by_default_and_verified_none():
    assert ShelfConfig().verify_readback is False
    m, _ = strict(failsafe_min_refreshes=0, failsafe_min_logged_in_s=0.0)
    m.on_frame(hello(S1), 0.0)
    sent = drive(m, 0.0, 5.0)
    assert any(is_default_write(f) for f in sent)
    assert p.read_default_voltage() not in sent
    assert m.snapshot(5.0).units[0].failsafe_verified is None


def test_readback_match_sets_verified_true():
    m, clk = readback_shelf()
    m.on_frame(hello(S1), 0.0)
    sent = drive(m, 0.0, 5.0, clk=clk)
    assert sent.count(p.read_default_voltage()) == 1       # once per write
    assert m.snapshot(5.0).units[0].failsafe_verified is None
    m.on_frame(dv_reply(1, 48.0), 5.0)
    assert m.snapshot(5.0).units[0].failsafe_verified is True


def test_readback_mismatch_sets_false_and_logs_error(caplog):
    m, clk = readback_shelf()
    m.on_frame(hello(S1), 0.0)
    drive(m, 0.0, 5.0, clk=clk)
    with caplog.at_level("ERROR"):
        m.on_frame(dv_reply(1, 52.0), 5.0)
    assert m.snapshot(5.0).units[0].failsafe_verified is False
    assert any(r.levelname == "ERROR" and "mismatch" in r.getMessage() for r in caplog.records)


def test_readback_at_most_once_per_hour_and_new_write_resets_verified():
    m, clk = readback_shelf()
    m.on_frame(hello(S1), 0.0)
    sent = drive(m, 0.0, 5.0, clk=clk)
    m.on_frame(dv_reply(1, 48.0), 5.0)
    m.set_default_voltage(50.0)                              # second write soon after
    sent = drive(m, 5.0, 12.0, clk=clk)
    assert any(is_default_write(f) for f in sent)
    assert p.read_default_voltage() not in sent              # < 1 h since the last read
    assert m.snapshot(12.0).units[0].failsafe_verified is None
    sent = drive(m, 12.0, 3700.0, step=1.0, clk=clk)
    assert sent.count(p.read_default_voltage()) == 1


def test_readback_failed_send_retries():
    m, clk = readback_shelf()
    m.on_frame(hello(S1), 0.0)
    rb = p.read_default_voltage()
    tries = []

    def send(f):
        if f == rb:
            tries.append(f)
            return len(tries) > 2
        return True
    drive(m, 0.0, 5.0, send=send, clk=clk)
    assert len(tries) == 3
