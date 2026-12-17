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

OPEN = WindowState(True, "schedule_open")


def closed(reason="schedule_closed"):
    return WindowState(False, reason)


def dvcc(pol, amps, t, volts=52.0):
    pol.update_link(volts, amps, t)


def decide(pol, t, user=100.0, window=OPEN):
    return pol.decide(t, user, window)


@pytest.mark.parametrize("kw", [
    dict(max_voltage_v=43.0),                      # below the 43.7 V floor
    dict(max_voltage_v=float("nan")),
    dict(max_current_a=-1.0),
    dict(link_timeout_s=0.0),
    dict(startup_grace_s=-1.0),
    dict(park_below_a=-1.0),
    dict(park_below_a=1.0, release_above_a=1.0),   # no hysteresis
])
def test_invalid_limits_rejected(kw):
    with pytest.raises(ValueError):
        ControlPolicy(Limits(**kw))


def test_min_voltage_is_the_protocol_floor():
    assert c.MIN_VOLTAGE_V == protocol.VOLTAGE_MIN_V == 43.7


# ---------------------------------------------------------------- charging

def test_dvcc_sets_voltage_and_current_capped_by_user_limit():
    pol = ControlPolicy(Limits())
    dvcc(pol, 50.0, 0.0)
    assert decide(pol, 1.0) == Decision(52.0, 50.0, "dvcc", 252)
    assert decide(pol, 1.0, user=20.0).current_a == 20.0
    assert decide(pol, 1.0, user=float("nan")).current_a == 50.0


def test_dvcc_values_are_clamped_to_the_limits():
    pol = ControlPolicy(Limits())
    dvcc(pol, 500.0, 0.0, volts=60.0)
    d = decide(pol, 1.0)
    assert (d.voltage_v, d.current_a) == (53.5, 100.0)


@pytest.mark.parametrize("reason", ["schedule_closed", "schedule_unavailable", "override_off",
                                    "mode_off", "no_schedule", "clock_invalid"])
def test_closed_window_parks_with_its_reason(reason):
    pol = ControlPolicy(Limits())
    dvcc(pol, 50.0, 0.0)
    d = decide(pol, 1.0, window=closed(reason))
    assert d == Decision(43.7, 0.0, reason, 0, 0, park=True)


# ---------------------------------------------------------------- DVCC loss

def test_startup_without_dvcc_parks_then_reports_the_lost_link():
    pol = ControlPolicy(Limits())
    d = decide(pol, 0.0)
    assert (d.source, d.park, d.error_code) == ("startup", True, 0)
    assert decide(pol, 60.0).source == "startup"
    d = decide(pol, 61.0)
    assert (d.source, d.park, d.state, d.error_code) == ("dvcc_lost", True, 2, c.ERROR_LINK_LOST)


def test_stale_link_parks_and_a_new_write_releases():
    pol = ControlPolicy(Limits())
    dvcc(pol, 40.0, 0.0)
    assert decide(pol, 0.0).source == "dvcc"
    assert decide(pol, 90.0).source == "dvcc"
    d = decide(pol, 90.1)
    assert d.source == "dvcc_lost" and d.park and d.error_code == c.ERROR_LINK_LOST
    dvcc(pol, 40.0, 100.0)
    assert decide(pol, 100.0).source == "dvcc"


def test_current_without_voltage_parks():
    pol = ControlPolicy(Limits())
    pol.update_link(None, 30.0, 0.0)
    assert decide(pol, 1.0).source == "startup"          # inside the grace period
    assert decide(pol, 100.0).source == "dvcc_lost"
    pol.update_link(None, 30.0, 101.0)
    pol.update_link(52.0, None, 101.0)                  # voltage arrives, current kept
    assert decide(pol, 101.0).source == "dvcc"


def test_link_active_is_independent_of_the_window():
    pol = ControlPolicy(Limits())
    assert not pol.link_active(0.0)
    pol.update_link(52.0, 10.0, 10.0)
    assert pol.link_active(100.0) and not pol.link_active(100.1)
    assert not pol.link_active(float("nan"))
    assert decide(pol, 50.0, window=closed()).source == "schedule_closed"
    assert pol.link_active(50.0)


def test_nan_inputs():
    pol = ControlPolicy(Limits())
    dvcc(pol, 10.0, 0.0)
    assert decide(pol, 1.0, user=None).current_a == 10.0  # type: ignore[arg-type]
    assert decide(pol, float("nan")).source == "dvcc_lost"
    pol.update_link(52.0, 10.0, float("nan"))             # ignored
    assert decide(pol, 1.0).current_a == 10.0


# ---------------------------------------------------------------- zero current

def zpol(**kw):
    return ControlPolicy(Limits(park_on_zero_current=True, **kw))


def test_zero_current_never_parks_by_default():
    pol = ControlPolicy(Limits())
    for step in range(3000):                             # 5 min of a BMS limit of 0 A
        t = step * 0.1
        dvcc(pol, 0.0, t)
        d = decide(pol, t)
        assert (d.source, d.park, d.voltage_v, d.current_a) == ("dvcc", False, 52.0, 0.0)


