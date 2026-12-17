# eltek-venus-os

A Venus OS (Victron GX) driver for **Eltek Flatpack2** rectifier shelves over CAN.

The shelf appears in Venus OS as a DVCC-managed charger (`com.victronenergy.alternator`).
Your BMS's charge voltage and current limits steer the rectifiers automatically, and the
current is shared correctly with the Multi/Quattro and MPPTs.

> Status: **under development, not yet hardware-verified.** Do not connect it to a battery bank yet.

- Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Protocol: [docs/PROTOCOL.md](docs/PROTOCOL.md), derived from
  [ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome) (MIT)

## Acknowledgements / Origin

This driver is a Python port, for Venus OS, of
[ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome),
an ESP32/ESPHome controller for Flatpack2 rectifiers. The protocol
reverse-engineering, the CAN behaviour and the controller logic (discovery,
login, setpoint, parking) come from that project; our
[docs/PROTOCOL.md](docs/PROTOCOL.md) is derived from its protocol notes.
It is released under the MIT licence; its notice is reproduced in
[NOTICE](NOTICE). Many thanks to its author and contributors.

## Quick start

The service installs **stopped** and stays down until you have chosen a CAN
interface, so it cannot touch the wrong port (never use the BMS-Can port).

1. Copy `dbus-eltek-flatpack2/` to `/data/etc/` on the GX (`scp -O` if the GX
   refuses SFTP) and run `install.sh`; the service stays down.
2. Find the right port (`cat /etc/venus/canbus_ports`,
   `ip -details link show type can`), set `[can] interface` in `config.ini`,
   then set `[limits]` and `[failsafe]`.
3. Dry-run with the simulator, re-run `install.sh`, then `svc -u /service/dbus-eltek-flatpack2`.

```sh
scp -r dbus-eltek-flatpack2 root@<gx-ip>:/data/etc/
ssh root@<gx-ip> /data/etc/dbus-eltek-flatpack2/install.sh     # service stays down
```

Full steps: [docs/INSTALL.md](docs/INSTALL.md), then
[docs/COMMISSIONING.md](docs/COMMISSIONING.md) before connecting a battery.

The onboard VE.Can port's profile must be set to *Disabled*. Use
`tools/flatpack2-cli.py` (`scan`, `info`, `sniff`, `set-default-voltage`) for
commissioning, with the service stopped.

## Development

```sh
git clone --recurse-submodules https://github.com/smaclachlan/eltek-venus-os
pip install pytest hypothesis ruff
pytest
```
