#!/usr/bin/env python3
"""Entry point: Eltek Flatpack2 shelf as a DVCC-managed Venus OS alternator service.

Thin by design: parse args, build objects, run the GLib mainloop. Logic lives in
flatpack2/driver.py (orchestration) and flatpack2/dbusservice.py (D-Bus glue).
"""
import argparse
import logging
import os
import sys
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
    FlatpackDbusService,
    MemorySettings,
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

log = logging.getLogger("dbus-eltek-flatpack2")

TICK_MS = 100
SIM_TICK_MS = 10


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Eltek Flatpack2 driver for Venus OS")
    ap.add_argument("--config", help="config.ini path (default: config.ini next to the script)")
    ap.add_argument("--interface", help="override [can] interface (name or driver:<name>)")
    ap.add_argument("--simulate", type=int, metavar="N",
                    help="run N simulated rectifiers in-process; no CAN hardware needed")
    ap.add_argument("--debug", action="store_true")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        cfg = config_mod.load(args.config)
        if args.interface:
            cfg = config_mod.replace_interface(cfg, args.interface)
    except config_mod.ConfigError as exc:
        log.error("configuration error: %s", exc)
        return 2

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
            return 2
        cfg = with_resolved_interface(cfg, ifname)
        # Link configuration is done by the supervisor (rate-limited, re-done on link loss).
        transport = SocketCanTransport(ifname, bitrate=cfg.can.bitrate, configure_link=False)
        supervisor = SocketCanSupervisor(transport, LinkConfigurator(), cfg.can.bitrate,
                                         cfg.can.restart_ms, cfg.can.configure_link)

    shelf = ShelfManager(cfg.shelf, IdStore(cfg.units_file))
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

    watch = {"id": None}

    def on_readable(fd, condition):
        ok = exit_on_error(driver.on_readable, clock())
        if not ok:
            watch["id"] = None
        return bool(ok)

    def ensure_watch():
        if watch["id"] is None and driver.link_ok:
            watch["id"] = GLib.io_add_watch(transport.fileno(), GLib.IO_IN, on_readable)

    driver = Driver(transport, shelf, policy, service.publish, supervisor=supervisor,
                    mode_on=lambda: service.mode_on, user_limit=lambda: service.user_current_limit,
                    on_reopen=ensure_watch)

    if supervisor is not None:
        driver.link_ok = supervisor.recover(clock())
        if not driver.link_ok:
            log.warning("CAN interface not available yet; will keep retrying")
    ensure_watch()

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
    return 0


if __name__ == "__main__":
    sys.exit(main())
