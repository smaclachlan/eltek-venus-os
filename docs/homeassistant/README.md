# Home Assistant package

Controls and shows the driver over the GX's MQTT broker.

- `eltek_flatpack2.yaml`: the package (MQTT entities and the keepalive automation).
- `dashboard.yaml`: a view with built-in cards only.

Not tested on a real GX. The package config and every template were checked
against Home Assistant 2026.12 (`check_config` and template rendering), not against
a running system. Needs Home Assistant 2026.5 or newer (the MQTT `time` platform).

## Setup

1. On the GX: *Settings -> Services -> MQTT on LAN*. Note the portal ID
   (*Settings -> VRM online portal*) and the device instance (40 by default).
2. Get the GX's broker into Home Assistant: see *Broker* below.
3. Copy `eltek_flatpack2.yaml` into `/config/packages/` and enable packages in
   `configuration.yaml` (`homeassistant: packages: !include_dir_named packages`).
4. Replace the placeholders in the copy. `PORTAL_ID` is your portal ID. If your
   instance is not 40, replace `alternator/40` too:

   ```sh
   sed -i 's#PORTAL_ID#<your portal id>#g; s#alternator/40#alternator/<instance>#g' packages/eltek_flatpack2.yaml
   ```

5. Check the configuration and restart Home Assistant.
6. Optional: paste `dashboard.yaml` into a new dashboard's raw configuration editor.

The schedule and SOC entities exist only with `[soc] enabled = true` in the driver's
config. Without it they stay unknown.

## Keepalive

Venus publishes `N/` topics only while a client sends `R/<portal id>/keepalive`; the
keepalive lasts 60 s (dbus-flashmq README, *Keep-alive*). An empty payload also makes it
republish every topic. The automation sends one every 30 s and at start. This matters
twice: Venus otherwise publishes a value only when it changes, so `expire_after: 100`
on the sensors (three missed keepalives) would blank every slow value; and it
refills the topics after a Home Assistant or GX restart. `Venus link` follows
`N/<portal id>/heartbeat`, sent every 3 s while a keepalive is active.

Controls (select, number, time, switch) have no `expire_after`: they go unavailable when
the driver's service disappears from the GX, and show the last value if the GX just goes
quiet. Check `Venus link`.

Every write is a JSON integer (floats only for the hysteresis and charge current) on
`W/...` with `retain: false`. Never retain a write: the broker would replay it on every
reconnect.

## Broker

Home Assistant supports one MQTT broker. Either:

- Point Home Assistant's MQTT integration straight at the GX (port 1883). Simple, but
  then everything else using MQTT in Home Assistant must use the GX's broker too.
- Keep Home Assistant's own broker (Mosquitto) and bridge only these topics from the GX.
  Using the Mosquitto add-on, put this in a `.conf` file in its customisation folder
  (see the add-on's docs; with a standalone Mosquitto, in `conf.d`):

  ```
  connection venus-gx
  address GX_IP:1883
  bridge_protocol_version mqttv311
  cleansession true
  notifications false
  topic N/PORTAL_ID/alternator/40/# in 0
  topic N/PORTAL_ID/heartbeat in 0
  topic W/PORTAL_ID/alternator/40/# out 0
  topic R/PORTAL_ID/keepalive out 0
  ```

  `in` pulls from the GX, `out` pushes to it; nothing else crosses. Home Assistant
  then connects to its own broker as usual.

If the GX's network security setting requires it, its broker takes only encrypted
connections (port 8883) with a password: give Home Assistant those, or add the port,
`remote_username`, `remote_password` and the TLS options (`bridge_cafile` or
`bridge_capath`) to the bridge.

Plain MQTT on the GX has no authentication: anyone who can write to it can control charging.

## Notes

- Slots 1 to 5 here are slots 0 to 4 on D-Bus.
- Each write applies at once. Fill in a slot (start, duration, SOC) first and set its
  day last; set the day to Disabled before changing a slot that is in use.
- Start is a time of day (the driver stores seconds after midnight). Duration is hours
  in steps of 0.25, up to 24.
- Override timeout is in minutes here (seconds on D-Bus); set it before the override,
  0 = until changed. The override is lost when the driver restarts.
- Charge current limit: the driver refuses values above its `max_current_a`; the box
  allows up to 400 A.
- `Automatic` uses the internal schedule only after ESS has been absent for 60 s.
- Days: Disabled (-1), Sunday (0) to Saturday (6), Every day (7), Weekdays (8),
  Weekend (9), Monthly on the 1st (11).
