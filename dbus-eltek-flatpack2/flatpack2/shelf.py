"""Shelf state machine: unit registry, login/poll scheduling, setpoints.

Origin: a Python port of the protocol work and controller behaviour in
ngustas/eltek-flatpack2-esphome (ESP32/ESPHome, MIT); see NOTICE.

Pure: the clock is injected (``now`` arguments, any monotonic float seconds),
there are no sockets, no sleeping and no dbus. See docs/ARCHITECTURE.md
section 3.3.

Frame ordering inside ``tick``: setpoint, park keepalives, releases, logins,
enumeration prompt, default-voltage write, read-back, then at most one poll.
At most ``ShelfConfig.max_frames_per_tick`` frames are sent per tick; anything
that does not fit stays due and is sent on a later tick.

Send contract (ARCHITECTURE 9): ``tick(now, send)`` hands each frame to
``send(frame) -> bool`` and applies that frame's bookkeeping (next-due times,
counters, and for the EEPROM write the persisted record) **only if the
send returned True**; after a failure the rest of the tick is skipped and the
frame is retried on a later tick. ``tick(now)`` without ``send`` is the legacy
mode: frames are returned for the caller to send and committed optimistically,
but EEPROM writes and read-backs are never produced, as nothing could confirm
them. ``on_frame`` replies (logins) are still returned for the caller to send.
"""
import logging
import math
import statistics
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import protocol
from .protocol import Frame
from .store import UnitStore

log = logging.getLogger(__name__)

STATE_SEVERITY = {
    protocol.STATE_NORMAL: 0,
    protocol.STATE_WALKIN: 1,
    protocol.STATE_WARNING: 2,
    protocol.STATE_ALARM: 3,
}


#: Observed rectifier behaviour these timings must respect (docs/PROTOCOL.md,
#: upstream bench data). A login lapses ~12.8-15 s after the last addressed
#: frame; a parked unit resumes ~5 s after the last park keepalive. If either
#: refresh runs late, the unit silently falls back (to its EEPROM default, or
#: back to charging). config.py enforces the hard limits below.
LOGIN_EXPIRY_MIN_S = 12.8
PARK_RESUME_MIN_S = 5.0
LOGIN_REFRESH_MAX_S = 8.0        # hard limit: leaves >4 s margin to expiry
LOGIN_REFRESH_WARN_S = 6.0
PARK_KEEPALIVE_MAX_S = 4.5       # hard limit: 0.5 s margin to resume
PARK_KEEPALIVE_WARN_S = 4.0


@dataclass
class ShelfConfig:
    # Must stay well below LOGIN_EXPIRY_MIN_S (see above); validated in config.py.
    login_refresh_s: float = 5.0
    login_seen_window_s: float = 60.0   # stop logging in units silent for longer
    # Conservative: below the shortest observed expiry, so we never believe a
    # unit is logged in after it has actually lapsed.
    login_valid_s: float = 12.0
    # Enumeration (upstream): wait ``enum_startup_delay_s`` after start, then
    # ``enum_startup_count`` prompts ``enum_startup_spacing_s`` apart, then one
    # every ``enum_interval_s``.
    enum_startup_delay_s: float = 4.0
    enum_interval_s: float = 30.0
    enum_startup_count: int = 3
    enum_startup_spacing_s: float = 1.5
    # A departed unit's ID is not handed to another serial for this long
    # (upstream ``address_reuse_ms``).
    address_reuse_s: float = 30.0
    setpoint_interval_s: float = 1.0
    capability_interval_s: float = 30.0
    alarm_poll_s: float = 30.0
    alarm_poll_active_s: float = 5.0    # while state is warning/alarm
    identity_retry_s: float = 10.0
    identity_max_attempts: int = 3
    stale_s: float = 3.0
    max_frames_per_tick: int = 4
    max_voltage_v: float = 53.5
    ovp_voltage_v: float = 55.5
    max_unit_current_a: float = 41.7    # per-unit cap (and value when total is None)
    allow_unlimited_current: bool = False  # total None -> FF FF instead of the cap
    default_voltage_v: Optional[float] = None
    # Fail-safe write preconditions (ARCHITECTURE 9): a unit must have been
    # logged in for this long and refreshed this often.
    failsafe_min_refreshes: int = 3
    failsafe_min_logged_in_s: float = 10.0
    # Read the EEPROM default back before and after writing it (experimental
    # frame, unverified on hardware until the CLI bench test).
    readback: bool = False
    # phase 2 (ARCHITECTURE 7.3)
    park_voltage_v: float = 45.6
    # Must stay below PARK_RESUME_MIN_S (see above); validated in config.py.
    park_keepalive_s: float = 3.5
    release_repeats: int = 3
    release_spacing_s: float = 1.0
    eeprom_lifetime_cap: int = 100
    park_evidence_current_a: float = 0.3   # "~0 A" for ack-less park detection
    park_evidence_window_s: float = 1.0


