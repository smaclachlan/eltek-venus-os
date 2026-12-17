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
counters, and for the EEPROM write the persisted budget/record) **only if the
send returned True**; after a failure the rest of the tick is skipped and the
frame is retried on a later tick. ``tick(now)`` without ``send`` is the legacy
mode: frames are returned for the caller to send and committed optimistically,
but EEPROM writes and read-backs are never produced, as nothing could confirm
them. ``on_frame`` replies (logins) are still returned for the caller to send.
"""
import errno
import json
import logging
import math
import os
import shutil
import statistics
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import protocol
from .protocol import Frame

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
    default_write_min_interval_s: float = 10.0
    # Strict fail-safe write preconditions (ARCHITECTURE 9): every target
    # unit must have been logged in for this long and refreshed this often.
    failsafe_min_refreshes: int = 3
    failsafe_min_logged_in_s: float = 10.0
    # Experimental read-back of the EEPROM default (unverified on hardware).
    verify_readback: bool = False
    readback_interval_s: float = 3600.0
    # phase 2 (ARCHITECTURE 7.3)
    park_voltage_v: float = 45.6
    # Must stay below PARK_RESUME_MIN_S (see above); validated in config.py.
    park_keepalive_s: float = 3.5
    release_repeats: int = 3
    release_spacing_s: float = 1.0
    eeprom_write_budget_per_day: int = 4
    eeprom_lifetime_cap: int = 100
    eeprom_budget_window_s: float = 86400.0
    eeprom_budget_log_interval_s: float = 3600.0
    park_evidence_current_a: float = 0.3   # "~0 A" for ack-less park detection
    park_evidence_window_s: float = 1.0


# --------------------------------------------------------------------------
# ID store
# --------------------------------------------------------------------------

#: Wall-clock timestamps below this (2025-01-01 UTC) are not trusted.
MIN_VALID_WALL_S = 1735689600.0
#: Tolerance when comparing a stored EEPROM default with the desired one.
DEFAULT_V_TOLERANCE = 0.005
#: Persisted file format version.
STORE_VERSION = 4
#: Default store path (outside the package directory, so a package update or
#: reinstall never touches it). config.default.ini follows this constant.
DEFAULT_STORE_PATH = "/data/conf/dbus-eltek-flatpack2/units.json"
#: Where earlier versions kept the store (inside the package directory).
#: Migrated automatically (see IdStore) and renamed ``units.json.migrated``.
LEGACY_STORE_PATH = "/data/etc/dbus-eltek-flatpack2/units.json"
MIGRATED_SUFFIX = ".migrated"
BACKUP_SUFFIX = ".bak"
_UNSET = object()
#: Minimum spacing of write probes after a failed save.
SAVE_RETRY_S = 30.0


def _valid_id(val: object) -> bool:
    return (isinstance(val, int) and not isinstance(val, bool)
            and protocol.UNIT_ID_MIN <= val <= protocol.UNIT_ID_MAX)


def _valid_key(key: object) -> bool:
    if not (isinstance(key, str) and len(key) == 12):
        return False
    try:
        bytes.fromhex(key)
    except ValueError:
        return False
    return True


def _read_store_file(path: str) -> Tuple[str, Optional[dict]]:
    """Read one store file. Returns ("ok", data), ("missing", None) or
    ("corrupt", None) (unreadable, not JSON, or not a JSON object)."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return "missing", None
    except OSError as e:
        if e.errno == errno.ENOTDIR:      # a parent is not a directory: nothing there
            return "missing", None
        log.error("IdStore: cannot read %s (%s)", path, e)
        return "corrupt", None
    except ValueError as e:
        log.error("IdStore: cannot read %s (%s)", path, e)
        return "corrupt", None
    if not isinstance(raw, dict):
        log.error("IdStore: %s is not a JSON object", path)
        return "corrupt", None
    return "ok", raw


