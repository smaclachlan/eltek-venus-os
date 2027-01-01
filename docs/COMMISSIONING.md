# Commissioning checklist

Work through this in order, with a **DC isolator or breaker you can open**
between the shelf and the battery, and the AC supply to the shelf switchable.
Rectifiers output full current at their EEPROM default voltage whenever no
controller is talking to them, and follow whatever voltage a controller sends.
A wrong setting can overcharge a battery. Nothing here has been verified on
hardware; treat every step as a test. Installation is in [INSTALL.md](INSTALL.md).

## 1. Before connecting anything

- [ ] Battery maximum charge voltage and charge current limit known (datasheet, BMS).
- [ ] Rectifier model and count known. A Flatpack2 48/2000 HE gives up to about
  41.7 A, input-limited (about 25 A at 117 VAC); a 48/3000 about 62.5 A.
- [ ] A fuse or breaker between shelf and battery, rated for cable and shelf.
- [ ] If using the onboard VE.Can port: its profile is **Disabled**, and you know
  it is not the BMS-Can port (`ls /sys/class/net`: on Venus 3.x `vecan0` = VE.Can, `vecan1` = BMS-Can).

## 2. Wiring

- [ ] **CAN ground to DC negative.** The Flatpack2 CAN bus is referenced to the
  rectifier's negative rail. The GX's CAN ground must share that reference
  (battery negative), or the transceiver is at risk. Avoid ground loops through
  other equipment.
- [ ] CAN-H and CAN-L straight through.
- [ ] **Termination**: 120 ohm at each physical end of the bus and nowhere else
  (about 60 ohm CAN-H to CAN-L with power off). Check what the shelf's CAN
  ports already terminate.
- [ ] Shelf on AC only; DC output **disconnected** from the battery for the
  first tests.

## 3. Settings for your battery

In `config.ini` (example for a 15-cell LFP bank; use your datasheet):

```ini
[can]
interface = can1           ; EXAMPLE: not the BMS-Can port

[limits]
max_current_a = 5          ; start low, raise in section 7
max_voltage_v = 53.2       ; battery max charge voltage, never what the rectifier can do

[failsafe]
voltage = off
```

- **`max_voltage_v`** is the highest voltage the driver will ever command,
  whatever DVCC asks. The rectifier over-voltage shutdown is set 2 V above it;
  keep that below the voltage where cells are damaged.
- **`max_current_a`** is the lowest current rating of the DC cabling, fuse or
  busbar. DVCC knows nothing about your wiring.
- **`[failsafe] voltage`**: the EEPROM default the rectifiers revert to, at
  *full* current, about 15 s after no controller logs them in (driver stopped,
  CAN fault, GX reboot).
  - `off`: 43.7 V, below any resting battery, so about 0 A. Nothing charges
    without the driver.
  - a number (43.7..`max_voltage_v`, for example 51.0 for 15S LFP): charges at
    that voltage at any hour while the driver is down; the tariff window cannot
    be enforced then.
  The driver writes it once per unit (never per charge window), only when the
  unit's stored or read-back value differs, and at most 100 times per store.
- **`park_on_zero_current`**: leave false unless you have a reason. Some BMSs
  (Pylontech, for example) ask for 0 A when full and repeatedly while balancing;
  with the option on, the shelf would park and release over and over.
- **`readback`**: true by default; the read frame is verified on a Flatpack2 HE unit (item 8). Set false only if a unit misbehaves; a unit that does not answer falls back to the store.

Outside the charge window (ESS scheduled-charge slots, or with the internal
schedule its own slots, or `/Control/Override`) the driver **parks** the rectifiers: output off, no AC
isolator. It also parks when the schedule is unreadable or empty, the clock is
before 2025, or DVCC is lost (and at startup until DVCC first writes). Parking
is not latched: a parked unit resumes about 5 s after the last keepalive, then
follows the fail-safe. To charge regardless of the schedule, force the window on
with `/Control/Override` = 1 (INSTALL.md, MQTT section).

## 4. Dry run in simulation (no CAN, no rectifiers)

On a development machine:

```sh
cd dbus-eltek-flatpack2
python3 dbus-eltek-flatpack2.py --simulate 3 --debug
```

On the GX, to check D-Bus, DVCC steering and the window logic (stop the service
first; the store and settings are in memory):

