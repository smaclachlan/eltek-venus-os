# Commissioning checklist

Work through this in order, with a **DC isolator/breaker you can open** between
the shelf and the battery, and the AC supply to the shelf switchable. Rectifiers
can output full current at their EEPROM default voltage whenever no controller
is talking to them, and they follow whatever voltage the controller sends. A
wrong setting can overcharge a battery. Nothing here has been verified on
hardware by the maintainers; treat every step as a test.

## 1. Before connecting anything

- [ ] Battery maximum charge voltage and charge current limit known (datasheet / BMS).
- [ ] Rectifier model and count known. A Flatpack2 48/2000 HE gives about 41.7 A
  (real-time, input-limited: about 25 A at 117 VAC).
- [ ] A fuse or breaker between shelf and battery, rated for the cable and the shelf.
- [ ] The VE.Can port profile is **Disabled** if you use the onboard port.

## 2. Wiring

- [ ] **CAN reference to DC negative.** The Flatpack2 CAN bus is referenced to the
  rectifier's negative output rail. The GX's CAN ground must share that
  reference (battery negative) or the transceiver is at risk. Connect the CAN
  ground to DC negative and confirm no ground loop through other equipment.
  (Hardware item 2 below: confirm the VE.Can transceiver tolerates this.)
- [ ] CAN-H and CAN-L straight through (do not swap).
- [ ] **Termination**: 120 ohm at each physical end of the bus and nowhere else
  (about 60 ohm measured CAN-H to CAN-L with the power off). Check what the
  shelf's CAN ports already terminate.
- [ ] Shelf powered from AC only; DC output **disconnected** from the battery for
  the first tests.

## 3. Voltage settings for your battery

Edit `config.ini`. Example for a Pylontech-style 15-cell LFP bank (nominal 48 V).
The numbers are an example; use your battery's datasheet.

```ini
[limits]
max_voltage_v = 53.2        ; hard ceiling from ANY source (battery max charge V)
ovp_voltage_v = 54.2        ; rectifier OVP, must be >= max_voltage_v + 1.0

[failsafe]
mode = off                  ; off | charge: what the rectifiers do if the driver stops
;charge_voltage = 51.0      ; only used when mode = charge, see below
```

- **Ceiling (`max_voltage_v`)**: the highest voltage the driver will ever
  command, whatever DVCC asks. Set it to the battery's maximum charge voltage
  (15 x 3.55 V = 53.25 V as an example), never to what the rectifier can do.
- **OVP (`ovp_voltage_v`)**: the rectifier's own shutdown level. Keep it just
  above the ceiling (the driver requires at least +1.0 V so regulation
  overshoot and walk-in do not trip it) and below the voltage where cells would
  be damaged (15 x 3.65 V = 54.75 V). A lower OVP means a smaller overshoot if
  something goes wrong.
- **Fallback voltage/current**: used if the DVCC link goes stale. Choose a
  voltage at or below a normal float for your battery and a small current.