#: Tolerance when comparing an EEPROM default (stored or read back) with the
#: desired one.
DEFAULT_V_TOLERANCE = 0.05
#: Seconds to wait for a read-back reply before treating it as unanswered.
READBACK_TIMEOUT_S = 2.0
#: Same, after a write (the unit may be slow to answer).
CONFIRM_TIMEOUT_S = 15.0
#: Extra writes per unit per process when a read-back disagrees.
WRITE_RETRIES = 2
#: Minimum seconds between "write blocked" log lines.
BLOCKED_LOG_S = 3600.0
#: Minimum seconds between attempts to save a store that failed to save.
SAVE_RETRY_S = 30.0


# --------------------------------------------------------------------------
# Unit / snapshot
# --------------------------------------------------------------------------

@dataclass
class Unit:
    serial: bytes
    unit_id: Optional[int] = None
    logged_in_at: Optional[float] = None   # when we last sent a login
    last_seen_at: Optional[float] = None   # any frame from this unit
    last_status_at: Optional[float] = None
    online: bool = False
    state: Optional[int] = None
    intake_c: Optional[int] = None
    exhaust_c: Optional[int] = None
    current_a: Optional[float] = None
    voltage_v: Optional[float] = None
    input_vac: Optional[int] = None
    capability_a: Optional[float] = None
    model: Optional[str] = None
    part_number: Optional[str] = None
    build_year: Optional[int] = None
    build_month: Optional[int] = None
    build_day: Optional[int] = None
    warning_bits: int = 0
    alarm_bits: int = 0
    parked: bool = False          # *commanded* state (phase 2)
    park_confirmed: bool = False  # ack or ~0 A / 0x10-0x04 evidence seen
    park_sent_at: Optional[float] = None
    park_ack_at: Optional[float] = None
    release_left: int = 0
    release_sent_at: Optional[float] = None
    park_state_seen: Dict[int, float] = field(default_factory=dict)
    # login session (ARCHITECTURE 9): a run of logins without a lapse
    session_start: Optional[float] = None
    session_refreshes: int = 0
    session_status_seen: bool = False   # a Status arrived during this session
    # fail-safe write state machine (ARCHITECTURE 9): None (new) -> "read" ->
    # "reading" -> "write" -> ("read" to confirm) -> "done"; per process.
    fs: Optional[str] = None
    fs_at: float = 0.0               # when the read in flight was sent
    fs_confirm: bool = False         # the read in flight confirms a write
    fs_can_read: bool = False        # this unit has answered a read-back
    fs_writes: int = 0               # writes sent to this unit for the current value
    failsafe_verified: Optional[bool] = None
    # scheduling bookkeeping
    polled: Dict[Tuple[str, int], float] = field(default_factory=dict)
    identity_attempts: Dict[int, int] = field(default_factory=dict)

    @property
    def build_date(self) -> Optional[str]:
        if self.build_year and self.build_month and self.build_day:
            return f"{self.build_year:04d}-{self.build_month:02d}-{self.build_day:02d}"
        return None


@dataclass(frozen=True)
class UnitView:
    serial: bytes
    unit_id: Optional[int]
    online: bool
    logged_in: bool
    state: Optional[int]
    voltage_v: Optional[float]
    current_a: Optional[float]
    input_vac: Optional[int]
    intake_c: Optional[int]
    exhaust_c: Optional[int]
    capability_a: Optional[float]
    model: Optional[str]
    part_number: Optional[str]
    build_date: Optional[str]
    warning_bits: int
    alarm_bits: int
    parked: bool
    park_confirmed: bool = False
    # None until a read-back answers; True when it matched what we wrote.
    failsafe_verified: Optional[bool] = None


@dataclass(frozen=True)
class ShelfSnapshot:
    units: Tuple[UnitView, ...]
    known_count: int
    online_count: int
    logged_in_count: int
    total_current_a: Optional[float]
    bus_voltage_v: Optional[float]      # median of fresh unit voltages
    total_power_w: Optional[float]
    ac_input_v: Optional[float]         # mean over online units
    max_intake_c: Optional[int]
    max_exhaust_c: Optional[int]
    worst_state: Optional[int]
    warning_bits: int                   # OR over all known units
    alarm_bits: int
    total_capability_a: Optional[float]  # sum of known capabilities of online units
    eeprom_writes: int = 0               # EEPROM default writes (lifetime + initial count)
    eeprom_budget_exceeded: bool = False  # a wanted write is skipped (lifetime cap
    #                                       reached or unhealthy store)
    store_healthy: bool = True           # unit store loaded cleanly and last save OK


# --------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------