```sh
svc -d /service/dbus-eltek-flatpack2
cd /data/etc/dbus-eltek-flatpack2
python3 dbus-eltek-flatpack2.py --simulate 3 --sim-schedule HH:MM+1   # window from HH:MM local time for 1 h
```

Pick `HH:MM` a few minutes ahead. Watch `/Control/WindowOpen`,
`/Control/WindowReason` (`schedule_closed`, then `schedule_open`) and `/State`
(0 while parked). Stop with Ctrl-C. **While it runs, DVCC counts the simulated
alternator like a real one**: keep it brief and do not rely on charging.

With `vcan` on a Linux box:

```sh
sudo modprobe vcan && sudo ip link add vcan0 type vcan && sudo ip link set vcan0 up
python3 -m flatpack2.simulator vcan0 --units 3            # terminal 1
python3 tools/flatpack2-cli.py --interface vcan0 scan     # terminal 2
```

## 5. First scan (rectifiers on the bus, DC output disconnected)

Stop the service first; the CLI refuses to run while it is up.

```sh
svc -d /service/dbus-eltek-flatpack2
cd /data/etc/dbus-eltek-flatpack2
tools/flatpack2-cli.py --interface <canX> --configure-link scan
tools/flatpack2-cli.py --interface <canX> sniff --seconds 10
```

- [ ] Every unit appears with its serial (logged-in units answer the
  enumeration prompt too).
- [ ] `info <serial>` shows model, part number, capability and no unexpected alarms.
- [ ] `sniff` shows plausible voltages, currents, temperatures and AC input,
  matching the front panel or PowerSuite.

If nothing appears: bitrate (125000), CAN-H/L, termination, CAN ground,
`ip -details link show <canX>`.

## 6. The EEPROM default voltage

**Prefer the driver.** Start the service with `[failsafe]` set; it writes once
per unit when each is settled. Check `/Control/EepromWrites` = 1 per unit and
`/Control/FailsafeVoltage` matches.

To write with the driver stopped (value must match `[failsafe]`; 43.7 for `off`):

```sh
tools/flatpack2-cli.py --interface <canX> --configure-link \
    set-default-voltage 43.7 --yes-i-understand
```

It refuses above `max_voltage_v` unless `--max-voltage` is given (at most
57.6 V), logs every unit in first, and refuses unless each unit is online and has
sent a status frame after the login. It writes to **all logged-in** units, takes
effect at each unit's next logout (about 15 s), and records the write in the
store. `--readback` skips the write when every unit already holds the value.
Flash has limited write cycles: do not script this.

### Bench testing with `setpoint` (no battery)

With no battery there is no BMS, so no DVCC: the driver has no `/Link/ChargeVoltage`
and parks the units. To exercise the units, stop the service and use the CLI, or keep the
driver running and write `/Link/ChargeVoltage` and `/Link/ChargeCurrent` by hand every few
seconds (they go stale after about 90 s). The CLI holds the setpoint until Ctrl-C:

```sh
tools/flatpack2-cli.py --interface <canX> setpoint --voltage 50 --current 20 --seconds 60
```

- [ ] **Voltage tracking:** repeat at 44, 48, 52 V; each status line should settle at the
  target (units walk in slowly after login). Add `--max-voltage` for anything above
  `max_voltage_v`.
- [ ] **Current limit (needs a resistive load):** the current is the **total**, divided by
  the number of logged-in units. Load the output and check each unit's A ~ total / units.
- [ ] **0.1 A floor:** `--current 0` sends 0.1 A per unit; note the output current.
- [ ] **43.5 V acceptance:** `setpoint --voltage 43.5 --current 5 --allow-43.5`: does the
  output reach 43.5 V, or stay at 43.7 or alarm? Then, only if wanted, the EEPROM default:
  `set-default-voltage 43.5 --yes-i-understand --allow-43.5`, stop, and check the units
  output 43.5 V ~13 s later. Write it back to 43.7 afterwards.
- [ ] **Stopping:** the CLI says the units revert to the EEPROM default in ~13 s; confirm.

## 7. First power-up with a low current limit