def test_zero_current_parks_after_hold_and_releases_after_the_dwell():
    pol = zpol()
    for t in (0.0, 5.0, 9.9):
        dvcc(pol, 0.2, t)
        assert decide(pol, t).source == "dvcc"           # still inside park_hold_s
    dvcc(pol, 0.2, 10.0)
    d = decide(pol, 10.0)
    assert (d.source, d.park, d.state, d.current_a) == ("zero_current", True, 0, 0.0)
    for t, amps in ((11.0, 0.6), (12.0, 0.9), (30.0, 5.0), (69.9, 40.0)):
        dvcc(pol, amps, t)                               # bouncing above 1 A inside 60 s
        assert decide(pol, t).source == "zero_current"
    dvcc(pol, 0.9, 70.0)
    assert decide(pol, 70.0).source == "zero_current"    # dwell over, but below release_above_a
    dvcc(pol, 1.0, 70.1)
    d = decide(pol, 70.1)
    assert d.source == "dvcc" and not d.park and d.current_a == 1.0


def test_zero_current_does_not_flap_around_the_thresholds():
    pol = zpol()
    for step in range(600):                              # 0.4 A <-> 0.9 A: hold restarts
        t = step * 0.1
        dvcc(pol, 0.4 if step % 2 == 0 else 0.9, t)
        assert decide(pol, t).source == "dvcc"
    pol = zpol()
    sources = []
    for step in range(900):                              # parked, then jitter below 1.0 A
        t = step * 0.1
        dvcc(pol, 0.4 if step < 120 or step % 2 == 0 else 0.9, t)
        sources.append(decide(pol, t).source)
    first = sources.index("zero_current")
    assert all(x == "dvcc" for x in sources[:first])
    assert all(x == "zero_current" for x in sources[first:])


def test_user_current_limit_zero_parks_only_when_enabled():
    pol = zpol()
    dvcc(pol, 40.0, 0.0)
    assert decide(pol, 0.0, user=0.0).source == "dvcc"
    dvcc(pol, 40.0, 10.0)
    assert decide(pol, 10.0, user=0.0).source == "zero_current"
    dvcc(pol, 40.0, 71.0)
    assert decide(pol, 71.0, user=50.0).source == "dvcc"
    pol = ControlPolicy(Limits())
    dvcc(pol, 40.0, 0.0)
    assert decide(pol, 0.0, user=0.0).source == "dvcc"
    dvcc(pol, 40.0, 100.0)
    assert decide(pol, 100.0, user=0.0).source == "dvcc"


def test_closed_window_resets_the_hold_timer_but_keeps_zero_park():
    pol = zpol()
    dvcc(pol, 0.0, 0.0)
    decide(pol, 0.0)
    decide(pol, 5.0, window=closed())
    dvcc(pol, 0.0, 12.0)
    assert decide(pol, 12.0).source == "dvcc"            # hold restarted
    assert decide(pol, 22.0).source == "zero_current"
    decide(pol, 23.0, window=closed())
    assert decide(pol, 24.0).source == "zero_current"    # latched


# ---------------------------------------------------------------- properties

weird = st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True),
                  st.floats(-1e9, 1e9), st.integers(-10**6, 10**6))
any_t = st.one_of(st.floats(0, 1e6), st.just(float("nan")), st.just(float("inf")))

window_st = st.one_of(
    st.builds(WindowState, open=st.just(True),
              reason=st.sampled_from(["override_on", "schedule_open"])),
    st.builds(WindowState, open=st.just(False),
              reason=st.sampled_from(["mode_off", "override_off", "schedule_closed",
                                      "schedule_unavailable", "no_schedule", "clock_invalid"])))


@st.composite
def limits_st(draw):
    return Limits(max_voltage_v=draw(st.floats(43.7, 57.6)), max_current_a=draw(st.floats(0, 500)),
                  park_on_zero_current=draw(st.booleans()),
                  link_timeout_s=draw(st.floats(1, 1000)), startup_grace_s=draw(st.floats(0, 100)),
                  park_below_a=draw(st.floats(0, 5)), park_hold_s=draw(st.floats(0, 30)),
                  release_above_a=6.0, park_min_s=draw(st.floats(0, 100)))


@settings(max_examples=300, deadline=None)
@given(limits=limits_st(), writes=st.lists(st.tuples(weird, weird, any_t), max_size=6),
       now=any_t, user=weird, window=window_st)
def test_invariants(limits, writes, now, user, window):
    pol = ControlPolicy(limits)
    for v, i, t in writes:
        pol.update_link(v, i, t)
    d = pol.decide(now, user, window)
    assert isinstance(d.voltage_v, float) and isinstance(d.current_a, float)
    assert math.isfinite(d.voltage_v) and math.isfinite(d.current_a)
    assert 43.7 <= d.voltage_v <= limits.max_voltage_v
    assert 0.0 <= d.current_a <= limits.max_current_a
    if not window.open:
        assert d == Decision(43.7, 0.0, window.reason, 0, 0, park=True)
    elif d.source == "dvcc":
        assert not d.park and d.error_code == 0
    else:
        assert d.park and d.current_a == 0.0
        assert d.source in ("startup", "dvcc_lost", "zero_current")
        assert (d.error_code == c.ERROR_LINK_LOST) == (d.source == "dvcc_lost")
