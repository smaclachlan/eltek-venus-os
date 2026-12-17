#!/usr/bin/env python3
"""Entry point: Eltek Flatpack2 shelf as a DVCC-managed Venus OS alternator service.

Thin by design: parse args, build objects, run the GLib mainloop. Logic lives in
flatpack2/driver.py (orchestration) and flatpack2/dbusservice.py (D-Bus glue).
"""
import argparse
import logging
import os
import signal
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
for _p in ("/opt/victronenergy/dbus-systemcalc-py/ext/velib_python",
           os.path.join(HERE, "..", "ext", "velib_python")):
    if os.path.isdir(_p):
        sys.path.insert(1, _p)
        break

from flatpack2 import config as config_mod  # noqa: E402
from flatpack2.control import ControlPolicy  # noqa: E402
from flatpack2.dbusservice import (  # noqa: E402
    EssScheduleMonitor,
    FlatpackDbusService,
    MemorySettings,
    parse_sim_schedule,
    with_resolved_interface,
)
from flatpack2.driver import Driver, SocketCanSupervisor  # noqa: E402
from flatpack2.shelf import IdStore, ShelfManager  # noqa: E402
from flatpack2.simulator import BatteryModel, SimulatedShelf, make_units  # noqa: E402
from flatpack2.transport import (  # noqa: E402
    LinkConfigurator,
    LoopbackPair,
    SocketCanTransport,
    TransportError,
    resolve_interface,
)
from flatpack2.window import WindowController  # noqa: E402

log = logging.getLogger("dbus-eltek-flatpack2")

#: Seconds to wait before exiting on a configuration error, so daemontools
#: (which restarts a dead service after ~1 s) does not spin a tight restart loop.
ERROR_SLEEP_S = 60

TICK_MS = 100
SIM_TICK_MS = 10


class IoWatch:
    """The GLib I/O watch on the CAN socket.

    ``add(fd, callback) -> id`` and ``remove(id)`` are GLib's ``io_add_watch`` and
    ``source_remove`` (injected so this can be tested without GLib). ``attach``
    always removes any existing watch first and adds a fresh one: after a
    transport reopen the file descriptor is a new one, and a stale watch on a
    closed descriptor would spin the mainloop. ``detach`` is safe to call from
    inside the callback (the source is then dropped when the callback returns).
    """

    def __init__(self, add, remove, fileno, handler):
        self._add = add
        self._remove = remove
        self._fileno = fileno
        self._handler = handler        # () -> bool: keep the watch?
        self._id = None
        self._in_callback = False
        self._drop_current = False

    @property
    def attached(self):
        return self._id is not None

    def _dispatch(self, fd, condition):
        self._in_callback = True
        self._drop_current = False
        try:
            keep = bool(self._handler())
        finally:
            self._in_callback = False
        if not keep or self._drop_current:
            if not self._drop_current:
                self._id = None
            return False
        return True

    def attach(self):
        self.detach()
        self._id = self._add(self._fileno(), self._dispatch)

    def detach(self):
        if self._id is None:
            return
        source, self._id = self._id, None
        if self._in_callback:
            self._drop_current = True   # the running callback returns False
        else:
            self._remove(source)


def make_thread_executor(idle_add, thread_factory=threading.Thread):
    """Driver executor: run ``work()`` in a worker thread, then ``done(result)``
    on the mainloop via ``idle_add`` (GLib.idle_add). A worker error reports
    ``False``. One recovery runs at a time (the Driver guarantees it)."""
    def once(done, result):
        try:
            done(result)
        except Exception:
            log.exception("link recovery hand-back failed")
        return False                      # run once

    def executor(work, done):
        def target():
            try:
                result = work()
            except Exception:
                log.exception("link recovery worker failed")
                result = False
            idle_add(once, done, result)

        thread_factory(target=target, name="link-recovery", daemon=True).start()
    return executor


def make_signal_handler(mainloop, flush, name="signal"):
    """SIGTERM/SIGINT: flush the persisted settings and stop the mainloop; main()
    then closes the transport and returns 0. Returns False (GLib.SOURCE_REMOVE)."""
    def handler(*_args):
        log.info("%s received: shutting down", name)
        try:
            flush()
        except Exception:
            log.exception("flushing settings failed")
        mainloop.quit()
        return False
    return handler


def fail_slowly(sleep=None):
    """Exit status 2 after ERROR_SLEEP_S, for errors only an edit can fix."""
    (sleep or time.sleep)(ERROR_SLEEP_S)
    return 2


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Eltek Flatpack2 driver for Venus OS")
    ap.add_argument("--config", help="config.ini path (default: config.ini next to the script)")
    ap.add_argument("--interface", help="override [can] interface (name or driver:<name>)")
    ap.add_argument("--simulate", type=int, metavar="N",
                    help="run N simulated rectifiers in-process; no CAN hardware needed")
    ap.add_argument("--sim-schedule", metavar="HH:MM+HOURS",
                    help="with --simulate: fake every-day charge window (e.g. 01:00+6) "
                         "instead of reading the ESS schedule from localsettings")
    ap.add_argument("--debug", action="store_true")
    return ap.parse_args(argv)


