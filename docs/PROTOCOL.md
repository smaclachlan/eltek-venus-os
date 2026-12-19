# Eltek Flatpack2 CAN protocol reference

> Derived from the bench-verified notes in
> [ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome)
> (`docs/PROTOCOL.md` and `esphome/m5stack-eltek-shelf.yaml`), MIT licensed,
> Copyright the ngustas/eltek-flatpack2-esphome authors. Condensed and
> restructured for this project; the reference firmware's behaviour is
> recorded in "Notes from the reference controller" at the end.

Observed on **FLATPACK2 48/2000 HE** units (SW 2.00) with a Smartpack
WEB/SNMP controller. Firmware revision or model variant may change details:
verify against your own hardware (see `COMMISSIONING.md`).

## 1. Bus

- 125 kbit/s, **29-bit extended identifiers** (always EFF).
- The bus is referenced to the **PSU negative output rail**. Connect CAN
  only with a common ground reference or the transceiver is at risk.
- Rectifiers current-share autonomously by listening to each other's status
  broadcasts. No controller is required for sharing.

## 2. Identifier layout

    0x[CC][UU][FFFF]
      CC    device class 0x05 = rectifiers
      UU    unit id      0x01-0x3F, 0x00 = unaddressed, 0xFF = broadcast
      FFFF  function

`UU` sits in bits 16-23 (`can_id >> 16 & 0xFF`). Exception: the **login**
frame carries the unit id in the *function* field (`0x050048XX`, XX = id*4).
Per-unit addressing works in the `0x98xx 0x9Cxx 0x9FFC 0xACxx 0xBCxx 0xBFFC`
families. The `0x4004` setpoint is **broadcast only** (`0x05FF4004`).

## 3. Message grammar and encodings

    payload = [op][selector][00][data...]
    response op = request op + 3
    even op = read, odd op = write

Read ops seen: `08 18 20 28 50 60 C8`. Multi-frame string replies carry a
descending sequence counter with bit 7 set on the first chunk
(`86 05 04 03 02 01`).

**Encodings differ per quantity:**

| Quantity | Encoding |
|---|---|
| Status voltage | centivolts, little-endian |
| Status current | deci-amps, little-endian |
| Status AC input | volts, little-endian |
| Status temperatures | degC, 1 byte each |
| Setpoint current | deci-amps, LE |
| Setpoint voltages (measured, target, OVP) | centivolts, LE |
| Available max current (`9C00` sel 01) | deci-amps, LE |
| Write default voltage | centivolts, LE |
| Park voltage (`AC02`/`AC00`) | **deci-volts, big-endian** |
| Output voltage read (`9FFC` sel 01) | centivolts, big-endian (not used) |
| Warning/alarm field | 16-bit, LE, bytes 3-4 |

## 4. Controller to rectifier

### Login (per unit)
    ID 0x05004800 | (id << 2)     data = 6-byte serial + 00 00
Example: unit 1 -> `0x05004804`. The Smartpack sends `14 0B` in the last two
bytes; `00 00` also works.

### Set output (broadcast)
    ID 0x05FF4004   [I*10 LE16][Vmeas*100 LE16][Vtarget*100 LE16][OVP*100 LE16]
    OVP 0x170B = 58.99 V (Smartpack), 0x173E = 59.50 V

Example, 12.5 A, 53.50 V measured and target, OVP 59.50 V:
`7D 00 E6 14 E6 14 3E 17`.

- The current field is **per rectifier**: configured total / active units.
- `FF FF` = no limit (Smartpack sends it when limitation is off).
- Field 2 is the measured bus voltage, field 3 the target; sending the target
  in both works, and that is what the driver does.
- Upstream never sends 0 A or `FF FF`; behaviour at 0 is undocumented. The
  driver floors the per-unit current at **0.1 A** and expresses "no output" by
  parking.
- Per-unit `0x05<id>4004` is the ID rectifiers *transmit* status on; sending
  it is ignored.

