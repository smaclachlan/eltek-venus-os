"""Failure isolation helpers: rate-limited error logs and guarded callbacks.

Only the control core (frame handling, policy, shelf tick) may take the process
down. Everything around it (publishing to D-Bus, velib/ESS callbacks) must not:
a failure there is logged, rate-limited, and the control loop carries on. See
docs/ARCHITECTURE.md section 9 (Robustness).
"""
import functools
import logging
import time
from typing import Any, Callable, Dict, Optional, Tuple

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


def call_guarded(logger: RateLimitedLog, what: str, fn: Callable[..., Any],
                 *args: Any, default: Optional[Any] = None) -> Any:
    """Call ``fn(*args)``; on exception log (rate-limited) and return ``default``."""
    try:
        return fn(*args)
    except Exception:
        logger.error(what, "%s failed", what)
        return default