class IdStore:
    """Per-serial persistent state, as JSON. ``path=None`` is in-memory.

    File format (version 4)::

        {"version": 4,
         "units": {"<serial hex>": {"id": 3, "default_v": 52.0, "default_t": 1.7e9}},
         "eeprom_write_times": [1.7e9, ...],
         "eeprom_lifetime_writes": 7,
         "eeprom_invalid_clock_writes": 0}

    ``id`` may be absent (null) on a record that lost its ID to another serial
    but keeps its ``default_v`` (an ID collision moves the ID only).
    ``default_v`` is the last EEPROM default sent to that serial while it was
    logged in (EEPROM is non-volatile, so the unit still holds it);
    ``default_t`` is the wall-clock time of that write. ``eeprom_write_times``
    are the wall-clock times of recent EEPROM writes (the rolling budget);
    ``eeprom_lifetime_writes`` counts every write ever recorded (never pruned;
    the lifetime cap); ``eeprom_invalid_clock_writes`` counts writes made with
    an implausible clock (never pruned; the budget includes them).
    Older files are migrated on load (version 1 has no counters, version 2
    starts the lifetime counter at the number of known timestamps; the old
    format ``{serial_hex: id}`` is accepted too). The file is only rewritten
    when something changes.

    Durability and health (ARCHITECTURE 9):

    * Every save first copies the current *valid* main file to ``<path>.bak``
      (a corrupt main file never overwrites a good backup), then replaces the
      main file atomically.
    * Load order: main file, else ``.bak``, else (neither file exists) a
      genuinely fresh, healthy store. If a file exists but is unreadable or
      corrupt (and no good one can be loaded), ``loaded_ok`` is False.
    * ``last_save_ok`` is False after a failed save, True again after a
      successful one. ``healthy`` = ``loaded_ok and last_save_ok``. The shelf
      never writes EEPROM while the store is unhealthy.
    """

    def __init__(self, path: Optional[str] = None, legacy_path: Any = _UNSET) -> None:
        self.path = path
        if legacy_path is _UNSET:
            legacy_path = LEGACY_STORE_PATH if path == DEFAULT_STORE_PATH else None
        self.legacy_path = legacy_path  # type: Optional[str]
        self.migrated = False
        self._units = {}  # type: Dict[str, Dict[str, Any]]
        self._times = []  # type: List[float]
        self._lifetime = 0
        self._invalid_clock = 0
        self.loaded_ok = True
        self.last_save_ok = True
        self.loaded_from = None  # type: Optional[str]   # "main" | "backup" | None
        self._saved_once = False
        self._probe_at = None  # type: Optional[float]
        if path:
            self._load()

    @classmethod
    def in_memory(cls) -> "IdStore":
        return cls(None)

    @property
    def healthy(self) -> bool:
        return self.loaded_ok and self.last_save_ok

    def _load(self) -> None:
        path = self.path  # type: str  # type: ignore[assignment]
        main_status, raw = _read_store_file(path)
        if main_status == "ok":
            self.loaded_from = "main"
        else:
            bak_status, raw = _read_store_file(path + BACKUP_SUFFIX)
            if bak_status == "ok":
                self.loaded_from = "backup"
                log.warning("IdStore: %s was %s; loaded %s%s",
                            path, main_status, path, BACKUP_SUFFIX)
            else:
                raw = None
                if main_status == "missing" and bak_status == "missing":
                    self._load_legacy()
                    return          # fresh (or migrated) store
                self.loaded_ok = False
                log.error("IdStore: %s and its backup are unusable; "
                          "EEPROM writes are blocked until the store can be saved again",
                          path)
                return
        self._ingest(raw)  # type: ignore[arg-type]

    def _load_legacy(self) -> None:
        """Neither the new file nor its backup exists: take over the legacy
        store (keeps the lifetime write count and per-unit ``default_v``
        records), save it to the new path, then rename the legacy file to
        ``.migrated`` (never deleted). A corrupt legacy file is unhealthy."""
        legacy = self.legacy_path
        if not legacy or legacy == self.path:
            return
        status, raw = _read_store_file(legacy)
        if status == "missing":
            return
        if status != "ok":
            self.loaded_ok = False
            log.error("IdStore: legacy store %s is corrupt; EEPROM writes are blocked",
                      legacy)
            return
        self._ingest(raw)  # type: ignore[arg-type]
        self.loaded_from = "legacy"
        self._save()
        if self.last_save_ok:
            try:
                os.replace(legacy, legacy + MIGRATED_SUFFIX)
                self.migrated = True
                log.info("IdStore: migrated %s to %s", legacy, self.path)
            except OSError as e:
                log.warning("IdStore: migrated store but cannot rename %s: %s", legacy, e)

    def _ingest(self, raw: dict) -> None:
        if isinstance(raw.get("units"), dict):
            units = raw["units"]
            times = raw.get("eeprom_write_times")
            if isinstance(times, list):
                self._times = sorted(float(t) for t in times if _num(t))
            count = raw.get("eeprom_lifetime_writes")
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                self._lifetime = max(count, len(self._times))
            else:
                self._lifetime = len(self._times)   # migrate from version 2
            inv = raw.get("eeprom_invalid_clock_writes")
            if isinstance(inv, int) and not isinstance(inv, bool) and inv >= 0:
                self._invalid_clock = inv
                self._lifetime = max(self._lifetime, inv)
        else:
            # Old format: {serial_hex: id}
            units = {k: {"id": v} for k, v in raw.items()}
        used = set()  # type: Set[int]
        for key, ent in units.items():
            if not (_valid_key(key) and isinstance(ent, dict)):
                continue
            rec = {}  # type: Dict[str, Any]
            if _valid_id(ent.get("id")) and ent["id"] not in used:
                rec["id"] = ent["id"]
                used.add(ent["id"])
            if _num(ent.get("default_v")):
                rec["default_v"] = float(ent["default_v"])
                if _num(ent.get("default_t")):
                    rec["default_t"] = float(ent["default_t"])
            if rec:
                self._units[key.lower()] = rec

    def get(self, serial: bytes) -> Optional[int]:
        rec = self._units.get(serial.hex())
        return rec.get("id") if rec else None

    def items(self) -> Dict[str, int]:
        return {k: r["id"] for k, r in self._units.items() if "id" in r}

    def set(self, serial: bytes, unit_id: int) -> None:
        """Assign ``unit_id`` to ``serial``. If another serial held that ID it
        loses the ID only: its ``default_v`` record is kept."""
        key = serial.hex()
        changed = False
        for other in [k for k, r in self._units.items()
                      if r.get("id") == unit_id and k != key]:
            rec = self._units[other]
            del rec["id"]
            if "default_v" not in rec:
                del self._units[other]
            changed = True
        rec = self._units.get(key)
        if rec is None:
            self._units[key] = {"id": unit_id}
            changed = True
        elif rec.get("id") != unit_id:
            rec["id"] = unit_id
            changed = True
        if changed:
            self._save()

    def get_default(self, serial: bytes) -> Optional[float]:
        rec = self._units.get(serial.hex())
        return rec.get("default_v") if rec else None

    def get_default_time(self, serial: bytes) -> Optional[float]:
        rec = self._units.get(serial.hex())
        return rec.get("default_t") if rec else None

    @property
    def write_times(self) -> List[float]:
        return list(self._times)

    @property
    def lifetime_writes(self) -> int:
        """EEPROM writes ever recorded in this store (driver and CLI)."""
        return self._lifetime

    @property
    def invalid_clock_writes(self) -> int:
        """Writes recorded with an implausible clock (never pruned)."""
        return self._invalid_clock

    def record_write(self, serials: List[bytes], voltage_v: float,
                     wall_ts: Optional[float], times: List[float]) -> None:
        """Persist one EEPROM default write: per-serial value/time and the
        (already pruned and extended) budget timestamps. One atomic save.

        ``wall_ts=None`` means the clock was implausible: the write goes into
        the separate never-pruned counter instead of ``times``."""
        for serial in serials:
            rec = self._units.get(serial.hex())
            if rec is not None:
                rec["default_v"] = float(voltage_v)
                if wall_ts is not None:
                    rec["default_t"] = float(wall_ts)
                else:
                    rec.pop("default_t", None)
        if wall_ts is None:
            self._invalid_clock += 1
        else:
            self._times = sorted(times)
        self._lifetime += 1
        self._save()

    def ensure_saved(self, now: Optional[float] = None) -> bool:
        """Make sure a save has succeeded in this process (a write probe of
        the directory) and return ``healthy``. Called before an EEPROM write
        so an unwritable store can never lose the record of it. After a
        failure the probe is retried at most every ``SAVE_RETRY_S`` (``now``
        is any monotonic clock)."""
        if self.path and (not self._saved_once or not self.last_save_ok):
            if (now is None or self._probe_at is None
                    or now - self._probe_at >= SAVE_RETRY_S):
                self._probe_at = now
                self._save()
        return self.healthy

    def _data(self) -> Dict[str, Any]:
        return {"version": STORE_VERSION, "units": self._units,
                "eeprom_write_times": self._times,
                "eeprom_lifetime_writes": self._lifetime,
                "eeprom_invalid_clock_writes": self._invalid_clock}

    def _save(self) -> None:
        if not self.path:
            return
        self._saved_once = True
        ok = self._write_backup()
        ok = self._write_main() and ok
        if ok != self.last_save_ok:
            if ok:
                log.info("IdStore: %s is writable again", self.path)
        self.last_save_ok = ok

    def _write_atomic(self, path: str, payload: str) -> bool:
        tmp = None
        try:
            d = os.path.dirname(path) or "."
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".units-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            tmp = None
            return True
        except OSError as e:
            log.error("IdStore: cannot write %s: %s", path, e)
            return False
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _write_backup(self) -> bool:
        """Copy the current main file to ``.bak`` if (and only if) it is a
        valid store. A missing main file is fine (first save); a corrupt one
        keeps whatever backup exists."""
        assert self.path
        try:
            with open(self.path, encoding="utf-8") as f:
                text = f.read()
            if not isinstance(json.loads(text), dict):
                return True
        except FileNotFoundError:
            return True
        except (OSError, ValueError):
            # Corrupt/unreadable main: keep the old backup; keep the evidence.
            try:
                shutil.copyfile(self.path, self.path + ".corrupt")
            except OSError:
                pass
            return True
        return self._write_atomic(self.path + BACKUP_SUFFIX, text)

    def _write_main(self) -> bool:
        assert self.path
        return self._write_atomic(self.path, json.dumps(self._data(), sort_keys=True))


