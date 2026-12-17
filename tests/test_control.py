"""Tests for flatpack2.control: rule table plus hypothesis invariants."""
import math
import os
import sys

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "dbus-eltek-flatpack2"))

from flatpack2 import control as c
from flatpack2 import protocol
from flatpack2.control import ControlPolicy, Decision, Limits
from flatpack2.window import WindowState


def policy(**kw):
    return ControlPolicy(Limits(**kw))


# ---------------------------------------------------------------- Limits.validate

def test_default_limits_valid():
    Limits().validate()


@pytest.mark.parametrize("kw", [
    dict(ovp_voltage_v=54.4),                      # < max + 1
    dict(max_voltage_v=43.0, ovp_voltage_v=60.0, off_voltage_v=43.7),
    dict(off_voltage_v=43.5),             # below the 43.7 V floor
    dict(park_below_a=-1.0),
    dict(park_hold_s=-1.0),
    dict(park_below_a=1.0, release_above_a=1.0),   # no hysteresis
    dict(release_above_a=0.2),
    dict(off_voltage_v=54.0),
    dict(fallback_voltage_v=43.6),
    dict(fallback_voltage_v=53.6),
    dict(standalone_voltage_v=60.0),
    dict(max_current_a=-1.0),
    dict(off_current_a=-0.1),
    dict(fallback_current_a=-1.0),
    dict(standalone_current_a=-1.0),
    dict(link_timeout_s=0.0),
    dict(max_voltage_v=float("nan")),
    dict(fallback_current_a=float("inf")),
])
def test_invalid_limits_rejected(kw):
    with pytest.raises(ValueError):
        Limits(**kw).validate()
    with pytest.raises(ValueError):
        ControlPolicy(Limits(**kw))


def test_ovp_exactly_max_plus_one_ok():
    Limits(max_voltage_v=53.5, ovp_voltage_v=54.5).validate()


# ---------------------------------------------------------------- rule table

def test_rule1_off():
    pol = policy()
    pol.update_link(52.0, 50.0, 0.0)
    d = pol.decide(1.0, False, 100.0)
    assert d == Decision(43.7, 0.0, "off", 0, 0)


def test_rule2_dvcc():
    pol = policy()
    pol.update_link(52.0, 50.0, 10.0)
    assert pol.decide(11.0, True, 100.0) == Decision(52.0, 50.0, "dvcc", 252, 0)


def test_rule2_user_limit_and_max_current_cap():
    pol = policy(max_current_a=80.0)
    pol.update_link(52.0, 200.0, 0.0)
    assert pol.decide(1.0, True, 30.0).current_a == 30.0
    assert pol.decide(1.0, True, 500.0).current_a == 80.0


def test_rule2_voltage_clamped_to_range():
    pol = policy()
    pol.update_link(60.0, 10.0, 0.0)
    assert pol.decide(1.0, True, 100.0).voltage_v == 53.5
    pol.update_link(30.0, 10.0, 1.0)
    assert pol.decide(2.0, True, 100.0).voltage_v == protocol.VOLTAGE_MIN_V == 43.7


def test_rule2_expiry_boundary():
    pol = policy(link_timeout_s=90.0)
    pol.update_link(52.0, 10.0, 0.0)
    assert pol.decide(90.0, True, 100.0).source == "dvcc"
    assert pol.decide(90.1, True, 100.0).source == "fallback"


def test_rewrite_refreshes_even_if_unchanged():
    pol = policy()
    pol.update_link(52.0, 10.0, 0.0)
    pol.update_link(52.0, 10.0, 80.0)
    assert pol.decide(150.0, True, 100.0).source == "dvcc"


def test_partial_link_values():
    pol = policy(fallback_voltage_v=51.0, fallback_current_a=7.0)
    pol.update_link(None, 20.0, 0.0)
    d = pol.decide(1.0, True, 100.0)
    assert (d.voltage_v, d.current_a, d.source) == (51.0, 20.0, "dvcc_no_voltage")
    pol2 = policy(fallback_voltage_v=51.0, fallback_current_a=7.0)
    pol2.update_link(52.5, None, 0.0)
    d = pol2.decide(1.0, True, 100.0)
    assert (d.voltage_v, d.current_a) == (52.5, 7.0)


