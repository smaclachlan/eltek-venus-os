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

## Copy the files to `/data/etc`

`/data` survives reboots and firmware updates; the rest of the filesystem does
not. The package must live in `/data/etc/dbus-eltek-flatpack2`.

```sh
# from your computer, in the repository root
scp -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/
```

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
2. creates `config.ini` from `config.default.ini` **only if it does not exist**
   (it never overwrites your config);
3. symlinks `service/` to `/service/dbus-eltek-flatpack2`, so daemontools
   starts and supervises it;
4. adds a marked block to `/data/rc.local` that re-creates the symlink after a
   firmware update (the new root filesystem has no symlink). An existing block
   is detected and not duplicated.

`restart.sh` restarts the service (`svc -t`). `svc -d /service/dbus-eltek-flatpack2`
stops it and `svc -u ...` starts it.

**Do not leave the service running into a connected battery yet.** If you
want to install without it starting, run `svc -d /service/dbus-eltek-flatpack2`
immediately, or follow COMMISSIONING.md before you power the rectifiers.

## Choosing the CAN interface

Edit `/data/etc/dbus-eltek-flatpack2/config.ini`. Only keys you want to change
are needed; unset keys fall back to `config.default.ini`. The restart is manual:
`/data/etc/dbus-eltek-flatpack2/restart.sh`.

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
   interface = can1        ; the VE.Can port you are using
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

## Logs

```sh
tail -F /var/log/dbus-eltek-flatpack2/current | tai64nlocal
```

`/var/log` is a tmpfs on Venus OS: logs are lost on reboot. multilog keeps
4 files of about 25 kB.

## Checking that it works

Use `dbus-spy` (SSH in, run `dbus-spy`) and look for
`com.victronenergy.alternator.eltek_<ifname>`. Useful paths:

- `/Connected` = 1 once at least one rectifier has logged in;
- `/Units/Count` and `/Units/<n>/Serial`, `/Voltage`, `/Current`;
- `/Control/Source` is `dvcc` while the BMS/DVCC is in charge, `fallback` if the
  link is lost, `off` when the mode is Off;
- `/Link/ChargeVoltage`, `/Link/ChargeCurrent`: DVCC must rewrite these
  periodically;
- `/State` is 252 (*External control*) under DVCC, 2 (*Fault*) on fallback.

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
/ Force off override and its timeout) and **Flatpack2 units** (one entry per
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
* The override and timeout can be changed at the default User access level.
  Set the timeout before the override: the driver works out the expiry when the
  override is written.

Install. The prebuilt `EltekVenus.gxa` and `gui-v2/EltekVenus.Flatpack2.json`
ship in the repo:

```sh
scp -r gui-v2-plugin root@<gx-ip>:/data/etc/dbus-eltek-flatpack2/
ssh root@<gx-ip> /data/etc/dbus-eltek-flatpack2/gui-v2-plugin/install-gui.sh
```

`install-gui.sh` picks a route:

1. **`vam` present (venus-extension-manager):** `vam remove EltekVenus` (errors
   ignored), `vam add EltekVenus.gxa`, `vam enable EltekVenus`. This is the
   mechanism gui-v2's plugin docs describe for current releases.
2. **No `vam`, or no `.gxa`:** copies the QML and JSON to
   `/data/apps/available/dbus-eltek-flatpack2` and links it into
   `/data/apps/enabled/` (the layout from the older gui-v2 wiki).

Then restart the GUI or reboot the GX. `uninstall-gui.sh` reverses both routes
(`vam remove EltekVenus`, and the symlink and app folder).

Rebuilding (after editing the QML) needs Python 3 and Qt's `rcc`, `lupdate` and
`lrelease`, which a GX does not have. Do it on a workstation with a gui-v2
checkout: `COMPILER=<gui-v2>/tools/gui-v2-plugin-compiler.py
gui-v2-plugin/build-plugin.sh`. It writes the JSON and packs the `.gxa` with
`gui-v2-gxa-builder.py` (pure Python). `install-gui.sh` compiles on the GX only
for route 2 when the JSON is missing or `FORCE_BUILD=1`, using
`/opt/victronenergy/gui-v2/gui-v2-plugin-compiler.py` if the image has it.

**Not verified on a GX (nothing here has run on one):**

* That the pages load and display correctly in gui-v2, and that the override
  and timeout writes work.
* That `vam add` accepts a `.gxa` (gui-v2's docs say `.gx-app` built with
  `gx-app-build` in one place and `.gxa` from the gxa builder in another), and
  that `vam remove`/`add`/`enable` behave as assumed (the venus-extension-manager
  docs were not readable). If `vam add` fails, use route 2 by running on a
  system without `vam`, or report the error.
* That 3.86 still honours the `/data/apps/enabled` symlink (route 2).
* The `/Control/FailsafeMode` and `/Control/FailsafeVoltage` paths are read
  as documented in ARCHITECTURE.md 7.3a; the row shows "--" if they are absent.

## Uninstall

```sh
/data/etc/dbus-eltek-flatpack2/uninstall.sh            # keeps config.ini and units.json
/data/etc/dbus-eltek-flatpack2/uninstall.sh --purge    # also deletes them and the logs
rm -rf /data/etc/dbus-eltek-flatpack2                  # removes the program files
```

Once the service stops, the rectifiers fall back to their EEPROM default
voltage within about 15 s (see COMMISSIONING.md). Disconnect or power down
the shelf if that voltage is not safe for your battery.