def _finite(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


class ShelfManager:
    def __init__(self, cfg: ShelfConfig, store: UnitStore) -> None:
        self.cfg = cfg
        self.store = store
        self._units = {}  # type: Dict[bytes, Unit]
        self._by_id = {}  # type: Dict[int, bytes]
        self._assembler = protocol.IdentityAssembler()
        self._target_v = None  # type: Optional[float]
        self._total_current = None  # type: Optional[float]
        self._have_output = False
        self._clamp_warned = False
        self._last_setpoint = None  # type: Optional[float]
        self._enum_sent = 0
        self._enum_last = None  # type: Optional[float]
        self._boot_t = None  # type: Optional[float]
        # Last time anything was heard at a CAN address (any frame carrying a
        # unit field except login requests): gates ID reuse.
        self._id_heard = {}  # type: Dict[int, float]
        self._default_invalid_warned = False
        self._desired_default_v = cfg.default_voltage_v  # type: Optional[float]
        self._blocked_logged_at = None  # type: Optional[float]
        self._save_try_at = None  # type: Optional[float]
        self._parked_cmd = False

    # -- public API --------------------------------------------------------

    @property
    def units(self) -> Dict[bytes, Unit]:
        return self._units

    def set_output(self, voltage_v: float, total_current_a: Optional[float]) -> None:
        if not _finite(voltage_v) or voltage_v < 0:
            log.warning("set_output: ignoring invalid voltage %r", voltage_v)
            return
        v = float(voltage_v)
        if v > self.cfg.max_voltage_v:
            if not self._clamp_warned:
                log.warning("set_output: %.2f V above max %.2f V; clamping",
                            v, self.cfg.max_voltage_v)
                self._clamp_warned = True
            v = self.cfg.max_voltage_v
        else:
            self._clamp_warned = False
        # Lowest voltage we ever command (ARCHITECTURE 9). Applied last so
        # the floor wins even against a misconfigured maximum.
        v = max(v, protocol.VOLTAGE_MIN_V)
        if total_current_a is None:
            self._total_current = None
        elif _finite(total_current_a):
            self._total_current = max(0.0, float(total_current_a))
        else:
            log.warning("set_output: invalid current %r; using 0", total_current_a)
            self._total_current = 0.0
        self._target_v = v
        self._have_output = True

    def set_parked(self, parked: bool) -> None:
        """Command every unit parked (True) or released (False).

        Parked units get a keepalive park frame every ``park_keepalive_s``;
        released units get ``release_repeats`` release frames, spaced
        ``release_spacing_s``. ``Unit.parked`` is the commanded state;
        ``Unit.park_confirmed`` is what the bus showed.
        """
        parked = bool(parked)
        self._parked_cmd = parked
        for u in self._units.values():
            if parked:
                if not u.parked:
                    self._start_park(u)
            elif u.parked:
                u.parked = False
                u.park_confirmed = False
                u.park_sent_at = None
                u.release_left = max(1, self.cfg.release_repeats)
                u.release_sent_at = None

    def set_default_voltage(self, voltage_v: Optional[float]) -> None:
        """Set the desired EEPROM default (None: never write). A change starts
        the per-unit check again (read back / store record, then write)."""
        if voltage_v != self._desired_default_v:
            self._default_invalid_warned = False
            for u in self._units.values():
                u.fs, u.fs_writes, u.failsafe_verified = None, 0, None
        self._desired_default_v = voltage_v

    def on_frame(self, frame: Frame, now: float) -> List[Frame]:
        if self._boot_t is None:
            self._boot_t = now
        msg = protocol.decode(frame)
        if msg is None:
            return []
        if isinstance(msg, protocol.Hello):
            return self._on_discovery(msg.serial, now, announced=True)
        if isinstance(msg, protocol.LoginRequest):
            # The ID in a login request is only what the unit remembers; we
            # never adopt it (upstream logs the unit in with OUR ID, which
            # reassigns it).
            return self._on_discovery(msg.serial, now, announced=False)
        uid = getattr(msg, "unit_id", None)
        if uid is not None:
            self._id_heard[uid] = now
        unit = self._unit_by_id(uid)
        if unit is None:
            return []
        unit.last_seen_at = now
        if isinstance(msg, protocol.Status):
            self._on_status(unit, msg, now)
        elif isinstance(msg, protocol.Capability):
            if 1.0 <= msg.max_current_a <= 60.0:  # reference YAML plausibility range
                unit.capability_a = msg.max_current_a
        elif isinstance(msg, protocol.IdentityChunk):
            self._on_identity(unit, msg)
        elif isinstance(msg, protocol.ParkAck):
            if unit.parked and msg.voltage_v > 0:
                unit.park_ack_at = now
                unit.park_confirmed = True
        elif isinstance(msg, protocol.DefaultVoltage):
            self._on_default_voltage(unit, msg)
        elif isinstance(msg, protocol.AlarmBits):
            if msg.kind == "warning":
                unit.warning_bits = msg.bits
            else:
                unit.alarm_bits = msg.bits
        return []

    def tick(self, now: float,
             send: Optional[Callable[[Frame], bool]] = None) -> List[Frame]:
        """Periodic work. Returns the frames that were sent.

        Send contract: with ``send`` given, each frame is handed to
        ``send(frame)`` in order and its bookkeeping (``commit``: next-due
        times, counters, and above all the EEPROM write record) is applied
        **only if ``send`` returns True**. After a failed send nothing more is
        sent this tick and the frame stays due, so it is retried on a later
        tick.

        Without ``send`` (legacy callers, tests) the returned frames are sent
        by the caller and all bookkeeping is committed optimistically, except
        that **EEPROM writes are never produced**: there is no way to confirm
        them. The driver passes ``send``.
        """
        self._refresh_online(now)
        if self._boot_t is None:
            self._boot_t = now
        cfg = self.cfg
        # candidates: (frame, commit callback)
        cands = []  # type: List[Tuple[Frame, Callable[[], None]]]

        sp = self._setpoint_candidate(now)
        if sp is not None:
            cands.append(sp)
        cands.extend(self._park_candidates(now))
        cands.extend(self._release_candidates(now))
        cands.extend(self._login_candidates(now))
        enum = self._enum_candidate(now)
        if enum is not None:
            cands.append(enum)
        if send is not None:
            fs = self._failsafe_candidate(now)
            if fs is not None:
                cands.append(fs)
        poll = self._poll_candidate(now)
        if poll is not None:
            cands.append(poll)

        out = []  # type: List[Frame]
        for frame, commit in cands[:max(0, cfg.max_frames_per_tick)]:
            if send is not None:
                try:
                    ok = bool(send(frame))
                except Exception:   # noqa: BLE001  (a send must never break the state machine)
                    log.exception("send raised; treating as failed")
                    ok = False
                if not ok:
                    break
            commit()
            out.append(frame)
        return out

    def snapshot(self, now: float) -> ShelfSnapshot:
        self._refresh_online(now)
        units = sorted(self._units.values(),
                       key=lambda u: (u.unit_id is None, u.unit_id or 0, u.serial))
        views = tuple(UnitView(
            serial=u.serial, unit_id=u.unit_id, online=u.online,
            logged_in=self._is_logged_in(u, now), state=u.state, voltage_v=u.voltage_v,
            current_a=u.current_a, input_vac=u.input_vac, intake_c=u.intake_c,
            exhaust_c=u.exhaust_c, capability_a=u.capability_a, model=u.model,
            part_number=u.part_number, build_date=u.build_date,
            warning_bits=u.warning_bits, alarm_bits=u.alarm_bits, parked=u.parked,
            park_confirmed=u.park_confirmed, failsafe_verified=u.failsafe_verified)
            for u in units)
        online = [u for u in units if u.online]
        volts = [u.voltage_v for u in online if u.voltage_v is not None]
        bus_v = statistics.median(volts) if volts else None
        currents = [u.current_a for u in online if u.current_a is not None]
        power = None  # type: Optional[float]
        for u in online:
            v = u.voltage_v if u.voltage_v is not None else bus_v
            if u.current_a is not None and v is not None:
                power = (power or 0.0) + u.current_a * v
        vacs = [u.input_vac for u in online if u.input_vac is not None]
        intakes = [u.intake_c for u in online if u.intake_c is not None]
        exhausts = [u.exhaust_c for u in online if u.exhaust_c is not None]
        states = [u.state for u in online if u.state is not None]
        caps = [u.capability_a for u in online if u.capability_a is not None]
        worst = max(states, key=lambda s: STATE_SEVERITY.get(s, 0)) if states else None
        wbits = 0
        abits = 0
        for u in units:
            wbits |= u.warning_bits
            abits |= u.alarm_bits
        return ShelfSnapshot(
            units=views, known_count=len(units), online_count=len(online),
            logged_in_count=sum(1 for v in views if v.logged_in),
            total_current_a=sum(currents) if currents else None,
            bus_voltage_v=bus_v, total_power_w=power,
            ac_input_v=(sum(vacs) / len(vacs)) if vacs else None,
            max_intake_c=max(intakes) if intakes else None,
            max_exhaust_c=max(exhausts) if exhausts else None,
            worst_state=worst, warning_bits=wbits, alarm_bits=abits,
            total_capability_a=sum(caps) if caps else None,
            eeprom_writes=self.store.lifetime_writes,
            eeprom_budget_exceeded=(not self.store.healthy) or self._write_blocked(),
            store_healthy=self.store.healthy)

    # -- phase 2 -------------------------------------------------------------

    def _start_park(self, u: Unit) -> None:
        u.parked = True
        u.park_confirmed = False
        u.park_sent_at = None
        u.park_ack_at = None
        u.release_left = 0
        u.release_sent_at = None
        u.park_state_seen.clear()

    def _carrying_units(self, now: float) -> List[Unit]:
        """Units that share the output current: every logged-in, unparked
        unit that also sent a status frame within ``login_valid_s``. A brief
        status gap (< login_valid_s) must not raise the per-unit share above the
        total, but a unit silent for longer (still being logged in only because
        we keep refreshing it for ``login_seen_window_s``) stops counting, so
        the remaining units take its share. Parked units carry nothing."""
        return [u for u in self._units.values()
                if not u.parked and self._is_logged_in(u, now)
                and u.last_status_at is not None
                and now - u.last_status_at <= self.cfg.login_valid_s]

    # -- internals -----------------------------------------------------------

    def _is_logged_in(self, u: Unit, now: float) -> bool:
        return (u.logged_in_at is not None and u.unit_id is not None
                and now - u.logged_in_at <= self.cfg.login_valid_s)

    def _refresh_online(self, now: float) -> None:
        for u in self._units.values():
            u.online = (u.last_status_at is not None
                        and now - u.last_status_at <= self.cfg.stale_s)

    def _unit_by_id(self, unit_id: Optional[int]) -> Optional[Unit]:
        serial = self._by_id.get(unit_id) if unit_id is not None else None
        return self._units.get(serial) if serial is not None else None

    def _taken_ids(self, serial: bytes) -> Set[int]:
        return {i for i, s in self._by_id.items() if s != serial}

    def _addr_recent(self, uid: int, now: float) -> bool:
        """Something was heard at this CAN address within ``address_reuse_s``."""
        heard = self._id_heard.get(uid)
        return heard is not None and now - heard < self.cfg.address_reuse_s

    def _addr_quiet(self, uid: int, now: float) -> bool:
        """Nothing heard at this address for ``address_reuse_s``; an address
        never heard counts from this process's start (its persisted owner may
        simply not have spoken yet)."""
        heard = self._id_heard.get(uid)
        if heard is None:
            heard = self._boot_t if self._boot_t is not None else now
        return now - heard >= self.cfg.address_reuse_s

    def _choose_id(self, serial: bytes, now: float) -> Optional[int]:
        """Pick the unit ID for ``serial``: its current ID, else the ID in our
        persisted map, else the first free one. The ID a unit reports is never
        used (upstream: the unit is logged in with OUR ID, which reassigns it).
        A free ID that saw traffic within ``address_reuse_s`` is skipped; if
        every ID is reserved, the one whose previous holder has been silent
        longest (and for at least ``address_reuse_s``) is reused."""
        taken = self._taken_ids(serial)
        unit = self._units.get(serial)
        if unit is not None and unit.unit_id is not None and unit.unit_id not in taken:
            return unit.unit_id
        stored = self.store.get(serial)
        if stored is not None and stored not in taken:
            return stored
        others = {v for k, v in self.store.items().items() if k != serial.hex()}
        rng = range(protocol.UNIT_ID_MIN, protocol.UNIT_ID_MAX + 1)
        for i in rng:
            if i not in taken and i not in others and not self._addr_recent(i, now):
                return i
        # Everything is reserved or recently active: reuse the departed
        # unit's address that has been quiet longest, once it is quiet.
        best = None  # type: Optional[Tuple[float, int]]
        for i in rng:
            if i in taken or not self._addr_quiet(i, now):
                continue
            heard = self._id_heard.get(i, -math.inf)
            if best is None or heard < best[0]:
                best = (heard, i)
        return best[1] if best else None

    def _on_discovery(self, serial: bytes, now: float, announced: bool) -> List[Frame]:
        serial = bytes(serial)
        unit = self._units.get(serial)
        new = unit is None
        chosen = self._choose_id(serial, now)
        if chosen is None:
            log.warning("No free unit id for serial %s (addresses in use or "
                        "recently active); retrying on its next announcement",
                        serial.hex())
            return []
        if unit is None:
            unit = Unit(serial=serial)
            self._units[serial] = unit
            log.info("Discovered rectifier %s", serial.hex())
            if self._parked_cmd:
                self._start_park(unit)
        if unit.unit_id != chosen:
            if unit.unit_id is not None and self._by_id.get(unit.unit_id) == serial:
                del self._by_id[unit.unit_id]
            if new or unit.unit_id is not None:
                log.info("Rectifier %s -> unit id %d", serial.hex(), chosen)
            unit.unit_id = chosen
            self._by_id[chosen] = serial
        # Reusing an ID: the previous holder (persisted only) loses it.
        self.store.set(serial, chosen)
        unit.last_seen_at = now
        # A hello means the unit is not logged in: a new session. A login
        # request (also the reply to an enumeration prompt) starts a new
        # session only if our login had lapsed.
        self._note_login(unit, now, new_session=announced or not self._is_logged_in(unit, now))
        unit.logged_in_at = now
        return [protocol.login(chosen, serial)]

    def _note_login(self, u: Unit, now: float, new_session: bool) -> None:
        """Bookkeeping for a login frame being sent (before ``logged_in_at``
        is updated)."""
        if new_session or u.session_start is None:
            u.session_start = now
            u.session_refreshes = 0
            u.session_status_seen = False
        else:
            u.session_refreshes += 1

    def _on_status(self, unit: Unit, msg: protocol.Status, now: float) -> None:
        prev = unit.state
        unit.last_status_at = now
        unit.online = True
        if unit.session_start is not None and now >= unit.session_start:
            unit.session_status_seen = True
        unit.state = msg.state
        unit.intake_c = msg.intake_c
        unit.exhaust_c = msg.exhaust_c
        unit.current_a = msg.current_a
        unit.voltage_v = msg.voltage_v
        unit.input_vac = msg.input_vac
        if unit.parked:
            self._park_evidence(unit, msg, now)
        if (msg.state == protocol.STATE_NORMAL
                and prev in (protocol.STATE_WARNING, protocol.STATE_ALARM)):
            # Recovered: drop stale bits and re-read soon (reference YAML clears on 04).
            unit.warning_bits = 0
            unit.alarm_bits = 0
            unit.polled.pop(("bits", 0x04), None)
            unit.polled.pop(("bits", 0x08), None)

    def _park_evidence(self, unit: Unit, msg: protocol.Status, now: float) -> None:
        """Ack-less park detection: ~0 A with state alternating 0x10 / 0x04."""
        cfg = self.cfg
        cur = msg.current_a
        if cur is not None and cur >= 1.0:
            # Still sourcing. Tolerate the moment before the first status
            # after an ack, but not a stale confirmation.
            if unit.park_ack_at is None or now - unit.park_ack_at > cfg.park_evidence_window_s:
                unit.park_confirmed = False
            unit.park_state_seen.clear()
            return
        if cur is None or cur > cfg.park_evidence_current_a:
            return
        if msg.state in (protocol.STATE_NORMAL, protocol.STATE_WALKIN):
            unit.park_state_seen[msg.state] = now
        seen = unit.park_state_seen
        if all(now - seen.get(s, -math.inf) <= cfg.park_evidence_window_s
               for s in (protocol.STATE_NORMAL, protocol.STATE_WALKIN)):
            unit.park_confirmed = True

    def _on_identity(self, unit: Unit, chunk: protocol.IdentityChunk) -> None:
        raw = self._assembler.feed(chunk)
        if raw is None:
            return
        sel = chunk.selector
        if sel == protocol.SEL_MODEL:
            unit.model = protocol.identity_text(raw)
        elif sel == protocol.SEL_PART_NUMBER:
            unit.part_number = protocol.identity_text(raw)
        elif sel == protocol.SEL_BUILD_YEAR and len(raw) >= 2:
            unit.build_year = raw[0] | (raw[1] << 8)
        elif sel == protocol.SEL_BUILD_MONTH and len(raw) >= 1:
            unit.build_month = raw[0]
        elif sel == protocol.SEL_BUILD_DAY and len(raw) >= 1:
            unit.build_day = raw[0]

    # -- tick candidates -------------------------------------------------------

    def _setpoint_candidate(self, now: float):
        cfg = self.cfg
        if not self._have_output or self._target_v is None:
            return None
        if (self._last_setpoint is not None
                and now - self._last_setpoint < cfg.setpoint_interval_s):
            return None
        carrying = self._carrying_units(now)
        if not [u for u in self._units.values() if self._is_logged_in(u, now)]:
            return None
        caps = [u.capability_a for u in carrying if u.capability_a is not None]
        cap = min(caps + [cfg.max_unit_current_a])
        n = len(carrying)   # logged-in, unparked units (online or not)
        if self._total_current is None:
            per = None if cfg.allow_unlimited_current else cap
        else:
            per = min(self._total_current / n, cap) if n else 0.0
        if per is not None:
            per = max(per, protocol.CURRENT_MIN_A)   # upstream never sends 0 A
        # Field 2 carries the TARGET voltage (as the reference YAML does), not
        # the units' measured output.
        frame = protocol.setpoint(per, self._target_v, self._target_v, cfg.ovp_voltage_v)

        def commit() -> None:
            self._last_setpoint = now
        return frame, commit

    def _login_candidates(self, now: float):
        cfg = self.cfg
        due = []
        for u in self._units.values():
            if u.unit_id is None or u.last_seen_at is None:
                continue
            if now - u.last_seen_at > cfg.login_seen_window_s:
                continue
            if u.logged_in_at is None or now - u.logged_in_at >= cfg.login_refresh_s:
                due.append(u)
        due.sort(key=lambda u: (u.logged_in_at if u.logged_in_at is not None else -math.inf,
                                u.unit_id))
        res = []
        for u in due:
            def commit(u: Unit = u) -> None:
                self._note_login(u, now, new_session=not self._is_logged_in(u, now))
                u.logged_in_at = now
            res.append((protocol.login(u.unit_id, u.serial), commit))  # type: ignore[arg-type]
        return res

    def _enum_candidate(self, now: float):
        """Boot: wait ``enum_startup_delay_s``, then ``enum_startup_count``
        prompts ``enum_startup_spacing_s`` apart, then every ``enum_interval_s``
        (upstream timings)."""
        cfg = self.cfg
        if self._enum_last is None:
            boot = self._boot_t if self._boot_t is not None else now
            due = now - boot >= cfg.enum_startup_delay_s
        elif self._enum_sent < cfg.enum_startup_count:
            due = now - self._enum_last >= cfg.enum_startup_spacing_s
        else:
            due = now - self._enum_last >= cfg.enum_interval_s
        if not due:
            return None

        def commit() -> None:
            self._enum_sent += 1
            self._enum_last = now
        return protocol.enumeration_prompt(), commit

    def _park_candidates(self, now: float):
        cfg = self.cfg
        res = []
        for u in sorted(self._units.values(), key=lambda x: x.unit_id or 0):
            if not u.parked or u.unit_id is None or not self._is_logged_in(u, now):
                continue
            if u.park_sent_at is not None and now - u.park_sent_at < cfg.park_keepalive_s:
                continue

            def commit(u: Unit = u) -> None:
                u.park_sent_at = now
            res.append((protocol.park(u.unit_id, cfg.park_voltage_v), commit))
        return res

    def _release_candidates(self, now: float):
        cfg = self.cfg
        res = []
        for u in sorted(self._units.values(), key=lambda x: x.unit_id or 0):
            if (u.parked or u.release_left <= 0 or u.unit_id is None
                    or not self._is_logged_in(u, now)):
                continue
            if (u.release_sent_at is not None
                    and now - u.release_sent_at < cfg.release_spacing_s):
                continue

            def commit(u: Unit = u) -> None:
                u.release_sent_at = now
                u.release_left -= 1
            res.append((protocol.release(u.unit_id), commit))
        return res

    def _default_voltage_ok(self) -> bool:
        v = self._desired_default_v
        ok = (_finite(v)
              and protocol.VOLTAGE_MIN_V <= v <= protocol.VOLTAGE_MAX_V  # type: ignore[operator]
              and v <= self.cfg.max_voltage_v)  # type: ignore[operator]
        if not ok and v is not None and not self._default_invalid_warned:
            log.warning("default voltage %r is out of range; EEPROM default not written", v)
            self._default_invalid_warned = True
        return ok

    def _lifetime_capped(self) -> bool:
        return self.store.lifetime_writes >= self.cfg.eeprom_lifetime_cap

    def _write_blocked(self) -> bool:
        """A unit needs a write but the lifetime cap is reached."""
        return self._lifetime_capped() and any(
            u.fs == "write" for u in self._units.values())

    @staticmethod
    def _matches(a: Optional[float], b: Optional[float]) -> bool:
        return a is not None and b is not None and abs(a - b) <= DEFAULT_V_TOLERANCE

    def _settled(self, u: Unit, now: float) -> bool:
        """Online, has sent a status frame since its latest login, and has been
        logged in for ``failsafe_min_logged_in_s`` with at least
        ``failsafe_min_refreshes`` refreshes."""
        cfg = self.cfg
        return bool(u.online and self._is_logged_in(u, now) and u.session_status_seen
                    and u.session_start is not None
                    and u.session_refreshes >= cfg.failsafe_min_refreshes
                    and now - u.session_start >= cfg.failsafe_min_logged_in_s)

    def _failsafe_next(self, u: Unit, v: float) -> None:
        """No (usable) read-back answer: the store's per-serial record decides."""
        if self._matches(self.store.get_failsafe(u.serial), v):
            u.fs = "done"
        else:
            u.fs = "write"

    def _failsafe_candidate(self, now: float):
        """The next fail-safe EEPROM frame, if any (ARCHITECTURE 9).

        Per unit: read back (if enabled) and skip the write when it already
        holds the value; else the store record decides; write (one broadcast,
        recorded only after the send succeeded); confirm by read-back, with at
        most ``WRITE_RETRIES`` further writes per unit."""
        v = self._desired_default_v
        if v is None or not self._default_voltage_ok():
            return None
        cfg = self.cfg
        for u in self._units.values():
            if u.fs == "reading" and now - u.fs_at >= (
                    CONFIRM_TIMEOUT_S if u.fs_confirm else READBACK_TIMEOUT_S):
                if u.fs_confirm:
                    u.fs = "done"               # unconfirmed; failsafe_verified stays None
                else:
                    self._failsafe_next(u, v)
            elif u.fs is None and self._settled(u, now):
                if cfg.readback:
                    u.fs, u.fs_confirm = "read", False
                else:
                    self._failsafe_next(u, v)
        asking = [u for u in self._units.values() if u.fs == "read"]
        if asking:
            def commit_read() -> None:
                for u in asking:
                    u.fs, u.fs_at = "reading", now
            return protocol.read_default_voltage(), commit_read
        # A broadcast write reaches every logged-in unit, so all must be settled.
        logged = [u for u in self._units.values() if self._is_logged_in(u, now)]
        targets = [u for u in logged if u.fs == "write"]
        if (not targets or any(u.fs == "reading" for u in logged)
                or not all(self._settled(u, now) for u in logged)):
            return None
        if not self._store_ready(now):
            self._log_blocked(now, "the unit store is unhealthy (unreadable at start "
                                   "or not saving)")
            return None
        if self._lifetime_capped():
            self._log_blocked(now, f"EEPROM lifetime cap ({cfg.eeprom_lifetime_cap} writes) "
                                   "reached; use the CLI to write deliberately")
            return None

        def commit_write() -> None:
            self.store.record_failsafe([u.serial for u in targets], v)
            for u in targets:
                u.fs_writes += 1
                u.failsafe_verified = None
                if u.fs_can_read:                    # confirm by reading it back
                    u.fs, u.fs_confirm = "read", True
                else:
                    u.fs = "done"
        return protocol.write_default_voltage(v), commit_write

    def _store_ready(self, now: float) -> bool:
        """The store is healthy; if a save failed, retry it now and then."""
        if (not self.store.healthy and self._save_try_at is not None
                and now - self._save_try_at < SAVE_RETRY_S):
            return False
        if not self.store.healthy:
            self._save_try_at = now
            self.store.save()
        return self.store.healthy

    def _log_blocked(self, now: float, msg: str) -> None:
        if (self._blocked_logged_at is None
                or now - self._blocked_logged_at >= BLOCKED_LOG_S):
            log.error("EEPROM default write blocked: %s", msg)
            self._blocked_logged_at = now

    def _on_default_voltage(self, unit: Unit, msg: protocol.DefaultVoltage) -> None:
        v = self._desired_default_v
        if unit.fs != "reading" or v is None:
            return
        unit.fs_can_read = True
        if self._matches(msg.voltage_v, v):
            if not unit.fs_confirm:
                self.store.record_failsafe([unit.serial], v, wrote=False)
            unit.fs, unit.failsafe_verified = "done", True
        elif unit.fs_confirm and unit.fs_writes > WRITE_RETRIES:
            unit.fs, unit.failsafe_verified = "done", False
            log.error("EEPROM default read-back mismatch on unit %s (id %s): read %.2f V, "
                      "wanted %.2f V; giving up, the fail-safe is NOT as intended",
                      unit.serial.hex(), unit.unit_id, msg.voltage_v, v)
        else:
            unit.fs = "write"

    def _poll_candidate(self, now: float):
        """Pick the single most overdue poll across all online units."""
        cfg = self.cfg
        best = None
        for u in self._units.values():
            if not u.online or u.unit_id is None:
                continue
            items = [(("cap", 0), cfg.capability_interval_s,
                      protocol.read_capability(u.unit_id))]
            for sel in (protocol.SEL_MODEL, protocol.SEL_PART_NUMBER, protocol.SEL_BUILD_YEAR,
                        protocol.SEL_BUILD_MONTH, protocol.SEL_BUILD_DAY):
                if self._identity_has(u, sel):
                    continue
                if u.identity_attempts.get(sel, 0) >= cfg.identity_max_attempts:
                    continue
                items.append((("id", sel), cfg.identity_retry_s,
                              protocol.read_identity(u.unit_id, sel)))
            active = u.state in (protocol.STATE_WARNING, protocol.STATE_ALARM)
            bits_iv = cfg.alarm_poll_active_s if active else cfg.alarm_poll_s
            items.append((("bits", 0x04), bits_iv, protocol.read_warnings(u.unit_id)))
            items.append((("bits", 0x08), bits_iv, protocol.read_alarms(u.unit_id)))
            for key, interval, frame in items:
                last = u.polled.get(key)
                due_at = -math.inf if last is None else last + interval
                if due_at <= now and (best is None or due_at < best[0]):
                    best = (due_at, u, key, frame)
        if best is None:
            return None
        _, unit, key, frame = best

        def commit() -> None:
            unit.polled[key] = now
            if key[0] == "id":
                unit.identity_attempts[key[1]] = unit.identity_attempts.get(key[1], 0) + 1
        return frame, commit

    @staticmethod
    def _identity_has(u: Unit, sel: int) -> bool:
        return {
            protocol.SEL_MODEL: u.model,
            protocol.SEL_PART_NUMBER: u.part_number,
            protocol.SEL_BUILD_YEAR: u.build_year,
            protocol.SEL_BUILD_MONTH: u.build_month,
            protocol.SEL_BUILD_DAY: u.build_day,
        }[sel] is not None