def test_invalid_link_write_does_not_refresh():
    pol = policy()
    pol.update_link(52.0, 10.0, 0.0)
    pol.update_link(None, None, 80.0)
    pol.update_link(float("nan"), float("inf"), 80.0)
    assert pol.decide(100.0, True, 100.0).source == "fallback"


def test_rule3_standalone():
    pol = policy(standalone_allowed=True, standalone_voltage_v=51.0, standalone_current_a=12.0)
    assert pol.decide(0.0, True, 100.0) == Decision(51.0, 12.0, "standalone", 3, 0)
    assert pol.decide(0.0, True, 5.0).current_a == 5.0


def test_rule3_not_after_dvcc_seen():
    pol = policy(standalone_allowed=True)
    pol.update_link(52.0, 10.0, 0.0)
    assert pol.decide(500.0, True, 100.0).source == "fallback"


def test_startup_grace_uses_fallback_values_without_fault():
    pol = policy(startup_grace_s=60.0)
    d = pol.decide(0.0, True, 100.0)
    assert d == Decision(52.0, 0.0, "startup", 3, c.ERROR_NONE)
    assert pol.decide(9.0, True, 100.0).source == "startup"
    pol = policy(startup_grace_s=60.0, fallback_current_a=10.0)   # a nonzero fallback keeps charging
    pol.decide(0.0, True, 100.0)
    assert pol.decide(60.0, True, 100.0) == Decision(52.0, 10.0, "startup", 3, c.ERROR_NONE)


def test_rule4_fallback_when_never_seen_after_grace():
    pol = policy(startup_grace_s=60.0, fallback_current_a=10.0)
    pol.decide(0.0, True, 100.0)  # first decide marks start
    d = pol.decide(60.1, True, 100.0)
    assert d == Decision(52.0, 10.0, "fallback", 2, c.ERROR_LINK_LOST)
    z = policy(startup_grace_s=60.0)                      # default 0 A: parks instead
    z.decide(0.0, True, 100.0)
    assert z.decide(60.1, True, 100.0).source == "zero_current"


def test_startup_grace_ends_on_first_dvcc_write():
    pol = policy(startup_grace_s=60.0)
    pol.decide(0.0, True, 100.0)
    pol.update_link(53.0, 30.0, 5.0)
    assert pol.decide(6.0, True, 100.0).source == "dvcc"


def test_startup_grace_respects_user_limit():
    pol = policy(fallback_current_a=10.0)
    assert pol.decide(0.0, True, 4.0).current_a == 4.0


def test_negative_startup_grace_rejected():
    with pytest.raises(ValueError):
        Limits(startup_grace_s=-1.0).validate()


def test_rule4_fallback_after_stale_link_with_error_code():
    pol = policy(fallback_current_a=10.0)
    pol.update_link(53.0, 90.0, 0.0)
    d = pol.decide(1000.0, True, 100.0)
    assert d.source == "fallback" and d.state == 2 and d.error_code == 67
    assert (d.voltage_v, d.current_a) == (52.0, 10.0)


def test_off_beats_everything():
    pol = policy(standalone_allowed=True)
    assert pol.decide(0.0, False, 100.0).source == "off"


# ---------------------------------------------------------------- window integration

def _closed(reason="schedule_closed"):
    return WindowState(False, reason, None, 0, None)


def _open():
    return WindowState(True, "schedule_open")


@pytest.mark.parametrize("reason", ["schedule_closed", "schedule_unavailable", "override_off",
                                    "mode_off", "no_schedule"])
def test_window_closed_parks(reason):
    pol = policy()
    pol.update_link(52.0, 50.0, 0.0)
    d = pol.decide(1.0, True, 100.0, _closed(reason))
    assert d == Decision(43.7, 0.0, reason, 0, 0, park=True)


def test_window_open_is_normal_and_not_parked():
    pol = policy()
    pol.update_link(52.0, 50.0, 0.0)
    d = pol.decide(1.0, True, 100.0, _open())
    assert d == Decision(52.0, 50.0, "dvcc", 252, 0)
    assert not d.park


