# Installing dbus-eltek-flatpack2 on Venus OS

> The driver has not been verified on hardware yet. Install it, but do not
> connect rectifiers to a battery bank until you have worked through
> [COMMISSIONING.md](COMMISSIONING.md).

## Requirements

- A Victron GX device running Venus OS **v3.x** (Python 3 and `velib_python`
  are part of the image; the driver uses the system copy). Developed against a
  Cerbo GX. Other GX models work if they expose a CAN interface.
- **Root SSH access**: *Settings -> General -> Access level -> Superuser*, set a
  root password, enable *SSH on LAN* (*Settings -> General*).
- A CAN interface for the Flatpack2 bus (125 kbit/s). Either:
  - the Cerbo's spare **VE.Can** port, or
  - a **gs_usb** USB adapter, for example a CANable with *candlelight* firmware.
- **DVCC** switched on (*Settings -> DVCC*), ideally with a BMS on the system,
  so the charge voltage and current limits steer the shelf.

## Before you start: the order

The service installs **stopped** and stays down until you choose a CAN
interface, so a mistake cannot reconfigure the wrong port (for example the
BMS-Can port your Pylontech BMS uses). The order:

1. Copy the files to the GX (below).
2. Run `install.sh`. The service stays down (a `service/down` file is created).
3. Choose the CAN interface and set it in `config.ini`.
4. Set `[limits]` for your battery and `[failsafe]` for what the rectifiers do
   if the driver stops.
5. Do a dry run with the simulator (COMMISSIONING.md, section 4a).
6. Start the service: `svc -u /service/dbus-eltek-flatpack2`.

## Copy the files to `/data/etc`

`/data` survives reboots and firmware updates; the rest of the filesystem does
not. The package must live in `/data/etc/dbus-eltek-flatpack2`.

```sh
# from your computer, in the repository root
scp -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/
```

Newer OpenSSH versions (9.0 and later) make `scp` use the SFTP protocol. Whether
that works depends on the GX's SSH server: if the GX refuses it (for example
with `subsystem request failed` or `sftp-server: not found`), use the legacy
protocol with `scp -O -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/`. Or
copy a tarball over `ssh`.

or from a release tarball (when one is published):

```sh
scp dbus-eltek-flatpack2-<version>.tar.gz root@<gx-ip>:/tmp/
ssh root@<gx-ip> 'tar -xzf /tmp/dbus-eltek-flatpack2-<version>.tar.gz -C /data/etc'
```

## Install the service

```sh
ssh root@<gx-ip>
/data/etc/dbus-eltek-flatpack2/install.sh
```

`install.sh` is idempotent. It:

1. sets the executable bits;
2. creates `config.ini` **only if it does not exist** (it never overwrites your
   config). It is an *override stub*, not a copy of the defaults: it holds only
   the keys you set, and everything else comes from `config.default.ini`
   (which an update may replace);
3. symlinks `service/` to `/service/dbus-eltek-flatpack2`, so daemontools
   supervises it;
4. creates `service/down` if no `[can] interface` is set in `config.ini` or
   `config.default.ini` (the default is empty), so the service does **not**
   start. If an interface is set, it removes `service/down`, and daemontools
   starts the service within a few seconds;
5. adds a marked block to `/data/rc.local` that re-creates the symlink after a
   firmware update (the new root filesystem has no symlink). An existing block
   is detected and not duplicated. If `rc.local` ends in an `exit` line, the
   block is inserted **before** it (anything after `exit` never runs);
   otherwise it is appended.

After you set the interface (and the limits), re-run `install.sh` to remove
`service/down`, then start the service with `svc -u /service/dbus-eltek-flatpack2`.
`restart.sh` restarts it (`svc -t`); `svc -d /service/dbus-eltek-flatpack2`
stops it.

If you start the service by some other means with `[can] interface` empty, it
logs `[can] interface is not set ...` and waits 60 s before exiting, so
daemontools does not restart it in a tight loop.

## Choosing the CAN interface

Edit `/data/etc/dbus-eltek-flatpack2/config.ini`. Only keys you want to change
are needed; unset keys fall back to `config.default.ini`. The restart is manual:
`/data/etc/dbus-eltek-flatpack2/restart.sh`.

