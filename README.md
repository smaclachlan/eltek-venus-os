# eltek-venus-os

A Venus OS (Victron GX) driver for **Eltek Flatpack2** rectifier shelves over CAN.

The shelf appears in Venus OS as a DVCC-managed charger (`com.victronenergy.alternator`).
Your BMS's charge voltage and current limits steer the rectifiers automatically, and the
current is shared correctly with the Multi/Quattro and MPPTs.

> Status: **under development, not yet hardware-verified.** Do not connect it to a battery bank yet.

- Design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Protocol: [docs/PROTOCOL.md](docs/PROTOCOL.md), derived from
  [ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome) (MIT)

## Development

```sh
git clone --recurse-submodules https://github.com/smaclachlan/eltek-venus-os
pip install pytest hypothesis ruff
pytest
```