def test_mode_off_wins_over_open_window():
    d = policy().decide(0.0, False, 100.0, _open())
    assert d.source == "off" and d.park and d.current_a == 0.0


def test_window_none_is_v1():
    d = policy().decide(0.0, False, 100.0)
    assert d == Decision(43.7, 0.0, "off", 0, 0) and not d.park


def test_closed_window_uses_limits_off_voltage():
    d = policy(off_voltage_v=45.0).decide(0.0, True, 100.0, _closed())
    assert d.voltage_v == 45.0


def test_decision_is_frozen():
    d = policy().decide(0.0, True, 1.0)
    with pytest.raises(AttributeError):
        d.voltage_v = 1.0  # type: ignore[misc]


def test_nan_user_limit_and_now():
    pol = policy()
    pol.update_link(52.0, 10.0, 0.0)
    assert pol.decide(1.0, True, float("nan")).current_a == 10.0
    assert pol.decide(float("nan"), True, 100.0).source == "fallback"
    pol.update_link(52.0, 10.0, float("nan"))  # ignored
    assert pol.decide(1.0, True, None).current_a == 10.0  # type: ignore[arg-type]


# ---------------------------------------------------------------- properties

weird = st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True),
                  st.floats(-1e9, 1e9), st.integers(-10**6, 10**6))
finite_t = st.floats(0, 1e6)
any_t = st.one_of(finite_t, st.just(float("nan")), st.just(float("inf")))


@st.composite
def limits_st(draw):
    mx = draw(st.floats(43.7, 57.6))
    volts = st.floats(43.7, max(43.7, mx))
    return Limits(
        max_voltage_v=mx,
        ovp_voltage_v=mx + draw(st.floats(1.0, 5.0)),
        max_current_a=draw(st.floats(0, 500)),
        off_voltage_v=draw(volts), off_current_a=draw(st.floats(0, 500)),
        fallback_voltage_v=draw(volts), fallback_current_a=draw(st.floats(0, 500)),
        standalone_allowed=draw(st.booleans()),
        standalone_voltage_v=draw(volts), standalone_current_a=draw(st.floats(0, 500)),
        link_timeout_s=draw(st.floats(1, 1000)),
        park_below_a=draw(st.floats(0, 5)), park_hold_s=draw(st.floats(0, 30)),
        release_above_a=6.0)


window_st = st.one_of(
    st.none(),
    st.builds(WindowState, open=st.just(True),
              reason=st.sampled_from(["override_on", "schedule_open", "no_schedule"])),
    st.builds(WindowState, open=st.just(False),
              reason=st.sampled_from(["mode_off", "override_off", "schedule_closed",
                                      "schedule_unavailable", "no_schedule",
                                      "clock_invalid"])))


@settings(max_examples=300, deadline=None)
@given(limits=limits_st(),
       writes=st.lists(st.tuples(weird, weird, any_t), max_size=6),
       now=any_t, mode_on=st.booleans(), user=weird, window=window_st)
def test_invariants(limits, writes, now, mode_on, user, window):
    pol = ControlPolicy(limits)
    for v, i, t in writes:
        pol.update_link(v, i, t)
    d = pol.decide(now, mode_on, user, window)
    assert d.source in ("dvcc", "dvcc_no_voltage", "standalone", "startup", "fallback", "off",
                        "zero_current", "mode_off", "override_off", "schedule_closed",
                        "schedule_unavailable", "no_schedule", "clock_invalid")
    if window is not None and not window.open:
        assert d.park and d.state == 0 and d.source == window.reason
        assert d.current_a == min(limits.off_current_a, limits.max_current_a)
    elif not mode_on:
        assert d.source == "off" and d.state == 0 and d.current_a == min(
            limits.off_current_a, limits.max_current_a)
    if window is None and d.source != "zero_current":
        assert not d.park
    assert isinstance(d.voltage_v, float) and isinstance(d.current_a, float)
    assert not math.isnan(d.voltage_v) and not math.isnan(d.current_a)
    assert math.isfinite(d.voltage_v) and math.isfinite(d.current_a)
    assert 43.7 <= d.voltage_v <= limits.max_voltage_v
    assert 0.0 <= d.current_a <= limits.max_current_a
    if d.source == "zero_current":
        assert d.park and d.state == 0
    if d.source == "fallback":
        assert d.state == 2 and d.error_code == c.ERROR_LINK_LOST
    elif d.source == "zero_current":
        assert d.error_code in (0, c.ERROR_LINK_LOST)   # a lost link stays visible while parked
    else:
        assert d.error_code == 0


