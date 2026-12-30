# Installing dbus-eltek-flatpack2 on Venus OS

> Not verified on hardware yet. Install it, but do not connect rectifiers to a
> battery bank until you have worked through [COMMISSIONING.md](COMMISSIONING.md).

## Requirements

- A Victron GX running Venus OS v3.x (Python 3 and `velib_python` are in the
  image). Developed against a Cerbo GX.
- Root SSH: *Settings -> General -> Access level -> Superuser*, set a root
  password, enable *SSH on LAN*.
- A CAN interface for the Flatpack2 bus (125 kbit/s): the spare **VE.Can** port,
  or a **gs_usb** USB adapter (for example a CANable with candlelight firmware).
- **DVCC** on (*Settings -> DVCC*), ideally with a BMS, so its charge limits
  steer the shelf. A charge schedule in ESS (*Scheduled charge*) sets *when*
  the shelf may run, unless you use the driver's own schedule (see
  [Schedule without ESS](#schedule-without-ess)).

## The order

The service installs **stopped** and stays down until both `[can] interface` and
`[limits] max_current_a` are set, so a mistake cannot reconfigure the wrong port
(for example the BMS-Can port your battery's BMS uses).

1. Copy the files to the GX.
2. Run `install.sh` (the service stays down).
3. Set the six config keys below in `config.ini`.
4. Dry-run in simulation ([COMMISSIONING.md](COMMISSIONING.md) section 4).
5. Re-run `install.sh`, then `svc -u /service/dbus-eltek-flatpack2`.

## Copy the files

`/data` survives reboots and firmware updates. The package must live in
`/data/etc/dbus-eltek-flatpack2`. From the root of a clone of this repository:

```sh
scp -O -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/
```

`-O` selects the legacy protocol: without it the GX may refuse with
`subsystem request failed`.

**Updating:** run the same command from the clone root. It overwrites the package
files and keeps your `config.ini` (not in the repository). Do not give the existing
package directory as the destination
(`scp -O -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/dbus-eltek-flatpack2/`): that nests a second
copy inside it. Then restart the service:

```sh
ssh root@<gx-ip> svc -t /service/dbus-eltek-flatpack2
```

## Install the service

```sh
ssh root@<gx-ip> /data/etc/dbus-eltek-flatpack2/install.sh
```

`install.sh` is idempotent. It sets executable bits; creates a commented
`config.ini` stub if none exists (never overwrites); symlinks `service/` to
`/service/dbus-eltek-flatpack2`; creates `service/down` unless both
`interface` and `max_current_a` are set (and removes it when they are, so
daemontools starts the service); and adds a marked block to `/data/rc.local`
that re-creates the symlink after a firmware update (inserted before a
trailing `exit`).

`restart.sh` restarts (`svc -t`); `svc -d /service/dbus-eltek-flatpack2` stops.
If started with the config incomplete, the driver logs why and waits 60 s
before exiting, so daemontools does not restart it in a loop.

## Configuration

Put only what you change in `/data/etc/dbus-eltek-flatpack2/config.ini`; it is
merged over `config.default.ini`, which updates replace. Unknown keys are
errors. Restart after editing (`restart.sh`): the log then shows the limits in
use (`limits: max_current_a ...`). Changing `max_current_a` also resets the
runtime *charge current limit* to the new value.

| Key | Default | |
|---|---|---|
| `[can] interface` | empty | **Required.** `canX` or `driver:gs_usb`. |
| `[limits] max_current_a` | empty | **Required.** Lowest rating of the DC cabling, fuse or busbar. |
| `[limits] max_voltage_v` | 53.5 | Ceiling on any commanded voltage: your battery's max charge voltage. |
| `[limits] park_on_zero_current` | false | Park when the requested current is ~0. Leave false: some BMSs (e.g. Pylontech) ask for 0 A when full and while balancing. |
| `[limits] output_offset_v` | 0 | Calibration, -0.3..0.3 V: measured battery voltage minus `/Control/TargetVoltage`. Subtracted from each setpoint sent, never above `max_voltage_v`. |
| `[failsafe] voltage` | off | What the rectifiers do when the driver stops: `off` (43.7 V, about 0 A) or a voltage in 43.7..`max_voltage_v` (charge at any hour). |
| `[failsafe] readback` | true | Read each unit's EEPROM default before writing (verified on a Flatpack2 HE unit). A unit that does not answer falls back to the unit store. |
| `[soc] enabled` | false | SOC-aware control (new, not yet tested on hardware): see ARCHITECTURE.md section 2. The settings are on the GUI's Flatpack2 page. Also enables the schedule source settings (below). |
| `[soc] schedule_source` | (empty) | Starting value of the schedule source: `ess`, `internal` or `auto`. See [Schedule without ESS](#schedule-without-ess). |

To measure `output_offset_v`, set it to 0 first (or add the new difference to the value
already there). With a multimeter at the battery, compare with `/Control/TargetVoltage`
while the voltage is steady and the shelf's current is falling, below its limit but not
0. Example: 52.54 V measured, 52.40 V target: `0.14`. Leave `max_voltage_v` at the real
limit you want.

```ini
[can]
interface = can1            ; EXAMPLE: pick yours below, never the BMS-Can port

[limits]
max_current_a = 40
max_voltage_v = 53.2
```

How the keys behave, and the fail-safe write, are in
[ARCHITECTURE.md](ARCHITECTURE.md) sections 2 to 5.

### Choosing the CAN interface

There is no default. Find out which port is which:

```sh
ls /sys/class/net                          # Venus 3.x on a Cerbo GX: vecan0, vecan1
ip -details -statistics link show vecan0   # state, bitrate, controller, traffic
ip -details -statistics link show vecan1
```

On Venus 3.x the onboard ports are named by function: on a Cerbo GX `vecan0`
is the VE.Can port (controller `sun4i_can`) and `vecan1` is the BMS-Can port.
Older GX images use `can0`/`can1`. The BMS port is the one at 500000 with RX
traffic climbing; the VE.Can port, once its profile is *Disabled*, shows
`state DOWN`/`STOPPED` (still listing its old 250000 bitrate, which is fine:
the driver sets 125 kbit/s on a port that is down).

> **Never use the BMS-Can port.** The driver would reconfigure it to
> 125 kbit/s. As a second defence it refuses to touch an interface that is
> already UP at another bitrate (a port that is down, or already at 125000, is
> fine). The name must match `^[A-Za-z0-9_.:-]+$` and not start with `-`; the
> CLI applies the same rule.

**Onboard VE.Can port:** set its profile to **Disabled** in *Settings ->
Services -> VE.Can port*, or the GX fights the driver for the bitrate. The
driver sets 125 kbit/s itself. After the first start,
`ip -details link show can1` must show `bitrate 125000` and `UP`.

**Wiring the VE.Can port (bench-verified):** on the VE.Can RJ45, pin 7 is
CAN-H and pin 8 is CAN-L. Swapped, the port shows tx-warning/bus-off with
nothing ACKing. Connect the common negative (the rectifier's negative rail and
the GX share one reference) and terminate the bus (120 ohm at each physical end).

**External gs_usb adapter:** `interface = driver:gs_usb` selects it by kernel
driver (also `driver:slcan`). Exactly one interface may match, otherwise the
driver stops with an error; use the literal name then.

## Checking that it works

Logs (tmpfs, lost on reboot; 10 files of about 250 kB):

```sh
tail -F /var/log/dbus-eltek-flatpack2/current | tai64nlocal
```

In `dbus-spy`, look for `com.victronenergy.alternator.eltek_<ifname>`:

- `/Connected` = 1 once a rectifier has logged in; `/Units/<n>/...` per unit.
- `/Control/Source` says what the shelf is doing: `dvcc` (charging),
  `startup` (waiting for DVCC's first write, up to 60 s), `dvcc_lost`
  (fault, parked), `zero_current`, or a window reason: `mode_off`,
  `override_off`, `schedule_closed`, `schedule_unavailable`, `no_schedule`,
  `clock_invalid`. `/Control/WindowOpen`, `/Control/WindowReason` and
  `/Control/NextChange` describe the window.
- `/State` is 252 while charging, 2 on `dvcc_lost`, 0 when parked.
- `/Link/ChargeVoltage` and `/Link/ChargeCurrent` must be rewritten by DVCC.
- `/Control/EepromWrites` (expect 1 per unit after commissioning),
  `/Control/EepromBlocked` (1: lifetime cap of 100 reached or store unhealthy),
  `/Control/StoreHealthy`, `/Control/FailsafeVoltage` (must match your config).

The full path list is in [ARCHITECTURE.md](ARCHITECTURE.md) section 6.

## Overriding the charge window over MQTT

`/Control/Override` (0 auto, 1 force on, 2 force off) and
`/Control/OverrideTimeout` (seconds, 0 = until changed) are plain D-Bus paths,
so Venus OS's MQTT bridge can write them. Set the timeout first (the expiry is
computed when the override is written). The override is not kept across a
driver restart. Force on only opens the window; DVCC must still be writing.

1. Enable *Settings -> Services -> MQTT on LAN*. Plain MQTT has no
   authentication: keep it on a trusted network.
2. Get the portal ID (*Settings -> VRM online portal*) and the device instance
   (`dbus -y com.victronenergy.alternator.eltek_<ifname> /DeviceInstance GetValue`).
3. Publish:

   ```sh
   mosquitto_pub -h <gx-ip> -t 'W/<portal-id>/alternator/<instance>/Control/OverrideTimeout' -m '{"value": 3600}'
   mosquitto_pub -h <gx-ip> -t 'W/<portal-id>/alternator/<instance>/Control/Override' -m '{"value": 2}'   # off
   mosquitto_pub -h <gx-ip> -t 'W/<portal-id>/alternator/<instance>/Control/Override' -m '{"value": 0}'   # auto
   ```

Home Assistant: [homeassistant/](homeassistant/README.md) has a complete package
(schedule, SOC limits, override, status) with a dashboard and broker setup. For the
override alone:

```yaml
mqtt:
  select:
    - name: "Flatpack2 override"
      command_topic: "W/<portal-id>/alternator/<instance>/Control/Override"
      state_topic: "N/<portal-id>/alternator/<instance>/Control/Override"
      options: ["auto", "force_on", "force_off"]
      command_template: >-
        {"value": {{ {"auto": 0, "force_on": 1, "force_off": 2}[value] }}}
      value_template: >-
        {{ ["auto", "force_on", "force_off"][value_json.value | int] }}
```

Unverified on a GX: confirm the topics with an MQTT explorer
(`mosquitto_sub -h <gx-ip> -t 'N/#' -v`). `N/...` values appear only after a
keepalive (`R/<portal-id>/keepalive`); writes need none.

## Schedule without ESS

With `[soc] enabled = true`, the charge schedule can come from the driver
instead of ESS. `/Settings/Schedule/Source` picks it: 0 ESS (the default), 1
internal, or 2 automatic. Automatic uses the internal schedule only after ESS
has been absent for 60 s, and follows ESS again at once. In internal mode
nothing is taken from ESS. Details are in ARCHITECTURE.md section 2, *Schedule
source*.

The internal schedule controls only the rectifiers. With ESS active, ESS still
runs its own schedule and may discharge the battery while the shelf charges.

To choose the source in `config.ini`, set it there and run `restart.sh`:

```ini
[soc]
enabled = true
schedule_source = internal
```

This is a starting value: the GUI, D-Bus and MQTT can still change the source, and
that choice is kept over restarts until you edit `schedule_source` again.

With the GUI pages installed, set all of this on the GX display: *Flatpack2 ->
Schedule source* and *Internal schedule*. Without them, use D-Bus or MQTT.

Example: charge every day from 01:00 for 6 hours, up to 80 %, with a minimum
SOC of 20 % outside the slot. This uses slot 0 (`/Settings/Schedule/0/...`) and
D-Bus commands (MQTT works the same way). Set `Day` last, so the slot stays
closed while it is being written:

```sh
S=com.victronenergy.alternator.eltek_vecan0
dbus -y $S /Settings/Schedule/0/Start SetValue 3600      # 01:00, seconds after midnight
dbus -y $S /Settings/Schedule/0/Duration SetValue 21600  # 6 hours
dbus -y $S /Settings/Schedule/0/Soc SetValue 80          # target 80 %
dbus -y $S /Settings/Schedule/MinSoc SetValue 20         # minimum 20 % outside the slot
dbus -y $S /Settings/Schedule/0/Day SetValue 7           # every day: slot enabled
dbus -y $S /Settings/Schedule/Source SetValue 1          # internal
```

Then check `/Control/ScheduleSource` reads `internal`, and that
`/Control/WindowReason` reads `schedule_open` inside the slot and
`schedule_closed` outside it. Use `2` instead of `1` for automatic. To remove
the slot, set `Day` to -1 (`SetValue -- -1`: the `--` stops `dbus` from reading
-1 as an option).

## The CLI

`tools/flatpack2-cli.py` is a **second controller**: it refuses to run while the
service is up (stop it with `svc -d`), and fails closed if `svstat` is missing.
`--force` overrides. Global options: `--config PATH`, `--interface NAME`
(default `[can] interface`), `--configure-link` (set 125 kbit/s and bring the
link up), `--force`.

| Command | Does |
|---|---|
| `scan [--seconds N]` | List units on the bus. |
| `info <serial\|id>` | Identity, capability, warnings, alarms. |
| `sniff [--raw] [--seconds N]` | Decoded live bus view. Listen-only, so allowed while the service runs (unless `--configure-link`). |
| `park [--seconds N]` | Park all units with the driver's own state machine (default 30 s after discovery), then release. |
| `release` | Release all units. |
| `set-default-voltage <V> --yes-i-understand [--readback] [--max-voltage V]` | Write the EEPROM default to all logged-in units. 43.7..57.6 V, and not above `max_voltage_v` unless `--max-voltage` is given. Recorded in the unit store. |
| `setpoint --voltage V --current A [--seconds N] [--ovp V] [--max-voltage V] [--allow-43.5]` | Bench: log units in and broadcast the voltage and a TOTAL current limit (split per unit, floor 0.1 A each) every second, until Ctrl-C or N seconds. Same voltage ceiling rule as `set-default-voltage`; current 0..`max_current_a` (100 if unset); OVP defaults to ceiling + 2 V. Units revert to their EEPROM default ~13 s after it stops. |
| `--allow-43.5` (on `setpoint` and `set-default-voltage`) | Bench only: lowers the 43.7 V floor to 43.5 V, the documented Flatpack2 minimum, to test whether a unit accepts it. The driver never uses it. |
| `read-default-voltage` | Ask units for their EEPROM default (verified on a Flatpack2 HE unit). |

## Simulation and the unit store

`python3 dbus-eltek-flatpack2.py --simulate 3 [--sim-schedule HH:MM+HOURS]`
runs the whole driver against three simulated rectifiers with no CAN hardware.
Settings and the unit store are in memory, so nothing real is touched. While it
runs, the simulated alternator is visible to DVCC like a real one.
`python3 -m flatpack2.simulator vcan0 --units 3` simulates a shelf on a `vcan`
interface for use with the CLI.

The unit store (serial to id, written fail-safe voltage, lifetime write count)
is `/data/conf/dbus-eltek-flatpack2/units.json`, outside the program directory:
updating the driver keeps it. If it is unreadable the driver leaves it alone and
blocks EEPROM writes (`/Control/StoreHealthy` = 0).

## Optional: GUI pages (version 0.6.0)

Two pages on the GX's local display, under *Settings -> Devices -> Flatpack2
shelf*: **Flatpack2** (source, window, targets, bus V/A/W, fail-safe, EEPROM
state, override and timeout, and with `[soc] enabled` the SOC control state and settings) and **Flatpack2 units** (one entry per rectifier).

- `install-gui.sh` picks the route from the installed gui-v2 (`opkg list-installed
  gui-v2`) and prints which one it used:
  - **gui-v2 1.3.x** (Venus OS 3.86 ships 1.3.29, no `vam`): the 1.3 build goes
    to `/data/apps/available/dbus-eltek-flatpack2/gui-v2/`, linked from
    `/data/apps/enabled/`. That folder holds only this one JSON, because gui-v2 1.3
    loads every `*.json` in it.
  - **gui-v2 >= 1.4** (newer firmware): `vam` adds and enables `EltekVenus.gxa`
    (Venus OS >= 3.70, gui-v2 >= v1.4.4). The script fails if `vam` is missing.
  - Version unreadable: `vam` on PATH selects the vam route, else an existing
    `/data/apps/enabled` the 1.3 route. `--vam` / `--legacy-apps-dir` force one.
- The 1.3 pages are verified on hardware (Venus 3.86, gui-v2 1.3.29, 2026-12-19).
- The gui-v2 plugin API is unofficial and may change; the driver is unaffected
  if it breaks. Pages show on the GX's local display only (not Remote Console
  or VRM), under the Flatpack2 device in the device list.
- Changing the override needs the Installer access level.

```sh
scp -O -r gui-v2-plugin root@<gx-ip>:/data/etc/dbus-eltek-flatpack2/
ssh root@<gx-ip> /data/etc/dbus-eltek-flatpack2/gui-v2-plugin/install-gui.sh
```

Restart the GUI or reboot afterwards. `uninstall-gui.sh` reverses both routes.
To rebuild after editing the QML (needs Qt `rcc`, `lupdate`, `lrelease` and a
gui-v2 checkout; use the v1.3.x checkout for the 1.3 build):
`COMPILER=<gui-v2>/tools/gui-v2-plugin-compiler.py gui-v2-plugin/build-plugin.sh [1.4|1.3]`.
The 1.3 pages (`qml-1.3/`) mirror `qml/`; keep the two in step.

## Firmware updates and uninstall

A firmware update replaces the root filesystem and drops the service symlink;
the `rc.local` block restores it on the next boot. If the service goes missing,
run `install.sh` again.

```sh
/data/etc/dbus-eltek-flatpack2/uninstall.sh            # keeps config.ini and the unit store
/data/etc/dbus-eltek-flatpack2/uninstall.sh --purge    # also deletes them and the logs
rm -rf /data/etc/dbus-eltek-flatpack2                  # program files
```

Once the service stops, the rectifiers fall back to their EEPROM default within
about 15 s. Power the shelf down if that voltage is not safe for your battery.
