"""Tests for flatpack2.store.UnitStore."""
import json
import os
import shutil
import stat

from flatpack2.store import UnitStore

S1 = bytes.fromhex("193800123456")
S2 = bytes.fromhex("193800123457")


def test_roundtrip_and_file_mode(tmp_path):
    path = tmp_path / "units.json"
    s = UnitStore(str(path))
    s.set(S1, 3)
    s.record_failsafe([S1], 52.0)
    again = UnitStore(str(path))
    assert again.get(S1) == 3 and again.get_failsafe(S1) == 52.0
    assert again.lifetime_writes == 1 and again.healthy
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert json.load(open(path))["units"][S1.hex()] == {"id": 3, "failsafe_v": 52.0}


def test_in_memory_store():
    s = UnitStore()
    s.set(S1, 2)
    s.record_failsafe([S1], 48.0, wrote=False)
    assert s.get(S1) == 2 and s.get_failsafe(S1) == 48.0
    assert s.lifetime_writes == 0 and s.healthy


def test_missing_file_is_healthy_and_created(tmp_path):
    path = tmp_path / "sub" / "units.json"
    s = UnitStore(str(path))
    assert s.healthy and path.exists() and s.items() == {}


def test_corrupt_file_is_unhealthy_and_never_overwritten(tmp_path, caplog):
    path = tmp_path / "units.json"
    path.write_text("{not json")
    with caplog.at_level("ERROR"):
        s = UnitStore(str(path))
    assert not s.healthy and caplog.records
    s.set(S1, 1)
    s.record_failsafe([S1], 50.0)
    assert path.read_text() == "{not json"
    assert not s.healthy
    assert list(tmp_path.iterdir()) == [path]      # no backup, no temp file


def test_non_object_json_is_corrupt(tmp_path):
    path = tmp_path / "units.json"
    path.write_text("[1, 2]")
    assert not UnitStore(str(path)).healthy


def test_invalid_entries_are_dropped(tmp_path):
    path = tmp_path / "units.json"
    path.write_text(json.dumps({"units": {
        S1.hex(): {"id": 3, "failsafe_v": 52.0},
        S2.hex(): {"id": 3},                    # duplicate id: loses it, record empty
        "zz": {"id": 4}, "193800123459": {"id": 99, "failsafe_v": "x"}},
        "lifetime_writes": -4}))
    s = UnitStore(str(path))
    assert s.items() == {S1.hex(): 3}
    assert s.lifetime_writes == 0 and s.healthy


def test_id_collision_moves_the_id_only():
    s = UnitStore()
    s.set(S1, 1)
    s.record_failsafe([S1], 48.0)
    s.set(S2, 1)
    assert s.get(S1) is None and s.get(S2) == 1
    assert s.get_failsafe(S1) == 48.0


def test_forget_drops_the_id_and_keeps_the_failsafe_record():
    s = UnitStore()
    s.set(S1, 1)
    s.set(S2, 2)
    s.record_failsafe([S1], 48.0)
    s.forget(S1)
    s.forget(S2)
    assert s.items() == {} and s.get_failsafe(S1) == 48.0


def test_no_rewrite_without_change(tmp_path):
    path = tmp_path / "units.json"
    s = UnitStore(str(path))
    s.set(S1, 1)
    mtime = os.stat(path).st_mtime_ns
    s.set(S1, 1)
    assert os.stat(path).st_mtime_ns == mtime


def test_failed_save_is_unhealthy_and_recovers(tmp_path):
    d = tmp_path / "d"
    s = UnitStore(str(d / "units.json"))
    shutil.rmtree(d)
    d.write_text("in the way")               # saving now fails (not a directory)
    s.set(S1, 1)
    assert not s.healthy and not s.save()
    d.unlink()
    assert s.save() and s.healthy
    assert UnitStore(str(d / "units.json")).get(S1) == 1