**There is no default interface.** Find out which port is which first:

```sh
cat /etc/venus/canbus_ports
ip -details link show type can
```

> **Never point the driver at the BMS-Can port** (the one your Pylontech or
> other BMS uses). It would reconfigure that port to 125 kbit/s and break the
> BMS link. As a second line of defence, with `configure_link = true` the driver
> refuses to reconfigure an interface that is already UP at a different bitrate
> and logs what it found, unless `[can] force_reconfigure = true`. A port that
> is down, or already at 125000, is not refused.

### Option A: onboard VE.Can port (Cerbo GX)

1. Set the port's profile to **Disabled** in the GX GUI:
   *Settings -> Services -> VE.Can port* (the exact path differs slightly between
   firmware versions). If the GX owns the port with an active profile, it will
   fight the driver over the bitrate.
2. Find which `canX` is the port:

   ```sh
   cat /etc/venus/canbus_ports
   ip -details link show type can
   ```

3. In `config.ini`:

   ```ini
   [can]
   interface = can1        ; EXAMPLE ONLY: the spare VE.Can port, not the BMS port
   bitrate = 125000
   configure_link = true   ; the driver sets 125 kbit/s itself
   ```

Whether the bitrate setting persists with the profile *Disabled*, and which
physical port maps to which `canX`, are hardware verification items (see
[COMMISSIONING.md](COMMISSIONING.md#hardware-verification-items)). Confirm with
`ip -details link show can1` after the service has started: it must show
`bitrate 125000` and state `UP`.

### Option B: external gs_usb adapter

Plug in the adapter (a CANable with candlelight firmware enumerates as
`gs_usb`). Then:

```sh
ip -details link show type can     # the new interface appears here
ls -l /sys/class/net/can*/device/driver
```

Select it by driver so a changed interface number does not matter:

```ini
[can]
interface = driver:gs_usb
configure_link = true
```

Exactly one interface may match; the driver stops with a clear error on zero
or several matches (then use the literal name). Do not use the VE.Can
profile settings for an external adapter; the GX does not manage it.

### Interface name validation

The interface value ends up in `ip` commands and sysfs lookups, so it is
validated: it must match `^[A-Za-z0-9_.:-]+$` and must not start with `-`
(`driver:<name>` is allowed). `flatpack2-cli.py --interface` applies the same
rule (including for a value read from `config.ini`) and exits with an error
instead of passing the string on.

## Logs

```sh
tail -F /var/log/dbus-eltek-flatpack2/current | tai64nlocal
```

`/var/log` is a tmpfs on Venus OS: logs are lost on reboot. multilog
(`multilog t s250000 n10`) keeps up to 10 files of about 250 kB.

## Checking that it works

Use `dbus-spy` (SSH in, run `dbus-spy`) and look for
`com.victronenergy.alternator.eltek_<ifname>`. Useful paths:

- `/Connected` = 1 once at least one rectifier has logged in;
- `/Units/Count` and `/Units/<n>/Serial`, `/Voltage`, `/Current`;
- `/Control/Source` says why the shelf is doing what it does. While charging:
  `dvcc` (the BMS/DVCC is in charge), `standalone` (fixed values, only if
  `standalone_allowed`), `startup` (waiting for DVCC's first write, up to
  `startup_grace_s`), `fallback` (DVCC link lost). When off or parked:
  `off`, `mode_off` (`/Mode` = Off), `override_off`, `schedule_closed`,
  `zero_current` (see below), `no_schedule` (no enabled ESS slots) or
  `clock_invalid` (the system clock is implausible, so the window is treated as
  closed). An **unreadable** ESS schedule parks too. `override_on` and
  `schedule_open` mean the window is open (`/Control/WindowReason`);
- `/Link/ChargeVoltage`, `/Link/ChargeCurrent`: DVCC must rewrite these
  periodically;
- `/State` is 252 (*External control*) under DVCC, 3 (*Bulk*) for `startup` and
  `standalone`, 2 (*Fault*) on `fallback`, and **0 (*Off*) when the rectifiers
  are parked** (any closed-window reason);
- `/Control/WindowOpen`, `/Control/WindowReason`, `/Control/NextChange` (unix
  time of the next open/close);
- `/Control/Override` (0 auto, 1 force on, 2 force off), `/Control/OverrideTimeout`
  and `/Control/OverrideExpires`;
- `/Control/FailsafeMode` (0 off, 1 charge) and `/Control/FailsafeVoltage`: must
  match your `[failsafe]`;
- `/Control/FailsafeVerified`: 1 only once a read-back confirmed the fail-safe
  voltage; empty means **unverified** (the default); 0 means a mismatch persisted
  after retries (see "Fail-safe write" below);
- `/Mgmt/ProcessName` = `dbus-eltek-flatpack2` and `/ProductId` = `0xB091`;
- `/Control/EepromWrites` (writes so far; expect 1 per unit after commissioning)
  and `/Control/EepromBudgetExceeded` (1 means the lifetime cap or an unhealthy store stopped a write);
- `/Units/<n>/Parked` and `/Units/<n>/ParkConfirmed`.

## Behaviour worth knowing (ARCHITECTURE.md section 9)

- **Zero current parks.** If the total current the driver would command is at or
  below 0.5 A for 10 s (`park_below_a`, `park_hold_s`), the shelf is parked
  (reason `zero_current`) and released again once the request is at least 1.0 A.
  The startup grace and fallback currents default to 0 A, so the shelf stays
  parked until DVCC supplies a real limit.
- **An unknown or empty charge schedule parks.** If the ESS schedule cannot be
  read, or has no enabled slots, the shelf is parked rather than assumed open.
  You can override that on purpose with the override (below).
- **The ESS SoC-target feature is gone.** The old "park when the ESS SoC target
  is reached" option read the wrong Victron flag and was removed, so there is
  no setting for it any more. Use the schedule, the override, or DVCC limits.
- **Lowest voltage 43.7 V.** Every commanded or written voltage (the `off`
  fail-safe, `off_voltage_v`, the CLI) is at least 43.7 V, not 43.5 V, until a
  bench test shows 43.5 V is accepted (COMMISSIONING.md, hardware item 13).
- **ProductId 0xB091** (Victron "generic alternator"): the stock gui-v2
  alternator page shows Mode, State and Error for the shelf without any plugin.
  The optional plugin's pages are keyed to the same id and hide their rows
  unless `/Mgmt/ProcessName` is `dbus-eltek-flatpack2`, so a different
  alternator will not show Flatpack rows.

### Unit store

The unit store (serial -> unit ID, written fail-safe voltages, EEPROM write
counters) is `/data/conf/dbus-eltek-flatpack2/units.json`, with
`units.json.bak` written before every save. It is outside the program
directory, so **updating or replacing `/data/etc/dbus-eltek-flatpack2` no longer
wipes it**, and `uninstall.sh` keeps it unless `--purge` is given. If both the
file and its backup are unreadable, or a save fails, EEPROM writes are blocked
(`/Control/EepromBudgetExceeded` = 1, error in the log) until it is fixed;
the driver does not start over with an empty store. An old store at
`/data/etc/dbus-eltek-flatpack2/units.json` is not read any more: copy it to
the new path before the first start of the new version if you want to keep the
history (the wear counters especially).

### Fail-safe write

The driver writes the fail-safe voltage to the rectifiers' EEPROM automatically,
in a simple way, per unit: with `[failsafe] readback = true` it first reads the
unit's current default and skips the write if it already matches; otherwise it
writes only if the unit store has no matching record for that serial. It waits
for a status frame *after* the latest login and at least 3 login refreshes
(10 s) logged in, needs a cleanly loaded and saved unit store, and counts a write
only once the frame was actually sent. With read-back on it then reads the value
back, retrying a mismatch at most twice. The only wear guard is the lifetime cap
(`eeprom_lifetime_cap`, 100). The clock is irrelevant.
`readback` defaults to false because the read-back frame is unverified on
hardware: enable it after the bench test with `flatpack2-cli.py
read-default-voltage` (COMMISSIONING.md). Until a read-back confirms the value
`/Control/FailsafeVerified` stays empty and the GUI shows "unverified". Treat it
as unverified until you have done the service stop test (COMMISSIONING.md
section 9). The old `verify_readback`, `eeprom_write_budget_per_day` and
`default_write_min_interval_s` keys are ignored with a warning.

## Overriding the charge window over MQTT

`/Control/Override` (0 auto, 1 force on, 2 force off) and
`/Control/OverrideTimeout` (seconds, 0 = until changed) can be written by anything
that writes D-Bus paths, including Venus OS's own MQTT bridge (`dbus-mqtt`).
That is the command channel for automations such as Home Assistant. Set the
timeout first: the expiry is worked out when the override is written.

1. Enable MQTT on the GX: *Settings -> Services -> MQTT on LAN* (plain text or
   SSL). Plain MQTT has no authentication, so anyone on your LAN can write
   to the system; keep it on a trusted network.
2. Find the **portal ID**: *Settings -> VRM online portal -> VRM portal ID*, or
   on the GX `dbus -y com.victronenergy.system /Serial GetValue`.
3. Find the alternator's **device instance**:
   `dbus -y com.victronenergy.alternator.eltek_<ifname> /DeviceInstance GetValue`,
   or subscribe to `N/<portal-id>/alternator/+/Mgmt/ProcessName` and look for
   `dbus-eltek-flatpack2`.
4. Publish to the write topic, with a JSON payload:

   ```sh
   # force the shelf off (park) for the timeout set below
   mosquitto_pub -h <gx-ip> -t 'W/<portal-id>/alternator/<instance>/Control/OverrideTimeout' -m '{"value": 3600}'
   mosquitto_pub -h <gx-ip> -t 'W/<portal-id>/alternator/<instance>/Control/Override' -m '{"value": 2}'
   # back to automatic
   mosquitto_pub -h <gx-ip> -t 'W/<portal-id>/alternator/<instance>/Control/Override' -m '{"value": 0}'
   ```

   Force on (`1`) is also how you deliberately charge while the schedule is
   unknown or empty (those park the shelf by default).

Home Assistant (`configuration.yaml`; replace the IDs):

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

**Unverified:** these topics follow the documented dbus-mqtt scheme but were not
tried on a GX. Check the exact topic with an MQTT explorer (for example
`mosquitto_sub -h <gx-ip> -t 'N/#' -v`, or MQTT Explorer) before relying on it.
dbus-mqtt only publishes `N/...` values after a keepalive
(`R/<portal-id>/keepalive`), so the state topic may stay silent until you send
one. Writes need no keepalive. Whether the override survives a driver restart
is not specified here.

For one-off diagnostics without the service use
`tools/flatpack2-cli.py scan` (see COMMISSIONING.md). It refuses to run
while the service is up, because two controllers on one bus conflict.

## Firmware updates and rc.local

A Venus OS firmware update replaces the root filesystem, so `/service/dbus-eltek-flatpack2`
disappears. `/data` is kept. The marked block in `/data/rc.local` re-creates the
symlink on the next boot, and daemontools starts the service. If you edit
`rc.local` yourself, leave the lines between the markers alone:

```sh
# >>> dbus-eltek-flatpack2 (managed by install.sh) >>>
...
# <<< dbus-eltek-flatpack2 <<<
```

If a firmware update ever leaves the service missing, run `install.sh` again.

## Optional: GUI pages

The driver works without this. The plugin adds two pages to the GX's local
display, under Settings -> Devices -> the Flatpack2 shelf: **Flatpack2**
(control source, charge window and reason, next change, targets, bus V/A/W,
the comms-failure fail-safe, EEPROM writes and limit, plus the Auto / Force on
/ Force off override and its timeout, and "Fail-safe verified") and **Flatpack2 units** (one entry per
rectifier, opening its voltage, current, AC, temperatures, park state, alarms
and model).

Caveats:

* The gui-v2 plugin API (`Victron.GuiPlugins`) is **unofficial and may change**
  between Venus OS releases. If a release breaks the pages, the driver is
  unaffected; run `uninstall-gui.sh`.
* Pages show on the **local display only** (not the remote console or VRM).
* Needs Venus OS **>= 3.70** and gui-v2 **>= v1.4.4** (first release with the
  complete plugin module). No `--min-venus-os` is set in the app: we have no
  authoritative gui-v2 -> Venus OS mapping.
* The override and timeout need the **Installer** access level to change.
  Set the timeout before the override: the driver works out the expiry when the
  override is written.

* The pages are keyed to ProductId 0xB091 (the stock alternator page also
  shows for the shelf) and every row is hidden unless `/Mgmt/ProcessName` is
  `dbus-eltek-flatpack2`. "Fail-safe verified" reads
  `/Control/FailsafeVerified`; no value shows "unverified".

**`vam` is required.** `install-gui.sh` fails with a non-zero exit and an error
message if `vam` (venus-extension-manager) is not on `PATH`; it does not fall
back silently. Install `vam` first. The prebuilt `EltekVenus.gxa` (version
0.3.0) and `gui-v2/EltekVenus.Flatpack2.json` ship in the repo:

```sh
scp -r gui-v2-plugin root@<gx-ip>:/data/etc/dbus-eltek-flatpack2/
ssh root@<gx-ip> /data/etc/dbus-eltek-flatpack2/gui-v2-plugin/install-gui.sh
```

It runs `vam remove EltekVenus` (errors ignored), `vam add EltekVenus.gxa`,
`vam enable EltekVenus`. This is the mechanism gui-v2's plugin docs describe
for current releases.

Only if your image loads plugins from `/data/apps` instead, run
`install-gui.sh --legacy-apps-dir`: it copies the QML and JSON to
`/data/apps/available/dbus-eltek-flatpack2` and links it into
`/data/apps/enabled/` (the layout from the older gui-v2 wiki). That route
does not need `vam`.

Then restart the GUI or reboot the GX. `uninstall-gui.sh` reverses both routes
(`vam remove EltekVenus`, and the symlink and app folder).

Rebuilding (after editing the QML) needs Python 3 and Qt's `rcc`, `lupdate` and
`lrelease`, which a GX does not have. Do it on a workstation with a gui-v2
checkout: `COMPILER=<gui-v2>/tools/gui-v2-plugin-compiler.py
gui-v2-plugin/build-plugin.sh`. It writes the JSON and packs the `.gxa` with
`gui-v2-gxa-builder.py` (pure Python). `install-gui.sh` compiles on the GX only
for `--legacy-apps-dir` when the JSON is missing or `FORCE_BUILD=1`, using
`/opt/victronenergy/gui-v2/gui-v2-plugin-compiler.py` if the image has it.

**Not verified on a GX (nothing here has run on one):**

* That the pages load and display correctly in gui-v2, and that the override
  and timeout writes work.
* That `vam add` accepts a `.gxa` (gui-v2's docs say `.gx-app` built with
  `gx-app-build` in one place and `.gxa` from the gxa builder in another), and
  that `vam remove`/`add`/`enable` behave as assumed (the venus-extension-manager
  docs were not readable). If `vam add` fails, try `--legacy-apps-dir`, or
  report the error.
* That 3.86 still honours the `/data/apps/enabled` symlink (`--legacy-apps-dir`).
* The `/Control/FailsafeMode` and `/Control/FailsafeVoltage` paths are read
  as documented in ARCHITECTURE.md 7.3a; the row shows "--" if they are absent.

## Uninstall

```sh
/data/etc/dbus-eltek-flatpack2/uninstall.sh            # keeps config.ini and the unit store
/data/etc/dbus-eltek-flatpack2/uninstall.sh --purge    # also deletes them (incl. /data/conf/dbus-eltek-flatpack2/units.json*) and the logs
rm -rf /data/etc/dbus-eltek-flatpack2                  # removes the program files
```

Once the service stops, the rectifiers fall back to their EEPROM default
voltage within about 15 s (see COMMISSIONING.md). Disconnect or power down
the shelf if that voltage is not safe for your battery.
