# eltek-venus-os

A Venus OS (Victron GX) driver for **Eltek Flatpack2** rectifier shelves over CAN.

The shelf appears as a DVCC-managed charger (`com.victronenergy.alternator`).
Your BMS's charge voltage and current limits steer the rectifiers, an ESS
charge schedule decides when they may run, and anything uncertain parks them.

> Status: **not hardware-verified.** Do not connect it to a battery bank until
> you have worked through [docs/COMMISSIONING.md](docs/COMMISSIONING.md).

## Origin

A Python port, for Venus OS, of
[ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome)
(ESP32/ESPHome, MIT). The protocol reverse-engineering, CAN behaviour and
controller logic (discovery, login, setpoint, parking) come from that project,
and [docs/PROTOCOL.md](docs/PROTOCOL.md) is derived from its notes. Its licence
notice is in [NOTICE](NOTICE). Many thanks to its author and contributors.

## Quick start

The service installs **stopped** and stays down until `[can] interface` and
`[limits] max_current_a` are set. Never use the BMS-Can port.

```sh
scp -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/
ssh root@<gx-ip> /data/etc/dbus-eltek-flatpack2/install.sh     # service stays down
```

Then in `/data/etc/dbus-eltek-flatpack2/config.ini` (find the port with
`cat /etc/venus/canbus_ports` and `ip -details link show type can`):

```ini
[can]
interface = can1              ; required; EXAMPLE only
[limits]
max_current_a = 40            ; required; your DC cabling or fuse rating
max_voltage_v = 53.2          ; default 53.5
park_on_zero_current = false  ; default
[failsafe]
voltage = off                 ; default; or a voltage to charge at if the driver stops
readback = false              ; default
```

Re-run `install.sh`, then `svc -u /service/dbus-eltek-flatpack2`. Set the
onboard VE.Can port's profile to *Disabled*.

## Docs

- [INSTALL.md](docs/INSTALL.md): install, configure, run, CLI, GUI pages
- [COMMISSIONING.md](docs/COMMISSIONING.md): safe bring-up checklist and hardware verification table
- [ARCHITECTURE.md](docs/ARCHITECTURE.md): modules, control rules, fail-safe, D-Bus paths
- [PROTOCOL.md](docs/PROTOCOL.md): the CAN protocol

## Development

```sh
git clone --recurse-submodules https://github.com/smaclachlan/eltek-venus-os
pip install pytest hypothesis ruff
ruff check . && pytest -q
```
