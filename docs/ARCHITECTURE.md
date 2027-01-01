# dbus-eltek-flatpack2: architecture

A Venus OS (Victron GX) driver for a shelf of Eltek Flatpack2 rectifiers over
CAN. It publishes the shelf as a DVCC-managed `com.victronenergy.alternator`
service, so the battery BMS's charge voltage and current limits (CVL/CCL) steer
the rectifiers. A charge schedule decides *when* they may run: ESS's, or with
`[soc] enabled` the driver's own (section 2, schedule source). Optionally the
battery SOC refines that (section 2, SOC layer).

**Origin.** A Python port, for Venus OS, of the protocol work and controller
behaviour (discovery, login, setpoint, parking) in
[ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome)
(ESP32/ESPHome, MIT). See `NOTICE`. Where this document says "upstream", it
means that project. Wire format: [PROTOCOL.md](PROTOCOL.md).

Python 3.8+ syntax only (the GX image). Standard-library `socket.AF_CAN`; no
python-can. Nothing below `dbusservice.py` imports dbus, gi or velib.

## 1. Modules

All under `dbus-eltek-flatpack2/` (installed to `/data/etc/dbus-eltek-flatpack2`).

| Module | Role |
|---|---|
| `dbus-eltek-flatpack2.py` | Entry point: parse args, build objects, run the GLib mainloop. |
| `flatpack2/protocol.py` | Pure frame codec and constants (voltage floor, 0.1 A floor). |
| `flatpack2/transport.py` | `SocketCanTransport` (raw `AF_CAN`, class-0x05 kernel filter), in-memory `LoopbackPair`. |
| `flatpack2/link.py` | Brings the CAN link up at 125 kbit/s with `ip`; refuses an interface already UP at another bitrate; resolves `driver:<name>`. |
| `flatpack2/shelf.py` | `ShelfManager`: unit registry, login, enumeration, polls, setpoint, park, fail-safe write. Pure; the clock is injected. |
| `flatpack2/store.py` | `UnitStore`: serial to CAN id, serial to fail-safe voltage, lifetime write count. JSON, atomic. |
| `flatpack2/control.py` | `ControlPolicy`: charge window + DVCC link to (voltage, current, park). Pure. |
| `flatpack2/window.py` | `WindowController`: mode, override and charge schedule to open/closed with a reason and the open slot's target SOC. Pure. |
| `flatpack2/schedule.py` | Schedule source: ESS's slots or the driver's own, and Automatic's switch between them. Pure. |
| `flatpack2/soc.py` | Optional SOC layer: `SocController` turns window, SOC and currents into a `SocDirective` (charge, maintain, park or legacy). Pure. |
| `flatpack2/driver.py` | Wires transport, shelf, policy, window; 100 ms tick; link supervision; 1 Hz publish. No GLib. |
| `flatpack2/dbusservice.py` | velib glue: published paths, localsettings, ESS schedule monitor. `build_paths` is pure. |
| `flatpack2/config.py` | Loads `config.default.ini` + `config.ini`; rejects unknown keys. |
| `flatpack2/guard.py` | Rate-limited error logging so D-Bus trouble cannot stop control. |
| `flatpack2/simulator.py` | Simulated shelf and battery; `--simulate N` and `python -m flatpack2.simulator <ifname>`. |
| `tools/flatpack2-cli.py` | Commissioning tool: `scan`, `info`, `sniff`, `park`, `release`, `set-default-voltage`, `read-default-voltage`. |
| `gui-v2-plugin/` | Optional gui-v2 pages (version 0.6.0, installed with `vam`). |

Everything except the eight config keys (section 5) is a constant in code: a
wrong timing makes a rectifier fall back or resume charging.

## 2. Control rules

Every 100 ms the driver evaluates, in this order; the first match wins.

1. **Mode off** (`/Mode` = 4): park, reason `mode_off`.
2. **Override** (`/Control/Override`): 2 parks (`override_off`); 1 opens the
   window (`override_on`) whatever the schedule says. Overrides last
   `/Control/OverrideTimeout` seconds (0 = until changed), are not persisted,
   and need no clock.