- **Fail-safe (`[failsafe]`)**: the EEPROM default voltage. Rectifiers revert
  to it, at *full* current, about 15 s after no controller is logging them in
  (driver stopped or crashed, CAN fault, GX reboot). Choose one mode:
  - `off` (default): 43.7 V, the lowest the driver ever writes (see the
    43.7 V floor below), below any resting battery voltage, so ~0 A. The shelf never charges without the
    driver: no expensive charging and no reliance on parking. Trade-off: no
    Flatpack charging at all until the driver is back.
  - `charge`: `charge_voltage` (43.7 to `max_voltage_v`; about 3.40 V per cell,
    51 V for 15S LFP, as an example). Charging continues safely at any time of
    day if the driver stops; the tariff window cannot be enforced then.
  The driver writes it **once** (commissioning, a changed setting, a new
  unit), never per charge window. The flash is rated for only ~10,000 cycles,
  so the driver reads the unit's value back first (when `[failsafe] readback =
  true`) and writes only if it differs, and enforces one persisted wear guard: a
  lifetime cap of 100 writes per units file (`eeprom_lifetime_cap`). Beyond the
  cap the driver skips the write and sets `/Control/EepromBudgetExceeded` = 1.
  The legacy `[shelf] default_voltage` is
  deprecated (it maps to `mode = charge`).
- **43.7 V floor.** The lowest voltage the driver or the CLI ever commands or
  writes is 43.7 V (upstream's `voltage_min`), not 43.5 V, until hardware item
  13 below shows 43.5 V is accepted. `off_voltage_v` and the `off` fail-safe
  use it.
- **Simple automatic write.** Per unit, the driver (1) reads the EEPROM default
  back (only if `[failsafe] readback = true`) and does nothing if it already
  holds the value; (2) otherwise, or if the unit does not answer, writes only if
  the unit store (`/data/conf/dbus-eltek-flatpack2/units.json`, plus `.bak`) has
  no record for that serial or a different one. It writes only after the unit has
  sent a status frame *after* its latest login and has been logged in for at
  least 10 s with 3 refreshes, and records the write only after the frame was
  actually sent. A broken store blocks writes
  (`/Control/EepromBudgetExceeded` = 1). The system clock does not matter.
  With read-back on, it reads again after the write and retries a mismatch at
  most twice per unit per run.
- **`/Control/FailsafeVerified`.** Empty (GUI: "unverified") until a read-back
  confirms the value, then 1; 0 if it still mismatched after the retries.
  `[failsafe] readback` is off by default because the read-back frame is
  unverified: run `flatpack2-cli.py read-default-voltage` on the bench (item 14
  below), and enable it only once the unit answers sensibly. Only the service
  stop test in section 9 proves what the units really do.

## 3a. Charge window and parking

Outside the charge window (ESS scheduled-charge slots, or `/Control/Override`)
the driver only **parks** the rectifiers: output off, no AC isolator. The
shelf is also parked when:

- the total commanded current is zero (at or below 0.5 A for 10 s; reason
  `zero_current`), which includes startup before DVCC supplies a limit;
- the ESS schedule cannot be read, or has no enabled slots. Nothing is assumed
  open. To charge anyway, force the window on with `/Control/Override` = 1
  (also over MQTT, see INSTALL.md "Overriding the charge window over MQTT").

The old "park when the ESS SoC target is reached" option has been removed.
 Parking
does not touch the EEPROM. It is not latched: if the driver stops, a parked
unit resumes about 5 s after the last keepalive and then follows the
fail-safe above. Check `/Control/FailsafeMode` and `/Control/FailsafeVoltage`
(read-only) match your config.

## 4. Run the simulator first (no battery, no rectifiers)

Run the stack against the simulator to check the install and your config before
touching hardware. On a development machine:

```sh
cd dbus-eltek-flatpack2
python3 dbus-eltek-flatpack2.py --simulate 3 --debug
```

On a Linux box with `vcan`:

```sh
sudo modprobe vcan && sudo ip link add vcan0 type vcan && sudo ip link set vcan0 up
python3 -m flatpack2.simulator vcan0 --units 3           # terminal 1
python3 tools/flatpack2-cli.py --interface vcan0 scan   # terminal 2
```

Confirm that discovery, logins and the setpoint behave, and that `ovp`/ceiling
validation errors are reported for bad configs.

## 4a. Dry run on the GX (service stopped)

Run the driver in simulation mode on the GX itself, to check D-Bus, DVCC
steering and the window logic before real rectifiers are involved. No CAN
interface is needed (and none is touched).

```sh
svc -d /service/dbus-eltek-flatpack2
cd /data/etc/dbus-eltek-flatpack2
python3 dbus-eltek-flatpack2.py --simulate 3 --sim-schedule HH:MM+1   # window from HH:MM (GX local time) for 1 h
```

Pick `HH:MM` a few minutes ahead. Watch `/Control/WindowOpen`, `/Control/WindowReason`
(`schedule_closed` then `schedule_open`) and `/State` (0 while parked).
Stop it with Ctrl-C.

**Caveat:** while it runs, the simulated alternator is visible to DVCC and
systemcalc like a real one, and DVCC will count its simulated current. Keep the
run brief, and do it while you are not relying on charging (no tariff window
needed, no battery that must be charged). Then restart the service only after
the interface is set: `svc -u /service/dbus-eltek-flatpack2`.

## 5. First scan (rectifiers on the bus, DC output still disconnected)

Stop the service first: the tool refuses to run while it is up.

```sh
svc -d /service/dbus-eltek-flatpack2
/data/etc/dbus-eltek-flatpack2/tools/flatpack2-cli.py --interface <canX> --configure-link scan
/data/etc/dbus-eltek-flatpack2/tools/flatpack2-cli.py --interface <canX> sniff --seconds 10
```

- [ ] Every unit appears with its serial. Units already logged in by a previous
  controller answer the enumeration prompt too.
- [ ] `info <serial>` shows model, part number, build date, capability and no unexpected alarms. Logged-out units need `--login`.
- [ ] `sniff` shows plausible voltages, currents, temperatures and AC input
  voltage, matching the front panel or PowerSuite.

If nothing appears: check bitrate (125000), CAN-H/L, termination, the CAN
ground, and `ip -details link show <canX>`.

## 6. Set the EEPROM default voltage

**Prefer letting the driver do it.** Set `[failsafe]` (section 3), start the
service, and the driver writes the voltage once per unit (43.7 V for
`mode = off`, `charge_voltage` for `mode = charge`) once the strict conditions in
section 3 hold. Check `/Control/EepromWrites` = 1 per unit and
`/Control/FailsafeVoltage` matches; `/Control/FailsafeVerified` stays empty
("unverified") unless read-back is enabled and confirms it. This keeps the driver's
wear counters accurate. To write by hand instead, `set-default-voltage --readback`
reads each unit first and skips the write if all already match.

Use the CLI only if you need to write with the driver stopped. The value must
agree with `[failsafe]`; for `mode = off` that is 43.7:

```sh
tools/flatpack2-cli.py --interface <canX> --configure-link \
    set-default-voltage 43.7 --yes-i-understand
