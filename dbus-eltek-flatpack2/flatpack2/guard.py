"""Failure isolation helpers: rate-limited error logs and guarded callbacks.

Only the control core (frame handling, policy, shelf tick) may take the process
down. Everything around it (publishing to D-Bus, velib/ESS callbacks) must not:
a failure there is logged, rate-limited, and the control loop carries on. See
docs/ARCHITECTURE.md section 7.
"""
import functools
import logging
import time
from typing import Any, Callable, Dict, Tuple

#: Default minimum spacing of repeated error logs of the same kind.
LOG_INTERVAL_S = 60.0


class RateLimitedLog:
    """Log errors with a traceback, at most once per ``interval_s`` per key.
    The next message after a quiet-down says how many were suppressed."""

    def __init__(self, logger: logging.Logger, interval_s: float = LOG_INTERVAL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._log = logger
        self._interval = interval_s
        self._clock = clock
        self._state: Dict[str, Tuple[float, int]] = {}

    def error(self, key: str, message: str, *args: Any) -> bool:
        """Log ``message % args`` (with the current exception, if any). Returns
        True if it was emitted, False if suppressed."""
        now = self._clock()
        last, suppressed = self._state.get(key, (None, 0))
        if last is not None and now - last < self._interval:
            self._state[key] = (last, suppressed + 1)
            return False
        if suppressed:
            message += " (%d similar errors suppressed)"
            args = args + (suppressed,)
        self._state[key] = (now, 0)
        self._log.error(message, *args, exc_info=True)
        return True


class RepeatedCondition:
    """Log a recurring condition (bus-off, link lost) without flooding.

    The first occurrence is logged at ERROR. Repeats are counted and
    summarised at most once per ``interval_s`` ("still ..., N occurrences
    since ..."). ``cleared`` logs once at INFO and re-arms.
    """

    def __init__(self, logger: logging.Logger, interval_s: float = 600.0,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time) -> None:
        self._log = logger
        self._interval = interval_s
        self._clock = clock
        self._wall = wall
        self._since = None  # type: Any       # wall time of the first occurrence
        self._last = 0.0                      # clock of the last log line
        self._count = 0

    @property
    def active(self) -> bool:
        return self._since is not None

    def occurred(self, message: str, *args: Any) -> None:
        now = self._clock()
        if self._since is None:
            self._since, self._last, self._count = self._wall(), now, 1
            self._log.error(message, *args)
            return
        self._count += 1
        if now - self._last >= self._interval:
            self._last = now
            since = time.strftime("%H:%M:%S", time.localtime(self._since))
            self._log.error("still " + message + " (%d occurrences since %s)",
                            *(args + (self._count, since)))

    def cleared(self, message: str, *args: Any) -> None:
        if self._since is not None:
            self._since, self._count = None, 0
            self._log.info(message, *args)


def guarded(logger: RateLimitedLog, what: str, default: Any = None,
            ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator: an exception in the wrapped callback is logged (rate-limited)
    and ``default`` returned instead of propagating (e.g. False rejects a D-Bus
    write)."""
    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            try:
                return fn(*args, **kwargs)
            except Exception:
                logger.error(what, "%s failed", what)
                return default
        return wrapper
    return deco
