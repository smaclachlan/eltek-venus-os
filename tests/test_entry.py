"""Entry script: configuration errors must not make daemontools spin."""
import importlib.util
import os
import sys

import pytest

_DIR = os.path.join(os.path.dirname(__file__), os.pardir, "dbus-eltek-flatpack2")
_PATH = os.path.join(_DIR, "dbus-eltek-flatpack2.py")


@pytest.fixture(scope="module")
def entry():
    if _DIR not in sys.path:
        sys.path.insert(0, _DIR)
    spec = importlib.util.spec_from_file_location("flatpack2_entry", _PATH)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except ImportError as exc:       # no dbus/gi on this interpreter
        pytest.skip(f"entry script needs dbus bindings: {exc}")
    return mod


def run(entry, tmp_path, ini, extra=()):
    cfg = tmp_path / "config.ini"
    cfg.write_text(ini)
    slept = []
    rc = entry.main(["--config", str(cfg)] + list(extra), sleep=slept.append)
    return rc, slept


def test_interface_not_set_logs_and_sleeps(entry, tmp_path, caplog):
    rc, slept = run(entry, tmp_path, "")
    assert rc == 2 and slept == [60]
    assert "[can] interface is not set" in caplog.text
    assert "BMS-Can" in caplog.text


def test_other_config_error_also_sleeps(entry, tmp_path):
    rc, slept = run(entry, tmp_path, "[can]\ninterface = can1\nbogus = 1\n")
    assert rc == 2 and slept == [60]


def test_unresolvable_interface_sleeps(entry, tmp_path):
    pytest.importorskip("dbus")      # main() imports dbus before resolving the interface
    rc, slept = run(entry, tmp_path, "[can]\ninterface = driver:no_such_driver\n")
    assert rc == 2 and slept == [60]


def test_usage_error_does_not_sleep(entry, tmp_path):
    rc, slept = run(entry, tmp_path, "", ["--sim-schedule", "01:00+6"])
    assert rc == 2 and slept == []