```

- Range 43.7 to 57.6 V. It refuses anything above `[limits] max_voltage_v`
  (read from `config.default.ini` plus `config.ini`) unless you pass
  `--max-voltage` explicitly, which must itself be at most 57.6 V. Raise it only
  to your battery's actual limit. For `mode = charge` use your `charge_voltage`
  instead (for example 51.0).
- Like the driver, it first logs every unit in for at least 10 s (3 refreshes)
  and refuses, writing nothing, unless each unit is online and has sent a status
  frame after our login.
- It fails closed if `svstat` is missing (it cannot tell whether the service is
  running); `--force` overrides, only if you know the driver is stopped.
- `--interface` accepts only `^[A-Za-z0-9_.:-]+$` not starting with `-`
  (`driver:<name>` is fine).
- It logs every unit in, then writes to **all logged-in rectifiers** at once. It
  takes effect at each unit's next logout (about 15 s after the last
  controller frame). The tool prints what it sent.
- Flash has limited write cycles. Do not script this.

## 7. First power-up with a low current limit

1. Set a low current: in `config.ini` `max_current_a = 5` (one unit's worth or less) and
   `fallback_current_a` low. Restart the service (`svc -u /service/dbus-eltek-flatpack2`).
2. Close the DC breaker with the battery connected, rectifiers powered.
3. Watch `dbus-spy` and the logs. Check voltage on a meter at the battery
   terminals against `/Dc/0/Voltage`. It must never exceed the ceiling.
4. Increase the limit stepwise (one unit, then all). Check current sharing and
   temperatures.

## 8. Verify DVCC is steering

- [ ] DVCC is on, and a BMS (or DVCC charge limits) is configured.
- [ ] In `dbus-spy`, `com.victronenergy.alternator.eltek_<ifname>` shows
  `/Link/ChargeVoltage` and `/Link/ChargeCurrent` being **written** (values change
  with BMS limits; `/Control/Source` = `dvcc`, `/State` = 252).
- [ ] Reduce the BMS or DVCC charge current limit and watch `/Control/TargetCurrent`
  and the rectifier output follow.

## 9. Failure tests (battery connected, low current)

- [ ] **Stop the service**: `svc -d /service/dbus-eltek-flatpack2`. Within about 15 s
  the units must fall back to the fail-safe voltage (43.7 V in `off` mode,
  `charge_voltage` in `charge` mode); measure it and, in `off` mode, confirm ~0 A. Do
  this once outside the charge window (parked units resume ~5 s after the last
  keepalive, then fall back) and once inside it. Restart:
  `svc -u /service/dbus-eltek-flatpack2`.
- [ ] **Kill the process** (`kill -9`): the same fallback; daemontools restarts it.
- [ ] **Unplug CAN**: units stop being logged in and fall back; the service reports
  `/Connected` = 0 and recovers after reconnecting.
- [ ] **Stale DVCC link**: stop `dbus-systemcalc-py` briefly or disable DVCC;
  `/Control/Source` should become `fallback` with `/State` = 2 and a fault
  code, after the link timeout.
- [ ] **Reboot the GX**: the shelf drops to the fail-safe voltage, then returns to
  control when the driver starts.
- [ ] **Remove one rectifier**: the others carry on; `/Units/Count` drops.

## Hardware verification items

Fill this in during commissioning (ARCHITECTURE.md section 8). Send results back
so the documentation can be corrected.

| # | Item | How | Result | Date |
|---|------|-----|--------|------|
| 1a | `ip link set canX type can bitrate 125000` persists with profile *Disabled* (venus-platform does not reset it) | `ip -details link show canX` before/after a reboot and after 10 min | | |
| 1b | Which `canX` is the VE.Can port used | `cat /etc/venus/canbus_ports` | | |
| 2 | VE.Can transceiver tolerates the Flatpack CAN reference (PSU negative = battery negative, shared with the GX) | measure ground difference; run for hours | | |
| 3 | DVCC distributes CCL correctly with Quattro + MPPTs + alternator service together | `dbus-spy`: `/Link/ChargeCurrent` is written; total current respects the BMS | | |
| 4 | `/Units/*` telemetry matches PowerSuite / front panel | compare V, I, temperatures, AC input | | |
| 5 | Units settle at the fail-safe voltage within ~15 s of the driver stopping | stop service, measure | | |
| 6 | EEPROM default written (by the driver, or the CLI) persists across a power cycle | check `/Control/EepromWrites`, power cycle, measure | | |
| 7 | Parking: does the unit ack, are the LEDs dark, is the current 0 A | `/Units/<n>/Parked`, `/Units/<n>/ParkConfirmed`, front panel, meter | | |
| 8 | Experimental default-voltage readback (`read-default-voltage`, `0x28 0x15`) returns what was written | CLI `read-default-voltage` after a write | | |
| 9 | What charge current the Quattro is allowed while the Flatpack is parked (is it still given its full share, or does DVCC hold back current for the parked shelf?) | `dbus-spy` `/Link/ChargeCurrent` and the Quattro's charge current limit inside and outside the window | | |
| 10 | Alarm bitfield byte order (which alarm each bit means) | provoke a known alarm (for example pull AC from one unit); compare `/Units/<n>` alarms with the front panel | | |
| 11 | GUI plugin loads via `vam` (or, with `--legacy-apps-dir`, the `/data/apps/enabled` symlink); the stock alternator page shows for ProductId 0xB091 | `install-gui.sh` output, pages in Settings -> Devices | | |
| 12 | `--simulate` dry run on the GX does not disturb DVCC or the real system | run section 4a briefly and watch systemcalc | | |
| 13 | Acceptance of 43.5 V vs 43.7 V as the lowest EEPROM/commanded voltage (the driver uses 43.7 V, upstream's `voltage_min`) | on a bench shelf with the battery disconnected, set 43.5 V and 43.7 V as the default with PowerSuite (the CLI and driver refuse 43.5 V), then read the output on a meter after the logout delay; a clean 43.5 V result is needed before the floor is lowered | | |
| 14 | `/Control/FailsafeVerified` is empty until a real read-back confirms the value, then 1; the service stop test measures the written voltage | run `flatpack2-cli.py read-default-voltage`, then enable `[failsafe] readback`, watch the path, then run the section 9 stop test | | |
| 15 | MQTT override: `W/<portal-id>/alternator/<instance>/Control/Override` with `{"value": 2}` parks the shelf, `0` restores auto | publish, watch `/Control/Override` and `/Control/WindowReason`; confirm the topic with an MQTT explorer | | |