1. `max_current_a = 5` (one unit's worth or less). Start the service:
   `svc -u /service/dbus-eltek-flatpack2`.
2. Close the DC breaker with the battery connected and the rectifiers powered.
3. Watch `dbus-spy` and the logs. Compare a meter at the battery terminals with
   `/Dc/0/Voltage`; it must never exceed `max_voltage_v`.
4. Raise the limit stepwise (one unit, then all); check current sharing and
   temperatures.

## 8. Verify DVCC is steering

- [ ] DVCC is on and a BMS (or DVCC limits) is configured.
- [ ] `/Link/ChargeVoltage` and `/Link/ChargeCurrent` are being **written**;
  `/Control/Source` = `dvcc`, `/State` = 252.
- [ ] Reduce the BMS or DVCC current limit: `/Control/TargetCurrent` and the
  rectifier output follow.

## 9. Failure tests (battery connected, low current)

- [ ] **Stop the service** (`svc -d ...`): within about 15 s the units settle at
  the fail-safe voltage (43.7 V and about 0 A for `off`). Do it once outside the
  charge window (parked units resume about 5 s after the last keepalive, then
  fall back) and once inside. Restart with `svc -u`.
- [ ] **`kill -9` the process**: same fallback; daemontools restarts it.
- [ ] **Unplug CAN**: units fall back; `/Connected` = 0; recovers on reconnect.
- [ ] **Lose DVCC** (disable it briefly): after about 90 s `/Control/Source` =
  `dvcc_lost`, `/State` = 2, `/ErrorCode` = 67, shelf parked.
- [ ] **Reboot the GX**: the shelf drops to the fail-safe, then returns to control.
- [ ] **Remove one rectifier**: the others carry on; `/Units/Count` drops.

## 10. SOC control (optional, not yet tested on hardware)

Do this after sections 7 to 9, with the low current limit still in place:
commission with a conservative `[limits] max_current_a` before unattended
operation (it also scales the regulator's ramp, `max(2, 5 % of it)` A/s). ESS
sets the target SOC (the schedule slot's SOC) and the minimum SOC, unless the
internal schedule is chosen (`/Settings/Schedule/Source` = 1, see INSTALL.md
"Schedule without ESS"); this feature only follows them. Read-only paths via
`dbus-spy` on the `alternator.eltek_<if>` service.

- [ ] **Enable:** `[soc] enabled = true` in `config.ini`, restart the service. `/Soc/*`
  exists; `/Soc/Actual` matches the GX SOC, `/Soc/Minimum` the ESS minimum SOC in use;
  the GUI shows the *SOC control* section (the Flatpack2 page). Back to `false`:
  the paths and section disappear and behaviour is as before.
- [ ] **Current:** `/Soc/NetCurrent` equals the system `/Dc/Battery/Current`
  (+ = charging; negative while the battery discharges). If the sign is
  wrong, stop and report it.
- [ ] **Scheduled window, target < 100:** set a slot now with SOC a few % above
  the battery's. `/Soc/State` = 2 (`below_target`) and the shelf charges. At the
  target, with *Stop*: State 1, `target_reached`, shelf parked. Discharge by
  `ScheduledHysteresis` and it resumes. Set the slot SOC to 100: State 6, charges to the window end.
- [ ] **Maintain with a DC load:** set *At target SOC* to *Maintain*, reach the
  target in a window, connect a real DC load. `/Soc/State` = 3, `maintain_dc_loads`;
  `/Soc/CommandedCurrent` rises slowly (at most `max(2, 0.05 * max_current_a)` A/s) until
  `/Soc/NetCurrent` is near 0 and the battery current stays near 0. Remove the
  load: after about 30 s at ~0 A, `maintain_idle` and the shelf parks. A DC load
  above 0.5 A for 30 s wakes it again, ramping up from 0 A. No hunting: watch for minutes.
- [ ] **SOC band:** in *Maintain* at the target, if the SOC climbs to the target
  plus `ScheduledHysteresis` (a stuck battery current, or a charge source you did not
  expect), the shelf parks with `soc_above_band` and regulates again once the SOC is
  back inside the band. Do not rely on this to hide a wrong `/Soc/NetCurrent`.
- [ ] **Inverter draw is covered:** maintain holds battery current at 0, so the
  shelf supplies the inverter too if it discharges. ESS normally stops that (target
  reached with AllowDischarge off; at the minimum SOC), so with an AC load the
  shelf current should not rise. If it does, check ESS is not discharging.
- [ ] **Minimum-SOC recovery:** with the window closed, raise the ESS minimum SOC
  above the battery SOC. *Stop*: by more than `MinSocHysteresis`, State 4 charges
  to the minimum, then State 1. *Maintain*: any amount below the minimum is State 4,
  then State 5 until `MinSocExitMargin` + `MinSocHysteresis` above it. Falling from
  above (or after a restart), State 5 starts below minimum + `MinSocExitMargin`.
- [ ] **Target below the minimum:** a slot SOC below the ESS minimum charges to the
  minimum (`/Soc/Target` shows the higher value).
- [ ] **BatteryLife active limit:** with BatteryLife on, `/Soc/Minimum` follows
  the system `/Control/ActiveSocLimit` (it moves as BatteryLife adjusts it); with
  BatteryLife off it equals the *Minimum SOC* setting.
- [ ] **Keep batteries charged:** set ESS to *Keep batteries charged*
  (`/Control/EssState` = 9). `/Soc/State` = 6, `keep_charged`, the shelf charges
  at any time, within DVCC's limits. Mode off and Force off still park it.
  Back to another ESS mode and it follows the schedule again.
- [ ] **Fail-safe:** stop the battery service (or the system SOC goes invalid):
  `/Soc/State` = 8, `soc_invalid`, and the shelf behaves as without the feature
  (window and DVCC only). With an invalid battery current *Maintain* behaves as *Stop* (`current_invalid`); charging and parking carry on from the SOC. Restart it and State recovers.
- [ ] **Overrides:** Force on gives State 7, Force off or Mode off gives State 1.
- [ ] **Internal schedule:** set `/Settings/Schedule/Source` = 1 and one slot a few
  minutes ahead (INSTALL.md, "Schedule without ESS"). `/Control/ScheduleSource` =
  `internal`; `/Control/WindowReason` = `schedule_open` only inside the slot; the
  shelf charges only inside it. ESS's slots have no effect now. `Keep batteries
  charged` does not apply. Set the slot's `Day` to -1 afterwards.
- [ ] **Internal target and minimum:** a slot `Soc` a few % above the battery:
  `/Soc/Target` = the slot's `Soc` (or `/Settings/Schedule/MinSoc` if higher), and
  State 2, then 1 (`target_reached`) with Stop. With `MinSoc` above the battery SOC
  and no open slot: State 4 charges to it, then State 1 (`min_soc_restored`).
- [ ] **ESS discharge:** with ESS active and the source internal, check whether ESS
  discharges the battery while the shelf charges. This driver does not control ESS.
- [ ] **Automatic, ESS on:** `/Settings/Schedule/Source` = 2 with ESS running:
  `/Control/ScheduleSource` = `ess`, and the window follows ESS's slots.
- [ ] **Automatic, no ESS:** `/Control/ScheduleSource` shows `detecting` after a
  restart, and the shelf parks (`schedule_unavailable`) until the first answer. With
  no ESS, the source changes to `internal` after about 60 s and the internal slots
  apply. Bring ESS back: `ess` at once.
- [ ] **Overrides with the internal source:** Force on opens the window, Force off or
  Mode off parks it, whatever the slots say.

## Hardware verification items

Fill this in during commissioning and send results back so the docs can be
corrected.

| # | Item | How | Result | Date |
|---|------|-----|--------|------|
| 1 | The 125 kbit/s setting persists with the VE.Can profile *Disabled* (venus-platform does not reset it); which interface (`vecan0`/`vecan1`) is the port | `ip -details link show vecan0` before and after a reboot and after 10 min | Partly: the Cerbo GX (Venus OS 3.86) names `vecan0` = VE.Can (`sun4i_can`) and `vecan1` = BMS-Can, with no `/etc/venus/canbus_ports` and full iproute2 `ip`. The driver configured `vecan0` to 125 kbit/s with the profile *Disabled*. Persistence across a reboot is not yet checked. | 2026-12-18 |
| 2 | VE.Can transceiver tolerates the Flatpack CAN reference (PSU negative = battery negative, shared with the GX) | measure the ground difference; run for hours | | |
| 3 | DVCC writes `/Link/*` and distributes the CCL correctly with Quattro + MPPTs + the shelf | `dbus-spy`: `/Link/ChargeCurrent` is written; the total respects the BMS | | |
| 4 | `/Units/*` telemetry matches PowerSuite or the front panel | compare V, I, temperatures, AC input | | |
| 5 | Park behaviour: LEDs dark, current 0 A | `/Units/<n>/Parked`, front panel, meter | Partly: the driver park is verified on hardware (holds 150 s from a running unit, no restart). With no load the output bleeds down (45 V to 23 V) and the Low Output Voltage alarm bit is set: expected, not mapped to a GX alarm. The old CLI `park` cycled (alarm, dump, restart at ~62 s) because it sent no periodic enumeration or polls; it now runs the driver's own state machine, re-test pending. | 2026-12-19 |
| 6 | Units accept 43.5 V as well as 43.7 V (driver floor is 43.7) | bench shelf, battery disconnected: set each as the default with PowerSuite and measure after the logout delay | | |
| 7 | The EEPROM default persists across a power cycle | check `/Control/EepromWrites`, power cycle, measure | Verified: wrote 48.0 V, power-cycled, the unit fell back to 48 V. | 2026-12-18 |
| 8 | The read-back frame (`0x28 0x15`) returns what was written | `flatpack2-cli.py read-default-voltage` after a write; then set `readback = true`, restart (no second write) | Verified on a Flatpack2 HE unit: wrote 48.0 V, `read-default-voltage` returned 48.00 V. `readback` now defaults to true. | 2026-12-18 |
| 9 | The actual current at the 0.1 A per-unit floor (a 0 A CCL from the BMS) | set the DVCC charge current limit to 0 with the window open; meter and `/Units/<n>/Current` | | |
| 10 | The fail-safe voltage appears within about 15 s of the service stopping | section 9 stop test; measure | | |
| 11 | Alarm bit order (which bit is which alarm) | provoke one (pull AC from a unit); compare `/Units/<n>/AlarmText` with the front panel | | |
| 12 | MQTT override: `{"value": 2}` on `W/<portal-id>/alternator/<instance>/Control/Override` parks the shelf, `0` restores auto | publish; watch `/Control/Override` and `/Control/WindowReason` | | |
| 13 | The GUI plugin loads via `vam`; the stock alternator page shows for ProductId 0xB091 | `install-gui.sh` output; pages in *Settings -> Devices* | Partly: the pages work on the GX local display (Venus 3.86, gui-v2 1.3.29, `/data/apps` route). They do not show in Remote Console or VRM: the web GUI loads plugins over MQTT. | 2026-12-19 |
| 14 | VE.Can wiring: RJ45 pin 7 = CAN-H, pin 8 = CAN-L | wire it; `ip -details -statistics link show vecan0` | Verified. Swapping them gives tx-warning/bus-off with no ACK. | 2026-12-18 |
| 15 | Discovery and login of a real unit | `flatpack2-cli.py scan`, driver log | Verified: one unit found and logged in. | 2026-12-18 |
| 16 | Venus Python lacks the `statistics` module | start the driver on Python 3.12.16 | Verified and fixed. | 2026-12-18 |
| 17 | A parked unit reports "Low Output Voltage" | park a unit; read its alarm bits | Verified; it no longer raises a GX alarm. | 2026-12-18 |
| 18 | SOC control: `/Dc/Battery/Current` sign (+ = charging); `/Soc/NetCurrent` equals it | section 10 | | |
| 19 | SOC maintain tuning (10 s filter, gain 0.1, ramp limit) on real DC loads: no hunting, acceptable overshoot, idle and release | section 10, watch `/Soc/CommandedCurrent` | | |
| 20 | Schedule source: `ScheduledChargeStatus` reads 1 with no ESS and 0/3/4 with ESS; Automatic switches to the internal slots after 60 s without ESS, and back at once; internal slots open and close the shelf on time | section 10, Source 0, 1 and 2 with ESS on and off; `/Control/ScheduleSource`, `/Control/WindowReason` | | |
| 21 | Output voltage accuracy (`[limits] output_offset_v`) | `flatpack2-cli.py sniff` while the current tapers; multimeter at the battery | Partly: one unit commanded 52.40 V held 52.52-52.57 V by its own reading, from 7.9 A down to 3.1 A. Not yet checked with a meter. | 2026-12-30 |
