"""Where the charge schedule comes from: ESS, or the driver's own slots.

Pure: no IO, no clock (``now`` is injected, monotonic seconds), no dbus. See
docs/ARCHITECTURE.md section 2, "Schedule source".

``ScheduleRouter`` picks the source and hands out *its* slots and *its* minimum
SOC together. The two are never mixed: with the internal schedule nothing is
taken from ESS (no slots, minimum SOC or "Keep batteries charged"), because those
settings cannot be reached in the GUI while ESS is off and may be stale.
"""
import dataclasses
import logging
import math
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from .soc import SocInputs
from .window import ScheduleSlot

log = logging.getLogger(__name__)

# ---- /Settings/Schedule/Source ---------------------------------------------
SOURCE_ESS = 0
SOURCE_INTERNAL = 1
SOURCE_AUTO = 2
#: The names used for it in config.ini ([soc] schedule_source).
SOURCE_NAMES = {"ess": SOURCE_ESS, "internal": SOURCE_INTERNAL, "auto": SOURCE_AUTO}

# ---- the source in use, published as /Control/ScheduleSource ----------------
ACTIVE_ESS = "ess"
ACTIVE_INTERNAL = "internal"
#: Automatic, and it is not known yet whether ESS is there: the shelf parks.
ACTIVE_DETECTING = "detecting"

#: Automatic uses the internal schedule only after ESS has been reported absent
#: for this long without a break: the report also appears for a moment while the
#: Multi starts or restarts. ESS showing up takes effect at once.
ESS_ABSENT_HOLD_S = 60.0


@dataclass(frozen=True)
class ScheduleSettings:
    source: object = SOURCE_ESS
    #: The internal slots; ``None`` = unreadable (parks).
    slots: Optional[Tuple[ScheduleSlot, ...]] = ()
    #: The internal minimum SOC in %; 0 = no charging outside the slots.
    min_soc: object = 0


class ScheduleRouter:
    """``settings``: the GX settings, read every tick. ``ess_present``: True, False,
    or None when that cannot be told (the last known answer is then kept)."""

    def __init__(self, settings: Callable[[], ScheduleSettings],
                 ess_present: Callable[[], Optional[bool]]) -> None:
        self._settings = settings
        self._ess_present = ess_present
        self._ess_slots = None  # type: Optional[List[ScheduleSlot]]
        self._detected = ACTIVE_DETECTING
        self._absent_since = None  # type: Optional[float]
        self._min_soc = None  # type: Optional[float]
        self.active = ACTIVE_DETECTING

    def set_ess_slots(self, slots: Optional[List[ScheduleSlot]]) -> None:
        """The ESS schedule changed (``None`` = unreadable)."""
        self._ess_slots = slots

    def _detect(self, now: float) -> str:
        """Follow ESS's presence; runs in every mode so Automatic is ready to use."""
        present = self._ess_present()
        if present is False:
            if self._absent_since is None:
                self._absent_since = now
            if now - self._absent_since >= ESS_ABSENT_HOLD_S:
                self._detected = ACTIVE_INTERNAL
        else:
            self._absent_since = None
            if present:
                self._detected = ACTIVE_ESS
        return self._detected

    def update(self, now: float) -> Optional[List[ScheduleSlot]]:
        """Choose the source; return its slots (``None`` = unavailable: park)."""
        st = self._settings()
        detected = self._detect(now)
        if st.source == SOURCE_INTERNAL:
            active = ACTIVE_INTERNAL
        elif st.source == SOURCE_AUTO:
            active = detected
        else:
            active = ACTIVE_ESS
        if active != self.active:
            log.info("charge schedule source: %s", active)
            self.active = active
        self._min_soc = _min_soc(st.min_soc)
        if active == ACTIVE_ESS:
            return self._ess_slots
        if active == ACTIVE_INTERNAL and st.slots is not None:
            return list(st.slots)
        return None

    def soc_inputs(self, inputs: SocInputs) -> SocInputs:
        """``inputs`` with the minimum SOC and "keep charged" of the active source."""
        if self.active == ACTIVE_ESS:
            return inputs
        min_soc = self._min_soc if self.active == ACTIVE_INTERNAL else None
        return dataclasses.replace(inputs, min_soc=min_soc, keep_charged=False)


def _min_soc(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None
