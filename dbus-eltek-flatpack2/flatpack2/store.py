"""Persistent unit store: serial -> CAN id, serial -> EEPROM fail-safe voltage,
and the lifetime count of EEPROM writes. JSON, written atomically.

    {"units": {"<serial hex>": {"id": 3, "failsafe_v": 52.0}},
     "lifetime_writes": 7}

``id`` may be absent on a record that lost its id to another serial but keeps
its ``failsafe_v`` (an id collision moves the id only). ``failsafe_v`` is the
value last written to, or read back from, that unit; EEPROM is non-volatile,
so the unit still holds it.

``healthy`` means the file loaded cleanly (a missing file is fine) and the
last save worked. A corrupt file is never overwritten, so the owner can look
at it; the store stays unhealthy and the driver writes no EEPROM.
"""
import json
import logging
import math
import os
import tempfile
from typing import Dict, List, Optional

from . import protocol

log = logging.getLogger(__name__)

#: Outside the package directory, so an update or reinstall never touches it.
#: config.default.ini follows this constant.
DEFAULT_STORE_PATH = "/data/conf/dbus-eltek-flatpack2/units.json"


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


def _finite(x: object) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


class UnitStore:
    """``path=None`` keeps everything in memory."""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path
        self._units = {}  # type: Dict[str, Dict[str, Any]]
        self._lifetime = 0
        self._loaded_ok = True
        self._saved_ok = True
        if path:
            self._load(path)
            if self._loaded_ok:
                self._save()    # also proves the location is writable

    @property
    def healthy(self) -> bool:
        return self._loaded_ok and self._saved_ok

    @property
    def lifetime_writes(self) -> int:
        """EEPROM writes ever recorded (driver and CLI)."""
        return self._lifetime

    def get(self, serial: bytes) -> Optional[int]:
        rec = self._units.get(serial.hex())
        return rec.get("id") if rec else None

    def items(self) -> Dict[str, int]:
        """{serial hex: id} for every serial that holds an id."""
        return {k: r["id"] for k, r in self._units.items() if "id" in r}

    def set(self, serial: bytes, unit_id: int) -> None:
        """Give ``unit_id`` to ``serial``; a previous holder loses the id only."""
        key = serial.hex()
        changed = False
        for other, rec in list(self._units.items()):
            if rec.get("id") == unit_id and other != key:
                del rec["id"]
                if not rec:
                    del self._units[other]
                changed = True
        rec = self._units.setdefault(key, {})
        if rec.get("id") != unit_id:
            rec["id"] = unit_id
            changed = True
        if changed:
            self._save()

    def forget(self, serial: bytes) -> None:
        """Drop the id of ``serial`` (its fail-safe record stays)."""
        rec = self._units.get(serial.hex())
        if rec and "id" in rec:
            del rec["id"]
            if not rec:
                del self._units[serial.hex()]
            self._save()

    def get_failsafe(self, serial: bytes) -> Optional[float]:
        rec = self._units.get(serial.hex())
        return rec.get("failsafe_v") if rec else None

    def record_failsafe(self, serials: List[bytes], voltage_v: float,
                        wrote: bool = True) -> None:
        """Remember that ``serials`` hold ``voltage_v``; ``wrote`` also counts
        one EEPROM write (False: the value was only read back)."""
        for serial in serials:
            self._units.setdefault(serial.hex(), {})["failsafe_v"] = float(voltage_v)
        if wrote:
            self._lifetime += 1
        self._save()

    def save(self) -> bool:
        """Try to save now (to recover from a failed save); returns ``healthy``."""
        self._save()
        return self.healthy

    # -- file -------------------------------------------------------------

    def _load(self, path: str) -> None:
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("not a JSON object")
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.error("unit store %s is unreadable (%s); it will not be overwritten and "
                      "EEPROM writes are blocked until it is fixed", path, e)
            self._loaded_ok = False
            return
        count = raw.get("lifetime_writes")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            self._lifetime = count
        units = raw.get("units")
        used = set()
        for key, ent in (units.items() if isinstance(units, dict) else ()):
            if not (_valid_key(key) and isinstance(ent, dict)):
                continue
            rec = {}  # type: Dict[str, Any]
            if _valid_id(ent.get("id")) and ent["id"] not in used:
                rec["id"] = ent["id"]
                used.add(ent["id"])
            if _finite(ent.get("failsafe_v")):
                rec["failsafe_v"] = float(ent["failsafe_v"])
            if rec:
                self._units[key.lower()] = rec

    def _save(self) -> None:
        if not self.path or not self._loaded_ok:
            return
        payload = json.dumps({"units": self._units, "lifetime_writes": self._lifetime},
                             sort_keys=True)
        tmp = None
        try:
            d = os.path.dirname(self.path) or "."
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, prefix=".units-", suffix=".tmp")  # mode 0600
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            tmp = None
            if not self._saved_ok:
                log.info("unit store %s is writable again", self.path)
            self._saved_ok = True
        except OSError as e:
            log.error("cannot write unit store %s: %s", self.path, e)
            self._saved_ok = False
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