3. **Window** from the schedule source's slots: ESS's "scheduled charge" slots (`/Settings/CGwacs/BatteryLife/Schedule/Charge/0..4`), or the driver's own (`/Settings/Schedule/0..4`, section 2, schedule source):
   - schedule unreadable (settings missing, restarting, or Automatic not yet decided): park, `schedule_unavailable`;
   - no enabled slot: park, `no_schedule`;
   - wall clock earlier than 2025 (no NTP yet): park, `clock_invalid`;
   - outside every slot: park, `schedule_closed`; inside one: open, `schedule_open`.

   Times are naive local time; DST changeover days can be an hour out.
   Day codes >= 10 are Victron's "monthly" schedules (gui-v2 writes 11): the
   slot runs on the 1st of each month. `/Control/NextChange` looks 32 days
   ahead. An open window also carries the slot's `Soc` as `target_soc` (the
   first open slot in list order; default 100). Monthly schedules apply with or
   without `[soc]`, on purpose: the native ESS schedule type was previously ignored.
4. **SOC layer**, only with `[soc] enabled = true` (otherwise skipped). It
   replaces "window open" with an action and does not touch rules 1 and 2:
   - mode off, override off: parked as above (`/Soc/State` parked);
   - override on: DVCC charge as above (`manual_override`);
   - ESS "Keep batteries charged" (ESS source only): charge at any time (`keep_charged`), whatever
     the schedule and SOC; DVCC limits apply as for any charge;
   - SOC invalid (missing, NaN, outside 0..100): `fail_safe`, rule 3's window
     and DVCC as without the feature. This is the deliberate policy: an open
     window charges for its whole length (within DVCC/BMS limits), whatever
     the SOC layer was doing; a closed window parks, even during min-SOC
     maintenance;
   - schedule window open: target 100 is never reached (`full_charge`, charge
     for the whole window). The target is the slot's, or the minimum SOC
     if that is higher. Below it, charge (`scheduled_charging`).
     "Reached" latches at SOC >= target and clears at SOC <= target - `ScheduledHysteresis`,
     or when the window or its target (including the minimum) changes. Reached: *Stop* parks
     (`target_reached`); *Maintain* regulates (`max_soc_maintenance`), but at SOC >=
     target + `ScheduledHysteresis` it parks (`soc_above_band`) and regulates again
     once SOC is back inside the band. That bounds the SOC if the battery current
     is stuck;
   - window closed, minimum SOC valid. *Stop*: SOC < minimum - `MinSocHysteresis`
     charges until SOC >= minimum (`min_soc_recovery`), then parks
     (`min_soc_restored`) until SOC >= minimum + `MinSocExitMargin` (it keeps that
     state, and restarts recovery below minimum - hysteresis). *Maintain*: SOC < minimum
     charges (`min_soc_recovery`); minimum <= SOC < minimum + `MinSocExitMargin`
     regulates (`min_soc_maintenance`), also straight after a restart, and keeps
     regulating until SOC >= minimum + `MinSocExitMargin` + `MinSocHysteresis`
     (at most 100), so a SOC flickering across one threshold does not cycle the
     shelf; then parked for the window's reason. Changing the minimum or the
     margin ends the hold unless the SOC is below the new threshold.
     A window opening takes priority. With the ESS source the minimum is ESS's
     own: BatteryLife's active limit when published, else the *Minimum SOC*
     setting; with the internal source it is `/Settings/Schedule/MinSoc`;
   - otherwise parked for the window's reason.

   **Maintain** holds the SOC by regulating the battery current (system
   `/Dc/Battery/Current`; + = charging) to 0 A. Nothing else is read: no
   Quattro/Multi current or topology. Holding it at zero means the rectifiers
   supply everything drawing from the DC bus: the DC loads, and the inverter too
   if it discharges. ESS normally prevents that in these states (target reached
   with the slot's AllowDischarge off; at the active minimum SOC), so in practice
   it is the DC loads. If the battery current is invalid, *Maintain* behaves as *Stop*
   (parks, reason `current_invalid`; charging resumes below the hold SOC minus
   its hysteresis). Charging and parking need only the SOC and carry on.
   The shelf backs off for PV and other chargers. It is deliberately slow: 10 s low-pass, a correction every 2 s
   (gain 0.1 per s), at most `max(2, 0.05 * max_current_a)` A/s, command within
   `[0, DVCC limit]`, starting from the measured shelf current.
   At about 0 A with net >= 0 for 30 s it idles (parks, `maintain_idle`) and
   resumes when net < -0.5 A for 30 s, ramping up from 0 A at the rate limit
   (a DVCC limit drop applies at once). Overshoot is acceptable: the battery buffers it.
5. **DVCC**, only when the window (or the SOC layer) is open:
   - DVCC wrote `/Link/ChargeVoltage` and `/Link/ChargeCurrent` within 90 s:
     voltage = CVL clamped to `[43.7, max_voltage_v]`; current =
     `min(CCL, /Settings/ChargeCurrentLimit)` clamped to `[0, max_current_a]`.
     Source `dvcc`, `/State` 252. In *maintain* the current is further
     limited to the regulator's command, and the zero-current rule below is not applied.
   - Not yet seen, within 60 s of start: park, source `startup`.
   - Stale, never seen after the grace, or current without voltage: park,
     source `dvcc_lost`, `/State` 2, `/ErrorCode` 67. There is no fallback
     voltage: losing DVCC parks.
   - With `park_on_zero_current = true` only: a decided total current at or
     below 0.5 A for 10 s parks (`zero_current`); it is released at 1.0 A or
     more, after at least 60 s parked.

**Why `park_on_zero_current` defaults to off.** Some BMSs set their CCL to
0 A when full and repeatedly during top-of-charge balancing (observed on the
Pylontech US3000C), and DVCC passes that on. With the option off the rectifiers stay in regulation at DVCC's
voltage with the 0.1 A per-unit floor (as Victron chargers do) and resume when
the limit rises. With it on, balancing makes the shelf cycle park/unpark about
once a minute.

A parked shelf is commanded 43.7 V / 0 A, and each unit gets a park frame
(45.6 V standby) every 3.5 s. Parking is not latched: a unit resumes about 5 s
after the last keepalive. Parking never touches the EEPROM. Released units get
three release frames, 1 s apart.

**Schedule source** (only with `[soc] enabled = true`; otherwise ESS's schedule
alone is used). `/Settings/Schedule/Source` picks where rule 3's slots and the
minimum SOC come from:

- **0 ESS** (default): ESS's slots, minimum SOC, BatteryLife limit and "Keep
  batteries charged", as above.
- **1 internal**: the driver's own five slots, `/Settings/Schedule/<0..4>/`, and
  `/Settings/Schedule/MinSoc`. Nothing is taken from ESS: not its slots, minimum
  SOC, BatteryLife limit or "Keep batteries charged". Each slot has `Day`
  (-1 disabled, the default; 0 Sunday to 6 Saturday; 7 every day; 8 weekdays;
  9 weekend; 10 or 11 the 1st of each month), `Start` (seconds after local
  midnight), `Duration` (seconds, at most 86400) and `Soc` (target in %, default
  100 = charge for the whole slot). The first open slot in list order gives the
  target, raised to `MinSoc` if that is higher. Outside the slots the shelf
  recovers to `MinSoc` (0 = off). All values are integers.
- **2 automatic**: systemcalc's `com.victronenergy.system /Control/ScheduledChargeStatus`
  decides. 1 = no ESS; 0, 3 or 4 = ESS present; any other value (2 = no SOC, or
  missing) = cannot tell, so the last answer is kept. ESS present is followed at
  once. The internal schedule is used only after 60 s of continuous "no ESS"
  (the status also reads 1 briefly while the Multi starts). Until the first
  answer the shelf parks (`schedule_unavailable`) and the source is `detecting`.
  The ESS schedule settings are not used for this: systemcalc creates them even
  without ESS.

`[soc] schedule_source` in `config.ini` (`ess`, `internal`, `auto`) gives the starting
value. It is written to `/Settings/Schedule/Source` at the first start after it was
edited (tracked in the `AppliedScheduleSource` setting), so a source chosen later on
D-Bus, MQTT or the GUI is kept over restarts until `config.ini` is edited again. Empty
(default): the stored source is left alone. `internal` or `auto` without
`[soc] enabled = true` is a config error.

`/Control/ScheduleSource` (read-only) shows the source in use: `ess`, `internal`
or `detecting`.

The stop/maintain modes and hysteresis settings (`/Settings/Soc/*`) apply to both
sources. `/Mode` off and `/Control/Override` still win over either schedule. DVCC
must still be on, and its limits and the config limits still apply. DVCC works
without ESS.

The internal schedule controls only the rectifiers. It does not control the
inverter/charger: with ESS active and the source internal, ESS still runs its own
schedule and may discharge the battery while the shelf charges. There is no
AllowDischarge in internal slots.

Slot values apply one by one as written, so set `Day` last (or set it to -1 while
editing a slot).

## 3. Frame rules (match upstream)

- The setpoint is a broadcast (`0x05FF4004`). The **target** voltage goes in
  both voltage fields, less `output_offset_v` (never the unit's own output); OVP = `max_voltage_v + 2 V`.
- Per-unit current = decided total / logged-in unparked units, capped by each
  unit's reported capability (41.7 A until it reports one), and **floored at 0.1 A**. Upstream
  never sends 0 A or `FF FF`; "no output" is expressed by parking.
- Lowest voltage ever commanded or written is **43.7 V** (upstream's
  `voltage_min`). 43.5 V is untested.
- Unit ids come from our own persisted map, then the first free id (1..63);
  the id a unit reports is ignored. A departed unit's id is held for 30 s
  before another serial may use it. A unit silent for 10 minutes is forgotten.
- Enumeration: 4 s after start, 3 prompts 1.5 s apart, then every 30 s.
- Logins are refreshed every 5 s; setpoint every 1 s; at most 4 frames per tick.
  A frame's bookkeeping (next-due time, store record) is applied only if the
  send succeeded.

## 4. Fail-safe EEPROM default

Without a controller, rectifiers revert (about 15 s later, at full current) to
the default voltage in their EEPROM. `[failsafe] voltage` sets it: `off` (43.7 V,
about 0 A, nothing charges without the driver) or a number in
`43.7..max_voltage_v` (charges at any hour while the driver is down).

Per unit, once per process, the driver:

1. waits until the unit has sent a status frame after its latest login and has
   been logged in for 10 s with 3 refreshes (the write is a broadcast, so every
   logged-in unit must be settled);
2. with `[failsafe] readback = true`, asks for the unit's current default
   (2 s timeout) and stops if it already holds the value (within 0.05 V);
3. otherwise writes once if the store has no matching record for that serial;
4. records the write (and counts it) only after the send succeeded. No confirm
   read: the next start's read-back verifies it.

The one wear guard is a **lifetime cap of 100** driver writes per store. Past
it, or with an unhealthy store, no write happens (`/Control/EepromBlocked` = 1;
the CLI can still write deliberately). `readback` defaults to true: the read
frame (`0x28 0x15`) is verified on a Flatpack2 HE unit. A unit that does not
answer within the timeout falls back to the store record.

**Store.** `/data/conf/dbus-eltek-flatpack2/units.json`, outside the program
directory so updates keep it; `uninstall.sh --purge` deletes it. Healthy means
it loaded cleanly (missing is fine) and the last save worked. A corrupt file is
never overwritten; the store stays unhealthy and no EEPROM is written. With
`--simulate` the store is in memory.

## 5. Configuration

`config.default.ini` is read, then `config.ini` next to it (or `--config`).
Unknown sections or keys are errors. `interface` and `max_current_a` must be set in
`config.ini` or the service stays down.

| Key | Default | Meaning |
|---|---|---|
| `[can] interface` | empty, **required** | `canX` or `driver:gs_usb`/`driver:slcan`. Never the BMS-Can port. |
| `[limits] max_current_a` | empty, **required** | Lowest rating of the DC cabling, fuse or busbar. |
| `[limits] max_voltage_v` | 53.5 | Hard ceiling on any commanded voltage (<= 57.6). |
| `[limits] park_on_zero_current` | false | Park when the decided current is ~0 (section 2). |
| `[limits] output_offset_v` | 0 | Calibration, -0.3..0.3 V: measured battery voltage minus `/Control/TargetVoltage`. Subtracted from each setpoint sent, never above `max_voltage_v`. |
| `[failsafe] voltage` | off | `off` or 43.7..`max_voltage_v`. |
| `[failsafe] readback` | true | Read the EEPROM default before writing. |
| `[soc] enabled` | false | SOC-aware control (section 2). false: no extra monitors, settings or paths; behaviour as without it. |
| `[soc] schedule_source` | (empty) | Starting value of the schedule source: `ess`, `internal` or `auto` (section 2). |

Everything else about the SOC layer is a GX setting (section 6), including the
schedule source and the driver's own slots. ESS's target and minimum SOC are
never configured here: they are set in the ESS menus, unless the internal source
is chosen (section 2).

`--interface` and `--simulate` supply the interface themselves. Config errors
and an unset interface log and wait 60 s before exiting, so daemontools does not
restart in a tight loop.

## 6. D-Bus

Service `com.victronenergy.alternator.eltek_<ifname>`, ProductId `0xB091`
(Victron "generic alternator", so the stock gui-v2 page shows Mode/State/Error).
Device instance from `ClassAndVrmInstance` (default `alternator:40`).
Persisted under `/Settings/Devices/eltek_flatpack2_<ifname>/`: instance,
`CustomName`, `Mode`, `ChargeCurrentLimit`, `AppliedMaxCurrent`, `EnergyOut`, `OverrideTimeout`
and, with `[soc] enabled`, `Soc/*`, `Schedule/*` and `AppliedScheduleSource`.

Writable: `/Mode` (1 on, 4 off), `/CustomName`, `/Settings/ChargeCurrentLimit`
(0..`max_current_a`), `/Link/NetworkMode`, `/Link/ChargeVoltage`,
`/Link/ChargeCurrent` (DVCC; unchanged rewrites still count as keepalives),
`/Control/Override` (0 auto, 1 on, 2 off), `/Control/OverrideTimeout`.

`ChargeCurrentLimit` is persisted, and both the driver and DVCC use it. At each start it
is set to `max_current_a` if that changed since the last start (tracked in the
`AppliedMaxCurrent` setting), so editing `config.ini` and restarting always takes effect.
With an unchanged config, a limit lowered at runtime is kept.

With `[soc] enabled` also `/Settings/Soc/ScheduledMode` and `/Settings/Soc/MinSocMode`
(0 stop, 1 maintain; default 0) and `/Settings/Soc/ScheduledHysteresis` (default 5 %),
`MinSocHysteresis` (3 %), `MinSocExitMargin` (3 %), each 1..20.

With `[soc] enabled` also the schedule settings (integers; section 2, schedule source):

- `/Settings/Schedule/Source`: 0 ESS (default), 1 internal, 2 automatic.
- `/Settings/Schedule/MinSoc`: 0..100, default 0 (off).
- `/Settings/Schedule/<0..4>/Day`: -1..11, default -1 (disabled).
- `/Settings/Schedule/<0..4>/Start`: seconds after local midnight, 0..86399.
- `/Settings/Schedule/<0..4>/Duration`: seconds, 0..86400.
- `/Settings/Schedule/<0..4>/Soc`: target %, 0..100, default 100.

All of them are writable on D-Bus and MQTT, and on the GUI's *Internal schedule* page.

Read-only:

```
/Mgmt/ProcessName /Mgmt/ProcessVersion /Mgmt/Connection /DeviceInstance
/ProductId /ProductName /FirmwareVersion /HardwareVersion /Serial /Connected
/State /ErrorCode
/Dc/0/Voltage /Dc/0/Current /Dc/0/Power /Dc/0/Temperature
/History/EnergyOut
/Alarms/HighTemperature /Alarms/HighVoltage
/Link/NetworkStatus /Settings/BmsPresent /Settings/DeviceFunction /Settings/OutputBattery
/Control/Source /Control/TargetVoltage /Control/TargetCurrent
/Control/WindowOpen /Control/WindowReason /Control/NextChange
/Control/OverrideExpires
/Control/EepromWrites /Control/EepromBlocked
/Control/FailsafeVoltage /Control/StoreHealthy
/Units/Count /Units/NotShown
/Soc/State /Soc/Reason /Soc/Actual /Soc/Target /Soc/Minimum
/Soc/NetCurrent /Soc/TargetNetCurrent /Soc/CommandedCurrent /Soc/Maintaining   (only with [soc] enabled)
/Control/ScheduleSource                                                        (only with [soc] enabled)
/Units/<0..3>/{Serial,Id,Online,Voltage,Current,AcVoltage,TempIntake,TempExhaust,
               State,Warnings,Alarms,AlarmText,MaxCurrent,Model,PartNumber,Parked}
```

`/Control/ScheduleSource` is `ess`, `internal` or `detecting` (section 2).

`/Control/Source` is `dvcc`, `startup`, `dvcc_lost`, `zero_current` or a
window reason (`mode_off`, `override_off`, `schedule_closed`,
`schedule_unavailable`, `no_schedule`, `clock_invalid`) or an SOC reason (below). `/State` is 252
(external control) while charging, 2 on `dvcc_lost`, 0 otherwise. Four unit
slots are published; further units are still controlled and counted in
`/Units/NotShown`.

**SOC paths.** `/Soc/State`: 1 parked, 2 scheduled charging, 3 maintaining
target SOC, 4 minimum SOC recovery, 5 maintaining minimum SOC, 6 full charge,
7 manual override, 8 fail safe (6 also covers `keep_charged`). Without `[soc]` the paths do not exist (the GUI hides its SOC section). `/Soc/Reason`: `below_target`, `target_reached`, `full_charge`,
`min_soc_recovery`, `min_soc_restored`, `maintain_dc_loads`, `maintain_idle`,
`soc_invalid`, `current_invalid`, `keep_charged`, or a window reason. `/Soc/Actual`, `Target`,
`Minimum` in %; `NetCurrent`, `TargetNetCurrent` (0 while maintaining),
`CommandedCurrent` in A; `Maintaining` 0/1. Unavailable values are invalid.

**SOC inputs** are read, not duplicated: `com.victronenergy.system`
`/Dc/Battery/Soc`, `/Dc/Battery/Current`, `/Control/ActiveSocLimit`
(BatteryLife's active limit, or the *Minimum SOC* setting in the "without BatteryLife"
modes; none in Keep batteries charged) and `/Control/EssState` (9 = Keep batteries
charged), and `com.victronenergy.settings`
`/Settings/CGwacs/BatteryLife/MinimumSocLimit` as the minimum when no active limit is published
(ESS source only), plus the open slot's `Soc` from the active schedule source.
With the Automatic source, `com.victronenergy.system` `/Control/ScheduledChargeStatus`
says whether ESS is present (section 2).
The stop/maintain modes, the hysteresis margins and the schedule settings
(`/Settings/Schedule/*`) are the new settings.

## 7. Safety invariants

1. No commanded voltage above `max_voltage_v` or below 43.7 V, from any source.
   The shelf clamps again, last, so a bad config cannot defeat the floor.
2. No commanded current above `max_current_a` or `/Settings/ChargeCurrentLimit`;
   NaN, inf and negatives never reach the bus.
3. Anything uncertain parks: unreadable schedule, a schedule source not yet decided
   (Automatic before its first answer), bad clock, lost or missing DVCC.
   Invalid SOC does not park by itself: the SOC layer reverts to the window and
   DVCC behaviour (`fail_safe`), as without the feature. An invalid current only
   blocks *Maintain* the same way.
4. The rectifier OVP is `max_voltage_v + 2 V`.
5. The driver does not start without an explicit interface and `max_current_a`,
   and will not reconfigure an interface that is UP at another bitrate.
6. Implausible telemetry (status voltage over 70 V, current over 100 A) is dropped.
7. EEPROM is written at most once per unit per run, never more than 100 times
   per store, never from an unhealthy store.
8. D-Bus and ESS callback errors are logged and isolated; only control-core
   errors end the process (daemontools restarts it).
9. Only frames defined in `protocol.py` are sent; no probing.
10. The SOC layer only chooses between charge, maintain and park (Keep batteries
    charged is a charge, still limited by DVCC). DVCC and
    config limits (invariants 1 and 2) stay authoritative, and maintain can only
    lower the current. Overrides and `/Mode` off win over it.

## 8. Hardware verification (not yet done)

Results go in the table in [COMMISSIONING.md](COMMISSIONING.md). The open
questions:

- Bitrate persistence with the VE.Can profile *Disabled*; which `canX` is the port.
- VE.Can transceiver and the CAN ground reference (PSU negative = battery negative).
- DVCC actually writes `/Link/*` and shares the CCL with the Quattro and MPPTs.
- `/Units/*` telemetry against the front panel or PowerSuite.
- Park behaviour: LEDs dark, 0 A, ack or not.
- 43.5 V against 43.7 V acceptance as the lowest default.
- The read-back frame answers with what was written.
- The real current at a 0.1 A per-unit limit.
- The fail-safe voltage after the service stops.
- The GUI plugin loads with `vam`.
- SOC layer (not tested on hardware): the sign of `/Dc/Battery/Current` (+ = charging)
  on the real system, and that maintain holds it at ~0 with real DC loads, and
  with an inverter discharging if ESS ever allows it.
- Schedule source (not tested on hardware): that `ScheduledChargeStatus` reads 1 with
  no ESS and 0, 3 or 4 with ESS on the real system; that Automatic switches to the
  internal slots after 60 s without ESS, and back at once; and that the internal
  slots open and close the shelf at the set times.
- Regulator tuning (10 s filter, 0.1 gain, ramp limit) on real DC loads: hunting,
  overshoot, and the idle and release thresholds.

## 9. Out of scope

Efficiency management (shedding and rotating units by load, as the Smartpack
does) and multi-bank grouping. All units share the current equally.

Dynamic ESS. Its schedule is not read. With Dynamic ESS active, Venus ignores
the ESS scheduled-charge slots, but this driver still follows them: clear the
slots (or use the override) when running Dynamic ESS.