### Park / release (per unit)
    park     0x05XXAC02   7B 04 00 <V*10 BE> 01 01
    ack      0x05XXAC00   33 05 00 <V*10 BE> 01 01   (from the rectifier, 3-33 ms later)
    release  0x05XXAC02   7B 04 00 00 00 01 01       (zero volts)

- `01 C8` = 45.6 V parks a unit (0.0 A, status `0x10`, front LEDs dark).
- **Keepalive**: repeat every ~4 s (reference controller: 3.5 s). The unit
  resumes by itself ~5 s after the last frame, so a dead controller cannot
  leave rectifiers parked.
- `AC00` is the rectifier's *response*; sending it is inert. A controller
  only sends `AC02`. Release is acknowledged with a zero-voltage `AC00`.
- The Smartpack releases with a broadcast (unit 0) release; the reference
  controller addresses the release to one unit so other parked units are
  undisturbed.
- Some units (the 2019 build) do not ack the park but still park. A missing
  ack is not a failure.
- A parked unit reports state `0x10`/`0x04` alternating at 0.0 A; use output
  current to detect parking.
- Park level is the unit's Rectifier_Standby_Voltage (45.6 V on the bench).
- Observed 2026-12-19 (bench, one unit, no load or battery on the output):
  - **Confirmed:** the driver holds a running unit parked for the whole 150 s
    capture. Parked output just bleeds down (45 V to 23 V at ~0.18 V/s: nothing
    loads it), the state stays "walk-in" (`0x10`), the Low Output Voltage alarm
    bit is set, and the unit never alarms, dumps its output or restarts.
  - **Confirmed:** a bare CLI loop (login + park every 3 s, floor setpoint every
    1 s, nothing else after discovery) cycles: ~62 s after the first park the
    unit goes to state "alarm" (`0x0C`), dumps its output to ~9 V, restarts ~15 s
    later at the 45.6 V park voltage, and repeats. The driver sends the same
    frames plus the 30 s enumeration prompt, capability, warning/alarm and
    identity reads.
  - **Hypothesis (unconfirmed):** the unit resets after ~60 s without the
    controller's periodic traffic, most likely the 30 s enumeration prompt
    and/or the reads. The setpoint broadcast is not the factor (an earlier note
    here said it was; that was wrong). The driver still sends it while parked as
    a harmless safety net: if a park lapses the unit regulates at the floor.
  - The CLI `park` and `release` now run the driver's own `ShelfManager`, so
    they send exactly the driver's frames.

### Write EEPROM default voltage
    ID 0x05009C00   29 15 00 <V*100 LE16>
