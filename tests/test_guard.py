"""Failure isolation helpers (flatpack2.guard)."""
import logging

from flatpack2.guard import RateLimitedLog, call_guarded, guarded

LOG = logging.getLogger("test.guard")


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_rate_limited_log_emits_once_per_interval_with_suppressed_count(caplog):
    clock = Clock()
    rl = RateLimitedLog(LOG, interval_s=60.0, clock=clock)
    with caplog.at_level("ERROR"):
        try:
            raise ValueError("boom")
        except ValueError:
            assert rl.error("k", "thing %s failed", "x") is True
            clock.t = 10.0
            assert rl.error("k", "thing %s failed", "x") is False
            clock.t = 59.0
            assert rl.error("k", "thing %s failed", "x") is False
            assert rl.error("other", "different") is True        # keys are independent
            clock.t = 61.0
            assert rl.error("k", "thing %s failed", "x") is True
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs[0] == "thing x failed"
    assert msgs[-1] == "thing x failed (2 similar errors suppressed)"
    assert caplog.records[0].exc_info is not None                 # traceback attached


def test_guarded_returns_default_and_logs_instead_of_raising(caplog):
    rl = RateLimitedLog(LOG, clock=Clock())

    class Svc:
        @guarded(rl, "write", False)
        def write(self, path, value):
            raise RuntimeError("settings gone")

        @guarded(rl, "ok", False)
        def fine(self, v):
            return v

    assert Svc().write("/x", 1) is False
    assert Svc().fine(True) is True
    assert "write failed" in caplog.text


def test_call_guarded():
    rl = RateLimitedLog(LOG, clock=Clock())
    assert call_guarded(rl, "x", lambda a: a + 1, 1) == 2
    assert call_guarded(rl, "x", lambda a: a / 0, 1, default="d") == "d"
