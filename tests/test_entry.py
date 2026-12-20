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


# --- shutdown, watch and worker plumbing --------------------------

class FakeLoop:
    def __init__(self):
        self.quit_calls = 0

    def quit(self):
        self.quit_calls += 1


def test_signal_handler_flushes_then_quits_and_removes_itself(entry, caplog):
    caplog.set_level("INFO")
    order = []
    loop = FakeLoop()
    handler = entry.make_signal_handler(loop, lambda: order.append("flush"), "SIGTERM")
    loop.quit = lambda: order.append("quit")
    assert handler() is False                   # GLib.SOURCE_REMOVE
    assert order == ["flush", "quit"]
    assert "SIGTERM received" in caplog.text


def test_signal_handler_quits_even_if_flush_fails(entry, caplog):
    loop = FakeLoop()

    def bad_flush():
        raise OSError("localsettings gone")

    handler = entry.make_signal_handler(loop, bad_flush, "SIGINT")
    assert handler(15, None) is False           # accepts (signum, frame) too
    assert loop.quit_calls == 1
    assert "flushing settings failed" in caplog.text


class FakeGLib:
    def __init__(self):
        self.next_id = 1
        self.sources = {}
        self.removed = []

    def add(self, fd, cb):
        sid = self.next_id
        self.next_id += 1
        self.sources[sid] = (fd, cb)
        return sid

    def remove(self, sid):
        self.removed.append(sid)
        del self.sources[sid]


def test_io_watch_always_removes_and_readds_on_attach(entry):
    glib = FakeGLib()
    fds = iter([10, 11, 12])
    w = entry.IoWatch(glib.add, glib.remove, lambda: next(fds), lambda: True)
    w.attach()
    assert [fd for fd, _ in glib.sources.values()] == [10]
    w.attach()                                  # reopen: new descriptor, old watch removed
    assert glib.removed == [1] and [fd for fd, _ in glib.sources.values()] == [11]
    w.detach()
    w.detach()                                  # idempotent
    assert glib.sources == {} and not w.attached


def test_io_watch_dropped_when_handler_says_link_is_down(entry):
    glib = FakeGLib()
    keep = [True]
    w = entry.IoWatch(glib.add, glib.remove, lambda: 5, lambda: keep[0])
    w.attach()
    cb = glib.sources[1][1]
    assert cb(5, 1) is True and w.attached
    keep[0] = False
    assert cb(5, 1) is False and not w.attached    # GLib removes it on False
    assert glib.removed == []                      # we must not remove it a second time


def test_io_watch_detach_inside_callback_returns_false_without_double_remove(entry):
    glib = FakeGLib()
    holder = {}

    def handler():
        holder["w"].detach()                       # Driver._fail -> on_link_down
        return True                                # whatever the driver returned

    w = entry.IoWatch(glib.add, glib.remove, lambda: 5, handler)
    holder["w"] = w
    w.attach()
    assert glib.sources[1][1](5, 1) is False
    assert glib.removed == [] and not w.attached


def test_thread_executor_hands_result_back_through_idle_add(entry):
    idle = []
    started = []

    class InlineThread:
        def __init__(self, target, name, daemon):
            self.target, self.name, self.daemon = target, name, daemon

        def start(self):
            started.append(self.name)
            self.target()                           # "worker" runs now

    ex = entry.make_thread_executor(lambda fn, *a: idle.append((fn, a)), InlineThread)
    got = []
    ex(lambda: True, got.append)
    assert started == ["link-recovery"] and got == []   # not on the worker's thread yet
    fn, args = idle.pop()
    assert fn(*args) is False and got == [True]         # on the mainloop, run once

    def boom():
        raise OSError("ip hung")

    ex(boom, got.append)
    fn, args = idle.pop()
    fn(*args)
    assert got == [True, False]


def test_thread_executor_really_uses_another_thread(entry):
    import threading
    seen = {}
    done_evt = threading.Event()
    idle = []

    def work():
        seen["thread"] = threading.current_thread().name
        return True

    ex = entry.make_thread_executor(lambda fn, *a: (idle.append((fn, a)), done_evt.set()))
    ex(work, lambda r: None)
    assert done_evt.wait(5)
    assert seen["thread"] == "link-recovery" != threading.current_thread().name


def test_simulation_uses_an_in_memory_store(entry, tmp_path, monkeypatch):
    monkeypatch.setattr(entry, "DEFAULT_STORE_PATH", str(tmp_path / "units.json"))
    assert entry.make_store(True).path is None
    assert not (tmp_path / "units.json").exists()
    assert entry.make_store(False).path == str(tmp_path / "units.json")


def test_shutdown_survives_failing_steps(entry, caplog):
    closed = []

    def flush():
        raise RuntimeError("localsettings has gone")

    entry.shutdown(flush, lambda: closed.append(1))     # must not raise
    assert closed == [1]                                # and still closes the transport
    assert "flushing settings failed" in caplog.text

    def close():
        raise OSError("already closed")

    entry.shutdown(lambda: None, close)
    assert "closing the transport failed" in caplog.text


def test_soc_args_wire_controller_inputs_and_settings(entry):
    class Mon:
        inputs = staticmethod(lambda: "inputs")

    class Svc:
        soc_settings = staticmethod(lambda: "settings")

    from flatpack2.soc import SocController
    args = entry.make_soc_args(Svc(), Mon(), 60.0)
    assert set(args) == {"soc", "soc_inputs", "soc_settings"}
    assert isinstance(args["soc"], SocController)
    assert args["soc_inputs"]() == "inputs" and args["soc_settings"]() == "settings"