Unit byte is 0: reaches every logged-in rectifier. Takes effect when the unit
next logs out; it is the voltage the rectifier reverts to when the controller
disappears. Example 48.00 V: `29 15 00 C0 12`. Flash wear: do not repeat in a
loop (the driver writes once per unit, at most 100 times per store). The lowest
value the driver or CLI writes is 43.7 V (upstream's `voltage_min`), not 43.5 V.

### Read EEPROM default voltage
    ID 0x05009C00   28 15 00
Response `2B 15 00 <LE16 centivolts>`. **Verified on a Flatpack2 HE unit**
(2026-12-18: wrote 48.0 V, read back 48.00 V). The driver sends it with
`[failsafe] readback = true` (the default), and the CLI for
`read-default-voltage` and `set-default-voltage --readback`.

### Read available max current (per unit)
    ID 0x05XX9C00   request 20 01 00  ->  response 23 01 00 <LE16 deci-amps>
`0x05XX9FFC` answers selector `01` the same way. The value is real-time and
input-limited (about 25.5 A at 117 VAC, 42.2 A at 240 VAC on the bench), so poll
it rather than trust the nameplate.

### Read identity (per unit)
    ID 0x05XXBC00   request 50 <sel> 00  ->  response 53 <sel> <seq> <data...>

| sel | Meaning | Encoding |
|---|---|---|
| `00` | Model | ASCII (`FLATPACK2 48/2000 HE`) |
| `04` | Eltek part number | ASCII (`241115.105`); older units do not answer |
| `08` | Serial number | ASCII/raw 6 bytes, chunked (served on `BC00` and `BFFC`) |
| `14` | Build year | uint16 LE (`E3 07` = 2019) |
| `18` | Build month | 1 byte |
| `1C` | Build day | 1 byte |

Strings are chunked: first frame has `seq` bit 7 set, then the counter
descends to 1 (`86 05 04 03 02 01`). No software-version field was found.
`08`/`0C` on newer units are not decoded.

### Read warnings / alarms (per unit)
    ID 0x05XXBFFC   request 08 04 00 (warnings) / 08 08 00 (alarms)
    response        0E <04|08> 00 <bits LE16>

### Enumeration prompt
    ID 0x0500BC02   6D 30 00
Every rectifier replies within ~12 ms with `0x05XX4400` carrying its serial,
**even while logged in**. Needed after a controller restart because
logged-in units no longer say hello.

## 5. Telemetry (rectifier to controller)

    ID 0x05XX40YY   [inlet degC][I*10 LE16][V*100 LE16][Vin LE16][outlet degC]
      YY = 04 normal | 08 warning | 0C alarm | 10 walk-in / not regulating

Example: 28 C inlet, 12.5 A, 53.50 V, 230 V in, 41 C outlet:
`1C 7D 00 E6 14 E6 00 29`.

- State `08` means at least one warning bit is set. Warning bit 7 (Current
  Limit) is routine when the controller deliberately limits current.
- Near-zero output (collapsing bus) can decode to ~652 V. **Clamp
  implausible voltages** or they inflate power figures.
- State `10` is "not regulating", also reported by parked units.

### Warning / alarm bit field (PowerSuite names)

    0 OVS Lockout        4 Lo Mains       8 Internal Voltage  12 Low Output Voltage
    1 Mod Fail Primary   5 Hi Temp        9 Module Fail       13 Sub Module Fail
    2 Mod Fail Secondary 6 Low Temp      10 Fan1 speed Low    14 Fan3 speed Low
    3 Hi Mains           7 Current Limit 11 Fan2 speed Low    15 (unused)

## 6. Discovery and login lifecycle

    0x0500XXXX   hello, data 1B|1C + 6-byte serial + 00     (unit logged out)
    0x05XX4400   login request, data = serial + 00 00       (~16 s while logged out)

- Hello prefix may be `1B` or `1C` (Smartpack-controlled units use `1C`).
- Login expires ~12.8-15 s after the last addressed frame. **Any addressed
  traffic, including the broadcast setpoint, refreshes it.**
- A controller that broadcasts right after a restart keeps logged-in units
  silent; send the enumeration prompt to learn their serials.
- The rectifier stores its assigned ID with its serial, so a reinserted unit
  gets the same ID.
- Walk-in ~5-6 s (short) or 60 s (long); release-to-full ~11 s.

## 7. Efficiency management (reference only, not implemented)

Smartpack behaviour: sheds below ~50% of installed capacity, target band
50-80% per running unit; redundant mode keeps ideal+1 running; shuffle time
rotates duty make-before-break (incoming unit released first, outgoing parked
after the overlap); an active current limitation inhibits the manager.

## Notes from the reference controller

Source: `esphome/m5stack-eltek-shelf.yaml` (YAML) unless stated; PROTOCOL.md
is the upstream document (UPD).

1. **Unit field position**: unit is bits 16-23 of the ID (`(can_id >> 16) & 0xFF`);
   queries are built as `0x05009C00 | (unit << 16)` etc. (YAML, status
   handler and capability poll).
2. **Login ID**: `0x05004800 | (id * 4)`, `id` 1..4 in the reference; payload is the
   8-byte staged serial (6 serial bytes + 2 zero) (YAML, login interval and
   register script).
3. **Hello**: matched with `can_id 0x05000000 mask 0x1FFF0000`, i.e. only
   class and unit=0 are checked; **the function bits (XXXX) are not used by
   the reference**, the serial comes from payload bytes 1..6 after a `1B`/`1C`
   prefix and length >= 8. UPD says XXXX "derives from serial" but gives no
   formula, and the YAML never decodes it. This project ignores XXXX too.
4. **Login request** `0x05XX4400`: payload bytes 0..5 are the serial; length >= 6
   (YAML). Mask `0x1F00FFFF`, so XX may be nonzero (an already-assigned id).
5. **Status**: matched `0x05004000 / 0x1F00FF00`, length must be 8, unit from
   bits 16-23, state = low byte. Yes: status is on `0x05XX40YY` with XX = the
   assigned id. Current = `x[2]<<8|x[1]` /10 and values >100 A are zeroed;
   voltage = `x[4]<<8|x[3]` /100 and values >100 V are zeroed; Vin =
   `x[6]<<8|x[5]`; `x[0]` inlet, `x[7]` outlet (YAML).
6. **Status rate**: the YAML comment says status arrives "about ten times a
   second" (~100 ms per unit). Online timeout is 3 s (`ONLINE_TIMEOUT_MS`).
   The simulator also sends status every 100 ms.
7. **Setpoint**: broadcast on `0x05FF4004` once per second by the 1 s
   allocator while at least one unit is active, with data
   `[I LE][V LE][V LE][OVP LE]` (target sent as both measured and target).
8. **Capability**: request `20 01 00` on `0x05XX9C00` every 30 s; response
   `23 01 00 lo hi`, accepted only for `x[0]==0x23 && x[1]==0x01`; values
   outside 1..60 A are ignored. The YAML only listens on `9C00`; accepting
   `9FFC` as well is from UPD. **The reference sends no 9FFC request in normal
   operation**; the `9FFC` forms in it are bench probes (`29 01 00 <V*100>`,
   comment "0x28/sel 1 reads output voltage"). The exact `9FFC` read bytes
   are therefore only partially documented: this project uses `9C00` for
   requests and accepts `9FFC` replies of the same `23 01 00` shape.
9. **Warnings/alarms**: request `08 04 00` / `08 08 00` on `0x05XXBFFC`; reply
   distinguished by `x[0]==0x0E`, `x[1]` 04 = warnings / 08 = alarms, bits =
   `x[3] | x[4]<<8`. Request and response share the ID. Queried at most every
   5 s per unit while state is 08/0C; bits cleared when state is 04 (YAML).
10. **Serial read**: `53 08 seq data...` on `0xBC00` or `0xBFFC`; the YAML
    appends data bytes per unit into an 8-byte buffer, resetting on bit 7, and
    finishes when `(seq & 0x7F) == 1`. Selector 08 = serial. It never reads
    selector 00/04 itself (UPD does).
11. **Login refresh**: every 5 s, only for slots still active; the YAML
    stops refreshing a unit silent for 12 s (`login_grace_ms`) so its login
    can lapse (YAML); this driver gives up after 60 s. It also says login expires after "roughly 12.8 seconds".
12. **Enumeration prompt**: `0x0500BC02 6D 30 00` three times at boot (4 s
    after start, 1.5 s apart) then every 30 s (YAML).
13. **Park**: `0x0500AC02 | unit<<16`, data `7B 04 00 hi lo 01 01` with
    `p10 = round(V*10)`; keepalive every 3.5 s; release is the same frame with
    zero volts, per unit (YAML).
14. **EEPROM default write**: `0x05009C00` (unit byte 0), `29 15 00 lo hi`,
    after refreshing every login first; the YAML comments that this is "only
    honoured on the unit-byte-zero form" (YAML).
15. **Adoption**: logged-in units that never hello are adopted by address from
    status frames after a 20 s holdoff; this project instead uses the
    enumeration prompt to learn serials (design choice).
