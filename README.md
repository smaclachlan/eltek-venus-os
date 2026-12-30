# Eltek Flatpack2 for Venus OS

Drive an Eltek Flatpack2 rectifier shelf as a DVCC-managed charger on a Victron GX device.

[![CI](https://github.com/smaclachlan/eltek-venus-os/actions/workflows/ci.yml/badge.svg)](https://github.com/smaclachlan/eltek-venus-os/actions/workflows/ci.yml)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](LICENSE)
![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-blue.svg)
![Venus OS 3.x](https://img.shields.io/badge/Venus%20OS-3.x-1c75bc.svg)
![hardware: partly verified](https://img.shields.io/badge/hardware-partly%20verified-orange.svg)

## What it does

`dbus-eltek-flatpack2` turns a shelf of Eltek Flatpack2 rectifiers into a native
charger on a Victron GX. It publishes one `com.victronenergy.alternator` service,
so DVCC treats the shelf like any other charge source: the battery BMS's charge
voltage and current limits steer the rectifiers. An ESS scheduled-charge window
(or, with `[soc] enabled`, the driver's own schedule; or an external override,
for example Home Assistant over MQTT) decides *when* they run. At any other time, and whenever something is uncertain, they are parked.

> [!WARNING]
> **Only partly verified on hardware.** A first bench test (2026-12-18, Cerbo GX,
> Venus OS 3.86, one Flatpack2 HE unit) confirmed CAN wiring, discovery and
> login, the fail-safe EEPROM write with read-back and power-cycle fallback.
> A second bench test (2026-12-19) verified the driver's park and the GUI pages on the
> GX local display. Charging under DVCC and alarms are not yet verified: see the
> [verification table](docs/COMMISSIONING.md#hardware-verification-items). The
> rest is tested against a simulated shelf and bus only. This drives a mains-powered, high-current charger connected to a
> battery. Work through [docs/COMMISSIONING.md](docs/COMMISSIONING.md) before
> connecting it to a battery bank, with a DC isolator you can open. It comes with
> no warranty (see [LICENSE](LICENSE)); you are responsible for your installation.

## Features

**Victron integration**
- Appears as a DVCC alternator service with ProductId `0xB091`, so the stock
  GUI alternator page shows Mode, State and Error.
- Uses standard D-Bus paths, so it is visible over MQTT and to other GX services
  (how VRM displays it is not yet verified).
- Optional gui-v2 pages (installed by `install-gui.sh`: `vam` or `/data/apps`, by gui-v2 version): a shelf overview and one entry per rectifier.

**Charge control**
- Follows DVCC's charge voltage and current limits, clamped to your configured maxima.
- Charges inside the ESS scheduled-charge slots (or the driver's own, see below); parks outside them.
- A force-on / force-off override (`/Control/Override`) with an optional timeout,
  writable from MQTT or the GUI.
- Optional SOC-aware control (`[soc] enabled`, off by default; **new, tested in simulation
  only**): stop at the open charge slot's target SOC, or *maintain* it by supplying the DC
  loads (battery current regulated to zero, slowly), and recover to the minimum SOC.
  Target and minimum SOC come from ESS by default; the stop/maintain choices are GX
  settings on the Flatpack2 page. Invalid SOC falls back to the plain window. See
  [ARCHITECTURE.md](docs/ARCHITECTURE.md#2-control-rules).
- Own charge schedule without ESS (`[soc] enabled`, **new, not tested on hardware**):
  five slots and a minimum SOC on the driver, chosen with `/Settings/Schedule/Source`
  (0 ESS, 1 internal, 2 automatic: internal whenever ESS is absent). Nothing is taken
  from ESS in internal mode. See [INSTALL.md](docs/INSTALL.md#schedule-without-ess).
- Optional `park_on_zero_current`: park when the requested current is about 0.
  Off by default, because some BMSs (Pylontech, for example) request 0 A when full
  and repeatedly while balancing, which would make the shelf park and resume over and over.

**Safety**
- A hard voltage ceiling (`max_voltage_v`) and a **required** current limit (`max_current_a`).
- The rectifier over-voltage shutdown is set 2 V above the ceiling.
- Losing DVCC, an unreadable schedule or an invalid clock parks the shelf; there is no fallback voltage.
- The comms-failure default voltage in each unit's EEPROM is written once, never
  per charge window, with an optional read-back and a lifetime cap of 100 writes.
- Refuses to start without an explicit CAN interface, and will not reconfigure
  an interface that is already UP at another bitrate (such as the BMS-Can port).

**Operations**
- Runs as a daemontools service and is restored after firmware updates through `/data/rc.local`.
- `--simulate N` runs the whole driver against N simulated rectifiers, with no CAN hardware.
- A commissioning CLI (`flatpack2-cli.py`): `scan`, `info`, `sniff`, `park`, `release`,
  `set-default-voltage`, `read-default-voltage`, and a bench `setpoint` (hold a voltage and
  current limit directly; `--allow-43.5` tests the 43.5 V minimum).

## How it fits together

```mermaid
flowchart LR
    BMS["Battery BMS"] -- "BMS-Can" --> SC["GX systemcalc<br/>(DVCC)"]
    SC -- "/Link/ChargeVoltage<br/>/Link/ChargeCurrent" --> D["dbus-eltek-flatpack2"]
    ESS["ESS schedule<br/>(localsettings)"] --> D
    OVR["Override<br/>(MQTT / GUI)"] --> D
    D -- "CAN 125 kbit/s<br/>VE.Can port or USB-CAN" --> SHELF["Flatpack2 shelf"]
    SHELF --> BUS["DC bus / battery"]
```

Rules, frame details and the fail-safe are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Compatibility and requirements

| Component | Requirement |
|---|---|
| GX device | Developed against a Cerbo GX on Venus OS v3.x. **Tested in simulation only.** |
| GUI pages (optional) | Venus OS >= 3.70 and gui-v2 1.3.x (`/data/apps`) or >= v1.4.4 (with `vam`, venus-extension-manager). The plugin API is unofficial and may change; the driver is unaffected. |
| CAN interface | The onboard VE.Can port with its profile set to *Disabled*, or a `gs_usb` USB adapter (e.g. a CANable with candlelight firmware). Never the BMS-Can port. |
| Rectifiers | Eltek Flatpack2 48 V (HE) rectifiers, the units the upstream project was built on. Other Flatpack2 variants are untested. |
| Battery | Any battery whose BMS drives DVCC (a managed battery on the GX, e.g. over BMS-Can). Developed against a Pylontech US3000C. |
| Python | 3.8 or newer, as shipped on the GX. No extra packages. |

## Quick start

The service installs **stopped** and stays down until `[can] interface` and
`[limits] max_current_a` are set.

```sh
scp -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/
ssh root@<gx-ip> /data/etc/dbus-eltek-flatpack2/install.sh     # service stays down
```

Find your CAN port with `ls /sys/class/net` (on Venus 3.x a Cerbo GX has
`vecan0` = VE.Can and `vecan1` = BMS-Can) and `ip -details -statistics link show <name>`, then put only what you change in
`/data/etc/dbus-eltek-flatpack2/config.ini`:

```ini
[can]
interface = vecan0            ; VE.Can port (profile Disabled); never the BMS-Can port
[limits]
max_current_a = 40            ; lowest rating of your DC cabling or fuse
max_voltage_v = 53.2          ; your battery's max charge voltage
```

| Key | Required | Default | Meaning |
|---|---|---|---|
| `[can] interface` | yes | empty | `canX`, or `driver:gs_usb` / `driver:slcan` to select an adapter by driver. |
| `[limits] max_current_a` | yes | empty | Lowest rating of the DC cabling, fuse or busbar. |
| `[limits] max_voltage_v` | no | `53.5` | Ceiling on any commanded voltage (at most 57.6). |
| `[limits] park_on_zero_current` | no | `false` | Park when the requested current is about 0. |
| `[limits] output_offset_v` | no | 0 | Calibration, -0.3..0.3 V: measured battery voltage minus `/Control/TargetVoltage`. Subtracted from each setpoint sent, never above `max_voltage_v`. |
| `[failsafe] voltage` | no | `off` | Voltage the rectifiers revert to when the driver stops: `off` (43.7 V, about 0 A) or 43.7..`max_voltage_v`. |
| `[failsafe] readback` | no | `true` | Read each unit's EEPROM default before writing (verified on a Flatpack2 HE unit). A unit that does not answer falls back to the unit store. |
| `[soc] enabled` | no | `false` | SOC-aware control (not yet tested on hardware). Off: behaviour is unchanged. |
| `[soc] schedule_source` | no | (empty) | Starting value of `/Settings/Schedule/Source`: `ess`, `internal` or `auto`. Applied when edited; later GUI, D-Bus or MQTT changes are kept. |

Re-run `install.sh`: it removes the hold and starts the service.
Set the onboard VE.Can port's profile to *Disabled* first. Verify in `dbus-spy` by
looking for `com.victronenergy.alternator.eltek_<ifname>`: `/Connected` is 1 once a
rectifier has logged in, and `/Control/Source` says what the shelf is doing.

Full steps, including the CLI and the GUI pages, are in
[docs/INSTALL.md](docs/INSTALL.md); do the bring-up checks in
[docs/COMMISSIONING.md](docs/COMMISSIONING.md) before connecting a battery.

## D-Bus at a glance

Service name: `com.victronenergy.alternator.eltek_<ifname>`.

| Path | Meaning |
|---|---|
| `/Control/Source` | What the shelf is doing: `dvcc`, `startup`, `dvcc_lost`, `zero_current`, or a window reason such as `schedule_closed`. |
| `/Control/WindowOpen`, `/Control/WindowReason`, `/Control/NextChange` | The charge window. |
| `/Control/Override` | Writable: 0 auto, 1 force on, 2 force off. |
| `/Control/OverrideTimeout` | Writable: seconds, 0 = until changed. Set it before the override. |
| `/Control/ScheduleSource` | With `[soc] enabled`, read-only: the schedule in use, `ess`, `internal` or `detecting`. |
| `/Control/TargetVoltage`, `/Control/TargetCurrent` | What the driver is commanding. |
| `/Dc/0/Voltage`, `/Dc/0/Current`, `/Dc/0/Power` | Shelf output. |
| `/State` | 252 while charging, 2 on `dvcc_lost`, 0 otherwise. |
| `/Soc/State`, `/Soc/Reason`, `/Soc/Actual`, `/Soc/Target`, `/Soc/Minimum`, `/Soc/NetCurrent`, `/Soc/CommandedCurrent` | SOC control, only with `[soc] enabled`. Settings under `/Settings/Soc/`. |
| `/Settings/Schedule/Source`, `/Settings/Schedule/MinSoc`, `/Settings/Schedule/<0..4>/{Day,Start,Duration,Soc}` | Only with `[soc] enabled`, writable: the charge schedule source (0 ESS, 1 internal, 2 automatic), the minimum SOC, and the driver's five slots. Settings under `/Settings/Schedule/`. |
| `/Control/EepromWrites`, `/Control/EepromBlocked` | EEPROM write count; 1 if writes are blocked (lifetime cap or unhealthy store). |
| `/Units/<n>/...` | Per-rectifier telemetry (first four units). |

The override is a plain D-Bus path, so Venus OS's MQTT bridge can write it:

```sh
mosquitto_pub -h <gx-ip> -t 'W/<portal-id>/alternator/<instance>/Control/Override' -m '{"value": 1}'
```

Check the exact topic with an MQTT explorer first (`<instance>` is the DeviceInstance, 40 by default).

The override is not kept across a driver restart. Force-on only opens the window;
DVCC must still be writing. A Home Assistant example is in [docs/INSTALL.md](docs/INSTALL.md);
the full path list is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) section 6.

## Documentation

- [Home Assistant package](docs/homeassistant/README.md): control and status over MQTT
- [INSTALL.md](docs/INSTALL.md): install, configure, run, MQTT override, CLI, GUI pages
- [COMMISSIONING.md](docs/COMMISSIONING.md): safe bring-up checklist and hardware verification table
- [ARCHITECTURE.md](docs/ARCHITECTURE.md): modules, control rules, fail-safe, D-Bus paths
- [PROTOCOL.md](docs/PROTOCOL.md): the Flatpack2 CAN protocol

## Development

```sh
git clone --recurse-submodules https://github.com/smaclachlan/eltek-venus-os
cd eltek-venus-os
pip install pytest hypothesis ruff
ruff check . && pytest -q
```

Try the whole driver without hardware, on a private D-Bus (needs dbus-python
and PyGObject; on a GX, stop the service first):

```sh
cd dbus-eltek-flatpack2 && dbus-run-session -- python3 dbus-eltek-flatpack2.py --simulate 3
```

CI runs the tests on Python 3.8 and 3.12. The core of the `flatpack2` package
(protocol, transport, link, shelf, store, control, window, simulator) has no Venus OS
or D-Bus dependency, so it is testable on any machine and reusable for a plain Linux
controller; only `dbusservice.py` and the entry script are Venus-specific.

## Contributing

Issues and pull requests are welcome. **Hardware test reports are the most
valuable contribution**: the open questions are listed in
[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) section 8, and results go in the table
in [docs/COMMISSIONING.md](docs/COMMISSIONING.md).

## Acknowledgements

This project is a Python port for Venus OS of the protocol work and controller
behaviour (discovery, login, setpoint, parking) in
[ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome)
(ESP32/ESPHome, MIT).

That project builds in part on the earlier MIT-licensed ESPHome controller by
Tomas Antal ([taHC81/Eltek-Flatpack2-ESPhome](https://github.com/taHC81/Eltek-Flatpack2-ESPhome))
and credits protocol groundwork from
[the6p4c/Flatpack2](https://github.com/the6p4c/Flatpack2) (GPL-3.0).
The latter is acknowledged as an upstream protocol reference.

The Python implementation, shelf management architecture and Venus OS
integration were developed for this project, drawing on the upstream protocol
research and controller behaviour. The upstream MIT licence notices are
preserved in [NOTICE](NOTICE). Thanks to the authors and contributors for
making their work available.

The D-Bus plumbing uses Victron's [velib_python](https://github.com/victronenergy/velib_python).

## Licence

[MIT](LICENSE). This project is not affiliated with or endorsed by Victron Energy
or Eltek. Victron, Venus OS, Eltek and Flatpack are trademarks of their respective owners.