def main(argv=None, sleep=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    sim_slot = None
    if args.sim_schedule:
        if not args.simulate:
            log.error("--sim-schedule needs --simulate")
            return 2
        try:
            sim_slot = parse_sim_schedule(args.sim_schedule)
        except ValueError as exc:
            log.error("--sim-schedule: %s", exc)
            return 2
    try:
        # --interface / --simulate supply the interface themselves.
        cfg = config_mod.load(args.config,
                              require_interface=not (args.interface or args.simulate))
        if args.interface:
            cfg = config_mod.replace_interface(cfg, args.interface)
    except config_mod.InterfaceNotSetError as exc:
        # Not an error to retry: waiting for the owner to choose a CAN port.
        log.error("%s", exc)
        log.error("Not starting. Waiting %d s before exiting so the service does not "
                  "restart in a loop; set [can] interface, then run restart.sh.",
                  ERROR_SLEEP_S)
        return fail_slowly(sleep)
    except config_mod.ConfigError as exc:
        log.error("configuration error: %s", exc)
        return fail_slowly(sleep)

    import dbus
    import dbus.mainloop.glib
    from gi.repository import GLib
    from ve_utils import exit_on_error

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    mainloop = GLib.MainLoop()
    clock = time.monotonic

    sim = None
    supervisor = None
    if args.simulate:
        pair = LoopbackPair()
        transport = pair.driver
        transport.open()
        pair.simulator.open()
        sim = SimulatedShelf(pair.simulator, make_units(args.simulate), BatteryModel())
        cfg = with_resolved_interface(cfg, "sim")
    else:
        try:
            ifname = resolve_interface(cfg.can.interface)
        except (TransportError, ValueError, OSError) as exc:
            log.error("cannot resolve CAN interface: %s", exc)
            return fail_slowly(sleep)
        cfg = with_resolved_interface(cfg, ifname)
        # Link configuration is done by the supervisor (rate-limited, re-done on link loss).
        transport = SocketCanTransport(ifname, bitrate=cfg.can.bitrate, configure_link=False)
        configurator = LinkConfigurator(force_reconfigure=cfg.can.force_reconfigure)
        supervisor = SocketCanSupervisor(transport, configurator, cfg.can.bitrate,
                                         cfg.can.restart_ms, cfg.can.configure_link)

    policy = ControlPolicy(cfg.limits)

    settings = None
    if args.simulate:
        # same bus selection as VeDbusService
        bus = dbus.SessionBus() if "DBUS_SESSION_BUS_ADDRESS" in os.environ \
            else dbus.SystemBus()
        if "com.victronenergy.settings" not in bus.list_names():
            log.warning("no localsettings service: using in-memory settings (simulate)")
            settings = MemorySettings(FlatpackDbusService.default_settings(cfg))
    service = FlatpackDbusService(cfg, policy, clock, settings=settings)
    # EEPROM write count survives restarts (budget/wear visibility).
    shelf = ShelfManager(cfg.shelf, IdStore(cfg.units_file, legacy_path=cfg.legacy_units_file))
    # The EEPROM wear history also lives in localsettings: the effective lifetime
    # count is the max of the unit store's and this one, so losing either file
    # never resets it.
    shelf.set_external_lifetime_writes(service.initial_eeprom_writes)

    def on_readable():
        return exit_on_error(driver.on_readable, clock())

    watch = IoWatch(lambda fd, cb: GLib.io_add_watch(fd, GLib.IO_IN, cb), GLib.source_remove,
                    lambda: transport.fileno(), on_readable)

    def reattach_watch():
        # Always remove and re-add after a reopen (new descriptor).
        if driver.link_ok:
            watch.attach()

    driver = Driver(transport, shelf, policy, service.publish, supervisor=supervisor,
                    mode_on=lambda: service.mode_on, user_limit=lambda: service.user_current_limit,
                    on_reopen=reattach_watch, window=WindowController(cfg.window),
                    failsafe_v=cfg.failsafe_voltage,
                    on_override_reverted=service.clear_override,
                    executor=make_thread_executor(GLib.idle_add),
                    on_link_down=watch.detach)
    service.bind(driver)          # restores the persisted override; routes new writes
    if sim_slot is not None:
        driver.set_schedule([sim_slot])
        log.info("simulated charge window: %s", args.sim_schedule)
    else:
        # ESS schedule from localsettings. Absent or unreadable settings report
        # None: the window parks (schedule_unavailable) until they appear.
        ess_monitor = EssScheduleMonitor(  # noqa: F841  (kept alive for its callbacks)
            driver.set_schedule)

    if supervisor is not None:
        driver.link_ok = supervisor.recover(clock())
        if not driver.link_ok:
            log.warning("CAN interface not available yet; will keep retrying")
    reattach_watch()

    # SIGTERM (daemontools svc -d/-t) and SIGINT: flush settings, stop cleanly.
    for signum, signame in ((signal.SIGTERM, "SIGTERM"), (signal.SIGINT, "SIGINT")):
        GLib.unix_signal_add(GLib.PRIORITY_HIGH, signum,
                             make_signal_handler(mainloop, service.flush_settings, signame))

    def tick():
        exit_on_error(driver.tick, clock())
        return True

    GLib.timeout_add(TICK_MS, tick)
    if sim is not None:
        def sim_tick():
            exit_on_error(sim.step, clock())
            return True
        GLib.timeout_add(SIM_TICK_MS, sim_tick)

    log.info("started (%s)", "simulation" if sim else cfg.can.interface)
    try:
        mainloop.run()
    finally:
        service.flush_settings()
        transport.close()
    log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