def _num(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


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
    # EEPROM default read-back (experimental)
    readback_pending: bool = False
    readback_at: Optional[float] = None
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
    eeprom_budget_exceeded: bool = False  # a wanted write is being skipped (budget
    #                                       or unhealthy store)
    store_healthy: bool = True           # unit store loaded cleanly and last save OK
    store_lifetime_writes: int = 0       # the store's own lifetime write count


# --------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------

def _finite(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


class ShelfManager:
    def __init__(self, cfg: ShelfConfig, id_store: IdStore,
                 initial_eeprom_writes: int = 0,
                 wall_clock: Callable[[], float] = time.time) -> None:
        self.cfg = cfg
        self.wall_clock = wall_clock
        self.id_store = id_store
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
        self._default_last_write = None  # type: Optional[float]
        self._default_invalid_warned = False
        self._desired_default_v = cfg.default_voltage_v  # type: Optional[float]
        # EEPROM budget timestamps are wall-clock and persisted in the store,
        # so the rolling window survives restarts.
        self._write_times = id_store.write_times
        # Externally supplied lifetime count (localsettings); the effective
        # count is max(store, external). Each write bumps both.
        self._external_lifetime = max(0, int(initial_eeprom_writes))
        self._budget_logged_at = None  # type: Optional[float]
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

    def set_external_lifetime_writes(self, count: int) -> None:
        """Supply the lifetime EEPROM write count kept outside the unit store
        (the D-Bus layer mirrors it in localsettings). The effective count is
        the max of this and the store's own, so deleting or corrupting either
        copy never resets the wear history."""
        try:
            n = int(count)
        except (TypeError, ValueError):
            return
        self._external_lifetime = max(self._external_lifetime, n, 0)

    def _lifetime_count(self) -> int:
        return max(self.id_store.lifetime_writes, self._external_lifetime)

    def set_default_voltage(self, voltage_v: Optional[float]) -> None:
        """Set the desired EEPROM default (None: never write). Written when it
        differs from the value persisted for a logged-in serial (never written, or
        a different value). Persisted state makes restarts write nothing."""
        if voltage_v != self._desired_default_v:
            self._default_invalid_warned = False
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
        tick (an EEPROM write stays budget-limited as ever).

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
            dw = self._default_candidate(now)
            if dw is not None:
                cands.append(dw)
            rb = self._readback_candidate(now)
            if rb is not None:
                cands.append(rb)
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
            eeprom_writes=self._lifetime_count(),
            eeprom_budget_exceeded=(not self.id_store.healthy) or self._budget_blocked(now),
            store_healthy=self.id_store.healthy,
            store_lifetime_writes=self.id_store.lifetime_writes)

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
        stored = self.id_store.get(serial)
        if stored is not None and stored not in taken:
            return stored
        others = {v for k, v in self.id_store.items().items() if k != serial.hex()}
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
        self.id_store.set(serial, chosen)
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

    def _has_default(self, serial: bytes, v: float) -> bool:
        """The unit already holds ``v`` in EEPROM (per the persisted record)."""
        stored = self.id_store.get_default(serial)
        return stored is not None and abs(stored - v) <= DEFAULT_V_TOLERANCE

    def _default_want(self, now: float) -> List[bytes]:
        """Serials a write would reach now, or [] if no write is wanted.
        A write is wanted only if a logged-in serial does not already hold the
        desired value (never written, or written with a different value)."""
        v = self._desired_default_v
        if v is None or not self._default_voltage_ok():
            return []
        ready = [s for s, u in self._units.items() if self._is_logged_in(u, now)]
        if not ready:
            return []
        if all(self._has_default(s, v) for s in ready):  # type: ignore[arg-type]
            return []
        return ready

    def _wall(self) -> Optional[float]:
        """Trusted wall-clock time, or None if the clock is implausible."""
        try:
            t = float(self.wall_clock())
        except (TypeError, ValueError, OverflowError):
            return None
        return t if math.isfinite(t) and t >= MIN_VALID_WALL_S else None

    def _prune_times(self) -> None:
        """Drop budget timestamps outside the window. With an implausible
        clock nothing is pruned (conservative: all count)."""
        wall = self._wall()
        if wall is None:
            return
        win = self.cfg.eeprom_budget_window_s
        self._write_times = [t for t in self._write_times if abs(wall - t) < win]

    def _budget_room(self, now: float) -> bool:
        """Rolling-window budget (which includes the never-pruned count of
        invalid-clock writes) and the lifetime cap."""
        self._prune_times()
        used = len(self._write_times) + self.id_store.invalid_clock_writes
        return (used < self.cfg.eeprom_write_budget_per_day
                and not self._lifetime_capped())

    def _lifetime_capped(self) -> bool:
        return self._lifetime_count() >= self.cfg.eeprom_lifetime_cap

    def _persisted_interval_ok(self, serials: List[bytes]) -> bool:
        """Hard guard across restarts: at most one write per serial per
        ``default_write_min_interval_s`` (persisted wall-clock times)."""
        wall = self._wall()
        if wall is None:
            return True
        gap = self.cfg.default_write_min_interval_s
        for s in serials:
            t = self.id_store.get_default_time(s)
            if t is not None and abs(wall - t) < gap:
                return False
        return True

    def _budget_blocked(self, now: float) -> bool:
        return bool(self._default_want(now)) and not self._budget_room(now)

    def _units_settled(self, serials: List[bytes], now: float) -> bool:
        """Every target unit is online, has sent a status frame since its
        current login session began, and has been refreshed at least
        ``failsafe_min_refreshes`` times over at least
        ``failsafe_min_logged_in_s`` seconds."""
        cfg = self.cfg
        for s in serials:
            u = self._units[s]
            if not (u.online and u.session_status_seen and u.session_start is not None
                    and u.session_refreshes >= cfg.failsafe_min_refreshes
                    and now - u.session_start >= cfg.failsafe_min_logged_in_s):
                return False
        return True

    def _default_candidate(self, now: float):
        # EEPROM wear: written only when the desired value changed or a new
        # serial appeared; a burst is coalesced into one broadcast write (unit
        # byte 0 reaches every logged-in rectifier). Strict preconditions
        # (ARCHITECTURE 9): units settled (see _units_settled), store healthy,
        # clock valid, budget/cap/interval OK. The write is recorded only
        # after send() succeeded (see tick), so a failed send retries later.
        ready = self._default_want(now)
        if not ready:
            return None
        if not self._units_settled(ready, now):
            return None
        cfg = self.cfg
        if not self.id_store.ensure_saved(now):
            self._log_blocked(now, "the unit store is unhealthy (unreadable at start "
                                   "or not saving)")
            return None
        if self._wall() is None:
            self._log_blocked(now, "the wall clock is not valid")
            return None
        if not self._budget_room(now):
            if self._lifetime_capped():
                self._log_blocked(now, f"EEPROM lifetime cap ({cfg.eeprom_lifetime_cap} "
                                       "writes) reached; use the CLI to write deliberately")
            else:
                self._log_blocked(now, f"EEPROM write budget ({cfg.eeprom_write_budget_per_day}"
                                       f" per {cfg.eeprom_budget_window_s:.0f} s) exhausted")
            return None
        if (self._default_last_write is not None
                and now - self._default_last_write < self.cfg.default_write_min_interval_s):
            return None
        if not self._persisted_interval_ok(ready):
            return None
        v = self._desired_default_v
        frame = protocol.write_default_voltage(v)  # type: ignore[arg-type]

        def commit() -> None:
            self._default_last_write = now
            self._external_lifetime += 1
            wall = self._wall()
            if wall is not None:
                self._write_times.append(wall)
            self.id_store.record_write(ready, v, wall, self._write_times)  # type: ignore[arg-type]
            for s in ready:
                u = self._units.get(s)
                if u is not None:
                    u.failsafe_verified = None       # unverified until a read-back answers
                    u.readback_pending = self.cfg.verify_readback
        return frame, commit

    def _log_blocked(self, now: float, msg: str) -> None:
        if (self._budget_logged_at is None
                or now - self._budget_logged_at >= self.cfg.eeprom_budget_log_interval_s):
            log.error("EEPROM default write blocked: %s", msg)
            self._budget_logged_at = now

    # -- experimental read-back ---------------------------------------------

    def _readback_candidate(self, now: float):
        """One broadcast read of the EEPROM default (every logged-in unit
        answers), sent once per unit after a successful write and at most once
        per ``readback_interval_s`` per unit. Only if ``verify_readback``."""
        cfg = self.cfg
        if not cfg.verify_readback:
            return None
        due = [u for u in self._units.values()
               if u.readback_pending and self._is_logged_in(u, now)
               and (u.readback_at is None or now - u.readback_at >= cfg.readback_interval_s)]
        if not due:
            return None

        def commit() -> None:
            for u in due:
                u.readback_pending = False
                u.readback_at = now
        return protocol.read_default_voltage(), commit

    def _on_default_voltage(self, unit: Unit, msg: protocol.DefaultVoltage) -> None:
        expected = self.id_store.get_default(unit.serial)
        if expected is None:
            return
        if abs(msg.voltage_v - expected) <= DEFAULT_V_TOLERANCE + 0.005:
            unit.failsafe_verified = True
        else:
            unit.failsafe_verified = False
            log.error("EEPROM default read-back mismatch on unit %s (id %s): "
                      "read %.2f V, wrote %.2f V; the fail-safe is NOT as intended",
                      unit.serial.hex(), unit.unit_id, msg.voltage_v, expected)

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