@settings(max_examples=200, deadline=None)
@given(v=st.floats(allow_nan=True, allow_infinity=True), i=st.floats(allow_nan=True,
       allow_infinity=True))
def test_dvcc_extremes_never_exceed_limits(v, i):
    lim = Limits()
    pol = ControlPolicy(lim)
    pol.update_link(v, i, 0.0)
    d = pol.decide(1.0, True, 1e12)
    assert 43.7 <= d.voltage_v <= lim.max_voltage_v
    assert 0.0 <= d.current_a <= lim.max_current_a


def test_link_active_independent_of_window_and_mode():
    pol = ControlPolicy(Limits(link_timeout_s=90.0))
    assert not pol.link_active(0.0)
    pol.update_link(52.0, 10.0, 10.0)
    assert pol.link_active(10.0) and pol.link_active(100.0)
    assert not pol.link_active(100.1)
    assert not pol.link_active(float("nan"))
    closed = WindowState(False, "schedule_closed")
    assert pol.decide(50.0, True, 100.0, window=closed).source == "schedule_closed"
    assert pol.link_active(50.0)
    assert pol.decide(50.0, False, 100.0).source == "off" and pol.link_active(50.0)


# ---------------------------------------------------------------- zero current (ARCHITECTURE 9)

def test_min_voltage_is_the_protocol_floor():
    assert c.MIN_VOLTAGE_V == protocol.VOLTAGE_MIN_V == 43.7
    assert Limits().off_voltage_v == 43.7
    assert Limits().fallback_current_a == 0.0


def _dvcc(pol, amps, t, volts=52.0):
    pol.update_link(volts, amps, t)


def test_zero_current_parks_after_hold_and_releases_with_hysteresis():
    pol = policy()
    for t in (0.0, 5.0, 9.9):
        _dvcc(pol, 0.2, t)
        d = pol.decide(t, True, 100.0)
        assert d.source == "dvcc" and not d.park          # still inside park_hold_s
    _dvcc(pol, 0.2, 10.0)
    d = pol.decide(10.0, True, 100.0)
    assert d.source == "zero_current" and d.park and d.state == 0
    assert d.current_a == 0.0 and d.voltage_v == 43.7
    for amps in (0.6, 0.9):            # between park_below_a and release_above_a: stays parked
        _dvcc(pol, amps, 11.0)
        assert pol.decide(11.0, True, 100.0).source == "zero_current"
    _dvcc(pol, 1.0, 12.0)
    d = pol.decide(12.0, True, 100.0)
    assert d.source == "dvcc" and not d.park and d.current_a == 1.0


def test_zero_current_does_not_flap_around_the_thresholds():
    # Not yet parked: jitter above park_below_a restarts the hold, never parks.
    pol = policy()
    for step in range(600):                       # 60 s, 0.4 A <-> 0.9 A
        t = step * 0.1
        _dvcc(pol, 0.4 if step % 2 == 0 else 0.9, t)
        assert pol.decide(t, True, 100.0).source == "dvcc"
    # Parked: jitter below release_above_a never un-parks (one transition only).
    pol = policy()
    sources = []
    for step in range(900):                       # 12 s at 0.4 A, then 78 s of jitter
        t = step * 0.1
        amps = 0.4 if step < 120 or step % 2 == 0 else 0.9
        _dvcc(pol, amps, t)
        sources.append(pol.decide(t, True, 100.0).source)
    first = sources.index("zero_current")
    assert all(x == "dvcc" for x in sources[:first])
    assert all(x == "zero_current" for x in sources[first:])


def test_zero_current_timer_restarts_when_current_rises():
    pol = policy()
    _dvcc(pol, 0.0, 0.0)
    pol.decide(0.0, True, 100.0)
    _dvcc(pol, 5.0, 8.0)
    assert pol.decide(8.0, True, 100.0).source == "dvcc"     # blip above park_below_a
    _dvcc(pol, 0.0, 9.0)
    assert pol.decide(9.0, True, 100.0).source == "dvcc"
    _dvcc(pol, 0.0, 18.0)
    assert pol.decide(18.0, True, 100.0).source == "dvcc"    # 9 s since the blip
    _dvcc(pol, 0.0, 19.0)
    assert pol.decide(19.0, True, 100.0).source == "zero_current"


def test_user_current_limit_zero_parks_too():
    pol = policy()
    _dvcc(pol, 40.0, 0.0)
    assert pol.decide(0.0, True, 0.0).source == "dvcc"
    _dvcc(pol, 40.0, 10.0)
    assert pol.decide(10.0, True, 0.0).source == "zero_current"
    _dvcc(pol, 40.0, 11.0)
    assert pol.decide(11.0, True, 50.0).source == "dvcc"


def test_startup_with_no_dvcc_parks_after_hold():
    pol = policy()
    assert pol.decide(0.0, True, 100.0).source == "startup"
    assert pol.decide(9.9, True, 100.0).source == "startup"
    d = pol.decide(10.0, True, 100.0)
    assert d.source == "zero_current" and d.park and d.error_code == 0
    # grace over: still parked (zero_current wins over fallback), fault code kept
    d = pol.decide(70.0, True, 100.0)
    assert d.source == "zero_current" and d.park and d.error_code == c.ERROR_LINK_LOST


def test_fallback_with_nonzero_current_does_not_park():
    pol = policy(fallback_current_a=10.0)
    for t in (0.0, 30.0, 100.0):
        assert not pol.decide(t, True, 100.0).park


def test_stale_link_drops_to_zero_fallback_and_parks():
    pol = policy()
    _dvcc(pol, 40.0, 0.0)
    assert pol.decide(50.0, True, 100.0).source == "dvcc"
    assert pol.decide(100.0, True, 100.0).source == "fallback"     # stale: 0 A fallback
    assert pol.decide(110.0, True, 100.0).source == "zero_current"
    _dvcc(pol, 40.0, 111.0)
    assert pol.decide(111.0, True, 100.0).source == "dvcc"         # DVCC back: released


def test_closed_window_resets_the_hold_timer_but_keeps_zero_park():
    pol = policy()
    _dvcc(pol, 0.0, 0.0)
    pol.decide(0.0, True, 100.0, _open())
    pol.decide(5.0, True, 100.0, _closed())
    _dvcc(pol, 0.0, 12.0)
    assert pol.decide(12.0, True, 100.0, _open()).source == "dvcc"   # hold restarted
    assert pol.decide(22.0, True, 100.0, _open()).source == "zero_current"
    pol.decide(23.0, True, 100.0, _closed())
    assert pol.decide(24.0, True, 100.0, _open()).source == "zero_current"  # latched


def test_dvcc_without_voltage_uses_fallback_voltage_and_warns_rate_limited(caplog):
    pol = policy(fallback_voltage_v=51.0)
    pol.update_link(None, 30.0, 0.0)
    msg = "never /Link/ChargeVoltage"
    with caplog.at_level("WARNING"):
        d = pol.decide(1.0, True, 100.0)
        assert (d.source, d.voltage_v, d.current_a, d.state, d.error_code) == (
            "dvcc_no_voltage", 51.0, 30.0, 252, 0)
        for t in (2.0, 30.0, 59.0):
            pol.update_link(None, 30.0, t)
            pol.decide(t, True, 100.0)
        assert len([r for r in caplog.records if msg in r.message]) == 1
        pol.update_link(None, 30.0, 70.0)
        pol.decide(70.0, True, 100.0)
        assert len([r for r in caplog.records if msg in r.message]) == 2
    pol.update_link(52.0, None, 71.0)                         # voltage arrives: normal dvcc
    assert pol.decide(71.0, True, 100.0).source == "dvcc"
