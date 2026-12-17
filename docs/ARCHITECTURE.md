# dbus-eltek-flatpack2: architecture and specification

A Venus OS (Victron GX) driver that controls a shelf of Eltek Flatpack2
rectifiers over CAN. It publishes the shelf as a DVCC-managed
`com.victronenergy.alternator` service, so the battery BMS's charge
voltage and current limits (CVL/CCL) steer the rectifiers automatically.

**Origin:** this driver is a Python port, for Venus OS, of the protocol
work and controller behaviour (discovery, login, setpoint, parking) in
[ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome)
(ESP32/ESPHome, MIT). See `NOTICE` and the README acknowledgements.

This document is the contract for the implementation. Change it here first
if a design decision changes.

Protocol reference: `docs/PROTOCOL.md` (ported from
[ngustas/eltek-flatpack2-esphome](https://github.com/ngustas/eltek-flatpack2-esphome),
MIT, with attribution).

---

## 1. Decisions (agreed with the owner)

| # | Decision |
|---|----------|
| D1 | Publish as `com.victronenergy.alternator.<id>`. DVCC writes `/Link/ChargeVoltage` and `/Link/ChargeCurrent`, and divides the CCL between controllable chargers. |
| D2 | CAN interface is **switchable**. v1 targets the Cerbo GX's spare VE.Can port (its GX profile set to *Disabled*, the driver sets 125 kbit/s itself). An external gs_usb/slcan adapter must work by config change only. |
| D3 | Fail-safe: the driver writes a **safe EEPROM default voltage** to the rectifiers. That is the voltage they revert to (at full current) when the controller stops. |
| D4 | v1 = discovery, login, telemetry, DVCC setpoints, alarms, simulator. **Phase 2** = efficiency parking and duty rotation. Design so parking slots in without restructuring. |
| D5 | Python 3, `velib_python`, GLib mainloop, daemontools service, code in `/data`. Stdlib `socket.AF_CAN` only; no python-can. Target **Python 3.8+ syntax** (no `match`, no runtime `X | Y` unions, no `dataclass(slots=)`). |

---

## 2. Repository layout

```
dbus-eltek-flatpack2/            # what gets installed to /data/etc/dbus-eltek-flatpack2
  dbus-eltek-flatpack2.py        # entry point (thin: parse args, build objects, run mainloop)
  flatpack2/
    __init__.py
    protocol.py                  # pure codec: no IO, no time, no globals
    transport.py                 # CAN transports + link configuration + interface resolution
    shelf.py                     # ShelfManager: unit registry + login/poll state machine (pure, clock injected)
    control.py                   # ControlPolicy: DVCC/standalone/fallback -> (voltage, current)
    dbusservice.py               # velib_python glue: service paths, localsettings
    config.py                    # config.ini loading + validation
    simulator.py                 # Flatpack2 shelf simulator (in-process and on a socket)
  config.default.ini
  service/run
  service/log/run
  install.sh  uninstall.sh  restart.sh
  tools/flatpack2-cli.py         # commissioning/diagnostics: scan, info, sniff, set-default-voltage
ext/velib_python/                # git submodule (dev/tests only; on device use the system copy)
tests/                           # pytest; must pass with no CAN hardware and no D-Bus
docs/ARCHITECTURE.md  docs/PROTOCOL.md  docs/INSTALL.md  docs/COMMISSIONING.md
.github/workflows/ci.yml
```

Dependency direction: `protocol` <- `shelf`, `simulator` ; `shelf` + `control` <- `dbusservice` <- entry point.
`transport` depends only on `protocol.Frame`. **Nothing below `dbusservice` imports dbus, gi or velib.**

---

## 3. Module contracts

### 3.1 `protocol.py` (pure)

```python
@dataclass(frozen=True)
class Frame:
    can_id: int        # 29-bit
    data: bytes        # 0..8 bytes
    # always extended (EFF)
```

All IDs and payloads are as in PROTOCOL.md. Scaling: voltage centivolts
(int), current deci-amps (int), temperatures in °C. Expose engineering units
(float V/A) only on decoded dataclasses.

Encoders (return `Frame`):
- `login(unit_id: int, serial: bytes) -> Frame`: ID `0x05004800 | (unit_id << 2)`, data = serial(6) + `00 00`.
- `setpoint(current_a: Optional[float], measured_v: float, target_v: float, ovp_v: float) -> Frame`: ID `0x05FF4004`, all fields LE16. `current_a=None` means `FF FF`. Clamp and validate: raise `ValueError` on out-of-range input (voltage 0..65.535; current 0..6553.4).
- `enumeration_prompt() -> Frame`: `0x0500BC02`, `6D 30 00`.
- `read_capability(unit_id) -> Frame`: `0x05XX9C00`, `20 01 00`.
- `read_identity(unit_id, selector) -> Frame`: `0x05XXBC00`, `50 <sel> 00`.
- `read_warnings(unit_id) / read_alarms(unit_id) -> Frame`: `0x05XXBFFC`, `08 04 00` / `08 08 00`.
- `write_default_voltage(voltage_v) -> Frame`: `0x05009C00`, `29 15 00 <V*100 LE16>`. Range-check: 43.7..57.6 V.
- Phase 2 (implement now, unused in v1): `park(unit_id, voltage_v)` and `release(unit_id)` (`0x05XXAC02`).

Decoder: `decode(frame) -> Optional[Message]` returns one of these frozen dataclasses, or `None` for frames outside class 0x05 or unrecognised:
- `Hello(serial: bytes, prefix: int)` for `1B`/`1C` on `0x0500XXXX`.
- `LoginRequest(unit_id: int, serial: bytes)` on `0x05XX4400` (also the enumeration reply).
- `Status(unit_id, state: int, intake_c, current_a, voltage_v, input_vac, exhaust_c)` on `0x05XX40YY`, with YY in {04,08,0C,10}. **Plausibility clamp**: voltage outside 0..70 V gets `voltage_v=None`; never raise.
- `Capability(unit_id, max_current_a)`: responses `23 01 00 <LE16>` from 9C00 or 9FFC.
- `IdentityChunk(unit_id, selector, seq, payload)`. Also provide `IdentityAssembler` to reassemble the multi-frame ASCII strings (seq descends, bit7 set on first chunk).
- `AlarmBits(unit_id, kind: 'warning'|'alarm', bits: int)`.
- `ParkAck(unit_id, voltage_v)` on `AC00`.

Also: `ALARM_BIT_NAMES: Dict[int,str]` and `describe_bits(bits) -> List[str]`, plus `STATE_NORMAL=0x04, STATE_WARNING=0x08, STATE_ALARM=0x0C, STATE_WALKIN=0x10`.

Where PROTOCOL.md is ambiguous, read the ESPHome YAML
(`esphome/m5stack-eltek-shelf.yaml` upstream) and note the source of the
behaviour in a code comment. Examples: which 9FFC op/selector, which ID bits encode the hello's XXXX.

### 3.2 `transport.py`

```python
class CanTransport(Protocol):           # abstract base
    def open(self) -> None
    def close(self) -> None
    def fileno(self) -> int              # for GLib.io_add_watch
    def send(self, frame: Frame) -> bool # False on ENOBUFS/EAGAIN (logged, rate-limited)
    def recv_all(self) -> List[Frame]    # non-blocking drain
```

Implementations:
- `SocketCanTransport(ifname, bitrate=None, configure_link=False, restart_ms=100)`: raw `AF_CAN`/`CAN_RAW`, non-blocking. Kernel filter on class 0x05 (`can_id 0x05000000 / mask 0x1F000000 | CAN_EFF_FLAG`). Enable error frames and log bus-off. If `configure_link`, call `LinkConfigurator` before binding.
- `LinkConfigurator(force_reconfigure=False).configure(ifname, bitrate, restart_ms)`: **refuses** (`LinkRefused`, a `TransportError`) if the interface is currently UP at a different known bitrate, unless `force_reconfigure` (`[can] force_reconfigure`). That is probably another bus, such as the BMS-Can port. It logs what it found and touches nothing; `ensure()` records the refusal (`is_refused()`) and `SocketCanSupervisor.recover()` then does not open the interface. A link that is down, or already at the bitrate, is not refused. Otherwise it runs `ip link set <if> down`, then `ip link set <if> type can bitrate N restart-ms M`, then `ip link set <if> up`. **It is idempotent**: read `/sys/class/net/<if>/...` or `ip -details link show` first, and skip if the bitrate already matches and the link is up. Command runner is injectable for tests.
- `resolve_interface(spec: str) -> str`: `spec` is either a literal name (`can0`, `can1`, `vcan0`) or a selector `driver:gs_usb` / `driver:slcan` that matches `/sys/class/net/*/device/driver` (symlink basename). Must raise a clear error if zero or more than one match. The sysfs root is injectable for tests.
- `LoopbackPair()`: in-memory pair of transports (driver end and simulator end) for tests. `fileno()` may be a `socket.socketpair` so GLib can watch it.

**Venus specifics (onboard VE.Can, D2):** the GX GUI/venus-platform owns the
bitrate of ports with an active profile. The port's profile must be set to
**Disabled** in *Settings -> Services -> VE.Can port*. The driver then
configures 125 kbit/s itself. If the link later goes down or the bitrate
changes under us, log it, reconfigure (rate-limited to once per 30 s), and
carry on. `LinkConfigurator.ensure()` is rate-limited as a whole (30 s); the mainloop additionally checks `is_link_up()` (cheap sysfs read) every tick and catches `TransportError` from send/recv (ENETDOWN) to trigger `ensure()` + reopen. This is a **hardware verification item**: see section 8.

### 3.3 `shelf.py` (pure state machine, clock injected)

```python
class ShelfManager:
    def __init__(self, cfg: ShelfConfig, id_store: IdStore)
    def on_frame(self, frame: Frame, now: float) -> List[Frame]   # replies to send immediately (e.g. login)
    def tick(self, now: float) -> List[Frame]                     # periodic work
    def set_output(self, voltage_v: float, total_current_a: Optional[float]) -> None
    @property units -> Dict[bytes, Unit]      # keyed by serial
    def snapshot(self, now: float) -> ShelfSnapshot  # immutable aggregate; staleness evaluated at `now`
```

Behaviour (timings from PROTOCOL.md section 8; all in `ShelfConfig`, defaults below):
- **Discovery**: on `Hello` or `LoginRequest`, register the unit (serial). Assign `unit_id` via `IdStore`. Respect a unit's existing ID if it arrives on `0x05XX4400` with XX != 0; otherwise allocate the lowest free 1..0x3F. Persist the serial->id map (JSON file, atomic write; path configurable, default `/data/etc/dbus-eltek-flatpack2/units.json`).
- **Login**: send `login()` for every known unit on discovery and every `login_refresh_s=5`. Expiry on the rectifier side is ~12.8 s (YAML) to ~15 s (PROTOCOL.md); 5 s refresh gives margin for both.
- **Enumeration prompt**: at startup, then every `enum_interval_s=30`.
- **Setpoint broadcast** every `setpoint_interval_s=1.0` once at least one unit is logged in. measured_v = median of fresh units' voltages (fallback: target). Current field = `total_current / n_carrying_units` (D4: all units carry in v1), capped at each unit's last known capability. `None` = no limit (`FF FF`) only if config allows it; the default sends the configured max.
- **Polling**: capability every `capability_interval_s=30` per unit. Identity once per unit (model, part number, build date). Warnings/alarms when status state is 08/0C, and every `alarm_poll_s=30` otherwise.
- **Staleness**: a unit with no `Status` for `stale_s=3` (reference YAML online timeout) is `online=False`. Remove it from the active count, but keep it in the registry.
- **Default-voltage (D3)** (superseded by section 9, which is the contract): if `cfg.default_voltage_v` is set, send `write_default_voltage()` once per process lifetime after the first unit logs in, and again when a new serial is discovered. EEPROM wear note in the code. Never send it if the value is outside 43.7..57.6 V or above `cfg.max_voltage_v`.
- Snapshot aggregates: total current, bus voltage (median), total power, AC input V (mean), max temperatures, worst state, OR of alarm/warning bits, online count, total available capability.
- **Phase-2 hook**: `Unit.parked: bool` (always False in v1), and the carrying-unit set is computed by one method `_carrying_units()` that phase 2 overrides.

### 3.4 `control.py` (pure)

```python
class ControlPolicy:
    def __init__(self, limits: Limits)
    def update_link(self, charge_voltage: Optional[float], charge_current: Optional[float], now: float)
    def decide(self, now: float, mode_on: bool, user_current_limit: float) -> Decision
# Decision(voltage_v, current_a, source: 'dvcc'|'standalone'|'fallback'|'off', state: int)
```

Rules, in priority order:
1. `mode_on=False` -> voltage = `limits.off_voltage_v` (default 43.7 V, below any LFP/Li bank's resting voltage, so the rectifier sources ~0 A), current = minimum. source `off`, state 0. (Phase 2 replaces this with parking.)
2. A DVCC write was seen within `link_timeout_s` (default 90 s; Victron requires ChargeCurrent rewritten at least every 60 s): voltage = `min(link_voltage, max_voltage_v)`, current = `min(link_current, user_current_limit, max_current_a)`. source `dvcc`, state 252 (External control).
3. DVCC has *never* written since start and `limits.standalone_allowed`: use configured `standalone_voltage_v` / `standalone_current_a`. source `standalone`, state 3 (Bulk).
4. DVCC has never written and we are within `startup_grace_s` (default 60 s) of the first `decide()`: fallback values, source `startup`, state 3, **no** error. This avoids a spurious fault on every boot.
5. Otherwise (link went stale, or never arrived after the grace period): `fallback_voltage_v` / `fallback_current_a`. source `fallback`, state 2 (Fault) with an error code.
- **Invariants (must have tests)**: the output voltage is never above `max_voltage_v`, never below 43.7; current is never above `max_current_a`; NaN/None inputs never propagate.
- Partial DVCC writes: keep the last valid value of each component; a component never written uses the fallback value. Invalid (NaN/inf/None) writes do not refresh the link timestamp.
- Defaults: `max_voltage_v=53.5`, `ovp_voltage_v=55.5` (must be >= max+1.0, else config error), `fallback_voltage_v=52.0`, `fallback_current_a=10`, `standalone_allowed=False`.

### 3.5 `dbusservice.py`

Service: `com.victronenergy.alternator.eltek_<ifname>` (e.g. `eltek_can1`), registered with `register=False` and then `.register()` after all paths are added.

Mandatory/generic paths: `/Mgmt/ProcessName`, `/Mgmt/ProcessVersion`, `/Mgmt/Connection` (`"CAN <ifname> 125k"`), `/DeviceInstance`, `/ProductId` (0xB091, Victron's generic alternator id; see section 9), `/ProductName` "Eltek Flatpack2 shelf", `/CustomName` (writable, persisted), `/FirmwareVersion`, `/Serial` (first unit's serial or a shelf id), `/Connected` (1 if >=1 unit online).

Alternator paths: `/Dc/0/Voltage`, `/Dc/0/Current`, `/Dc/0/Power`, `/Dc/0/Temperature` (max exhaust temp), `/State`, `/ErrorCode`, `/Mode` (writable 1/4, persisted), `/Link/NetworkMode` (writable), `/Link/ChargeVoltage` (writable), `/Link/ChargeCurrent` (writable), `/Link/NetworkStatus`, `/Settings/ChargeCurrentLimit` (writable, persisted; default = configured max), `/Settings/BmsPresent`, `/Settings/DeviceFunction` = 0, `/Settings/OutputBattery` = 0, `/Alarms/LowVoltage`, `/Alarms/HighVoltage`, `/Alarms/HighTemperature` (0/1/2), `/History/EnergyOut` (kWh, integrated, persisted every 15 min).

Writes to `/Link/*` are accepted via the `onchangecallback` and forwarded to `ControlPolicy.update_link` with a timestamp. *Every* write refreshes the timestamp, even if the value is unchanged. velib's `SetValue` skips the callback when the value is equal, so these two paths use an item class whose `is_equal` is always False (DVCC keepalive rewrites must reach the policy).

Custom diagnostic paths (not shown by GUI; useful via dbus-spy/MQTT/Node-RED): `/Units/Count`, `/Units/<n>/Serial`, `/Units/<n>/Id`, `/Units/<n>/Online`, `/Units/<n>/Voltage`, `/Units/<n>/Current`, `/Units/<n>/AcVoltage`, `/Units/<n>/TempIntake`, `/Units/<n>/TempExhaust`, `/Units/<n>/State`, `/Units/<n>/Warnings`, `/Units/<n>/Alarms`, `/Units/<n>/AlarmText`, `/Units/<n>/MaxCurrent`, `/Units/<n>/Model`, `/Units/<n>/PartNumber`. Use slots 0..N-1 sized to `max_units` (config, default 4), pre-created. `max_units` limits only the diagnostic slots: every unit is controlled; units without a slot are counted in `/Units/NotShown`.
`/Control/Source` (dvcc/standalone/fallback/off), `/Control/TargetVoltage`, `/Control/TargetCurrent`.

Settings (localsettings via `SettingsDevice`), under `/Settings/Devices/eltek_flatpack2_<ifname>/`: `ClassAndVrmInstance` (default `alternator:40`, using the standard Venus instance mechanism), `CustomName`, `Mode`, `ChargeCurrentLimit`, `EnergyOut`.

Static config (needs a restart) lives in `config.ini`: interface, bitrate, configure_link, max_units, voltage/current limits, default_voltage, timings.

Mapping from ShelfSnapshot+Decision to the path dict must be a **pure function** (`build_paths(snapshot, decision, cfg) -> Dict[str, Any]`) with unit tests. The velib class only applies the dict.

### 3.6 Entry point / mainloop

- Locate velib: try `/opt/victronenergy/dbus-systemcalc-py/ext/velib_python`, then the repo's `ext/velib_python`.
- `GLib.io_add_watch(transport.fileno(), IN, ...)`: drain `recv_all`, feed `shelf.on_frame`, send replies.
- `GLib.timeout_add(100, tick)`: `shelf.tick(now)`, `policy.decide(now)`, `shelf.set_output(...)`, update D-Bus at 1 Hz.
- Use `time.monotonic()`. Callbacks wrapped with velib `exit_on_error`: crash the process on unexpected exceptions and let daemontools restart it.
- If no unit is seen for 60 s after start, keep running (`/Connected=0`); don't exit-loop.
- `[can] interface` has **no default** (the wrong port on a Cerbo can be the BMS-Can port). An empty value raises `InterfaceNotSetError`; the entry script logs it and sleeps 60 s before exiting, so daemontools does not restart-loop. Other `ConfigError`s and an unresolvable interface do the same. `--interface` and `--simulate` do not need the config value.
- CLI args: `--config`, `--interface` override, `--simulate N` (runs an in-process simulator on a LoopbackPair: dev mode without hardware), `--debug`.

### 3.7 Packaging

- Installed to `/data/etc/dbus-eltek-flatpack2/`. `config.ini` is an overlay on `config.default.ini`; `install.sh` creates a commented stub (never a full copy, so updated defaults still apply). `install.sh` creates `service/down` (daemontools: do not auto-start) when no `[can] interface` is set, and removes it when one is, so a fresh install never starts against an unchosen port; start with `svc -u`. It symlinks `service/` to `/service/dbus-eltek-flatpack2` and adds an idempotent line to `/data/rc.local` that re-runs the symlink step after firmware updates. It chmods scripts. `uninstall.sh` reverses this. `restart.sh` uses `svc -t`.
- `service/run`: `exec 2>&1; exec python3 /data/etc/dbus-eltek-flatpack2/dbus-eltek-flatpack2.py`.
- `service/log/run`: `exec multilog t s25000 n4 /var/log/dbus-eltek-flatpack2`.
- Layout must also work as a kwindrem SetupHelper package later (phase 2): keep install logic in `install.sh`.

### 3.8 `tools/flatpack2-cli.py`

`scan` (listen + enumeration prompt, print units), `info <serial|id>` (identity, capability, alarms), `sniff` (decoded live view), `set-default-voltage <V> --yes-i-understand` (refuses without the flag, refuses out of range). Phase 2 validation: `park <id|serial|all> [--seconds N]` (keepalives for N s, default 30, prints acks and current, then releases), `release <id|serial|all>`, `read-default-voltage` (EXPERIMENTAL; prints the replies or `no reply: readback not supported by this firmware`). It refuses to transmit while the driver service is up (`svstat` shows `: up`), unless `--force` is given; listen-only `sniff` is allowed. Before `info`/`set-default-voltage` it logs units in using their reported IDs (lowest free ID for units without one), since logged-out units cannot be addressed.

---

## 4. Safety invariants (review checklist)

1. No commanded voltage above `max_voltage_v`, ever, from any source, including the EEPROM default.
2. `ovp_voltage_v >= max_voltage_v + 1.0`: config validation fails at start otherwise.
3. DVCC link stale -> fallback limits, visible on D-Bus (`/State`=2, `/ErrorCode`, `/Control/Source`).
4. Implausible telemetry is clamped/ignored, never turned into control input.
5. Process crash -> rectifiers drop to the EEPROM default voltage (D3). That is why the default voltage is written.
6. Never transmit anything other than the frames listed in protocol.py (no probing in normal operation).

## 5. Testing

- `pytest` with no hardware: codec round-trips and golden frames from PROTOCOL.md examples; shelf state machine with an injected clock; control-policy invariants (use `hypothesis` if available, otherwise table tests); `build_paths`; end-to-end `ShelfManager` <-> `simulator` over `LoopbackPair` (3 units: discovery, login, setpoint following, a unit dropping out, alarms, current sharing).
- Optional `vcan` integration test (skipped unless `vcan0` exists). CI loads `vcan` on the GitHub runner.
- CI matrix: Python 3.8 and 3.12; ruff for linting.

## 6. Simulator (`simulator.py`)

`SimulatedRectifier(serial, model='FLATPACK2 48/2000 HE', max_current_a=41.7)`:
emits hello when logged out, login request every ~16 s; accepts login (stores
ID); status every 100 ms (reference YAML: ~10 Hz per unit) with a simple
model: output voltage tracks the setpoint when logged in, else the EEPROM
default; current from a `LoadModel` (a constant-voltage battery with internal
resistance, shared between units); login expires 15 s after the last addressed
frame; answers capability/identity/alarm reads and the enumeration prompt;
fault injection (`set_alarm_bits`, `go_silent`). `SimulatedShelf` hosts N units
on one transport. It can also run standalone on a socketcan interface
(`python -m flatpack2.simulator vcan0 --units 3`).

## 7. Phase 2: charge window and off-state

Owner's use case: one Flatpack2 per bank (more later), charging only inside a
daily tariff window, and **off outside it without an AC isolator**.

### 7.1 Decisions

| # | Decision |
|---|----------|
| P1 | The window comes from the **ESS scheduled-charge slots**. **External control overrides** them (Home Assistant / Node-RED via D-Bus or MQTT). |
| P2 | Off = **park** every unit. The EEPROM default voltage is **not** used as a per-window switch (rated EEPROM endurance is ~10k cycles and the implementation is unknown, so no recurring writes). Instead the owner chooses one **comms-failure fail-safe** (7.3a), written once. |
| P3 | One shelf = one bank = one CAN bus. Multi-bank grouping on a single bus is out of scope. |
| P4 | The multi-unit efficiency manager is deferred (phase 3), but per-unit parking and the `_carrying_units()` hook are built now. |
| P5 | gui-v2 device page (Venus >= 3.70; the owner runs 3.86) is last and non-critical. |

### 7.2 Effective on/off (`window.py`, pure)

```
WindowController.evaluate(now: datetime) -> WindowState   # wall clock only; no monotonic dependency
WindowState(open, reason, next_change, override_mode, override_expires, override_reverted)
```
Precedence, highest first:
1. `/Mode` = 4 (Off): off, reason `mode_off`. This is the user's master switch, as in v1.
2. External override (`/Control/Override`): 1 = force on, 2 = force off, 0 = auto. An optional TTL (`/Control/OverrideTimeout`, seconds, 0 = no expiry) reverts to auto when it lapses, so a dead automation can't hold a state forever. The override and its expiry (wall-clock) are persisted in localsettings across restarts.
3. Auto: the ESS schedule. The **window is time-based**, evaluated by the driver from `/Settings/CGwacs/BatteryLife/Schedule/Charge/{0..4}/{Day,Start,Duration}` with Victron's day encoding (negative = disabled; 0-6 Sun..Sat; 7 every day; 8 weekdays; 9 weekend), local time, and windows that cross midnight (start + duration > 24 h). It does **not** use `/Control/ScheduledCharge` (that flag is 0 whenever ESS isn't in control, e.g. no ESS assistant, no SoC or Dynamic ESS, so it is not a reliable "target reached" signal). The SoC-target park was removed (review finding); DVCC and the BMS taper charging near full.
   - **Schedule unavailable** (localsettings missing or restarting, any slot value unreadable): park immediately, reason `schedule_unavailable`. Never fall back to "no schedule".
   - **No enabled slots**: `no_schedule_policy` = `off` (**default**: park, reason `no_schedule`) | `on`.
   - Both are overridable: an external override (`/Control/Override`, also writable over MQTT via Venus's dbus-mqtt bridge as `W/<portal-id>/alternator/<instance>/Control/Override`) beats the schedule.
   - Slot values follow Victron's `schedule.py`: `Start` is taken modulo 24 h; monthly days (10, 11) are unsupported and log a warning (treated as disabled).

### 7.3 Parking (`shelf.py`)

- `ShelfManager.set_parked(all_units: bool)` parks or releases every unit. Per unit: `park(id, park_voltage_v=45.6)` every `park_keepalive_s=3.5`, release with `release(id)` (repeat 3x, 1 s apart; release is idempotent). A unit counts as parked if it acks (`ParkAck`) **or** reports ~0 A with state 0x10/0x04 alternating. Some units don't ack (PROTOCOL.md), so a missing ack is not a failure. While parked, no setpoint current is allocated to that unit (`_carrying_units()` excludes it). The setpoint broadcast continues (it keeps logins alive), at `off_voltage_v` (43.7 V) as belt and braces.
- Mode Off, override-off, schedule-closed, `schedule_unavailable`, `no_schedule` and `clock_invalid` all just park. **No EEPROM write is ever tied to the window.** Parking and the fail-safe write are independent: no ordering between them.
- Parking is not latched: if the driver stops, a parked unit resumes ~5 s after the last keepalive, at its EEPROM default (the fail-safe below).

### 7.3a Comms-failure fail-safe (EEPROM default voltage)

The EEPROM default is what a rectifier outputs (at full current) whenever no controller is logging it in: driver stopped or crashed, CAN fault, GX rebooting. The owner chooses, in `config.ini`:

```
[failsafe]
mode = off            ; off | charge
charge_voltage = 52.0 ; used when mode = charge
```

- `off` (**default**): EEPROM default = 43.7 V, the lowest the driver writes (upstream's `voltage_min`). That is below any LFP/Li bank's resting voltage, so the unit delivers ~0 A. Never charges without the driver, so no expensive charging, and parking failures are covered too. Trade-off: no Flatpack charging at all until the driver is back.
- `charge`: EEPROM default = `charge_voltage` (43.7..`max_voltage_v`). The system keeps charging at a safe voltage without the driver, at any time of day (tariff windows are not enforced).
- Written automatically by the simple per-unit scheme in section 9 (read back first when `[failsafe] readback = true`, else the store record decides; one persisted lifetime cap, `eeprom_lifetime_cap`, default **100**, over which the driver refuses further writes and raises `/Control/EepromBudgetExceeded`; the CLI can still write, deliberately). **Superseded by section 9**: the daily budget, per-unit minimum interval and clock gate of earlier drafts no longer exist. In practice: commissioning, a config change, a replaced unit.
- Legacy `[shelf] default_voltage = X` maps to `mode = charge, charge_voltage = X` (deprecation warning); empty maps to "driver never writes EEPROM".
- `/Control/FailsafeMode` (0 off, 1 charge) and `/Control/FailsafeVoltage` are published read-only.

### 7.4 Control and D-Bus changes

- `ControlPolicy.decide(..., window: Optional[WindowState])`: closed gives a decision with source = the window reason (`mode_off`, `override_off`, `schedule_closed`, `schedule_unavailable`, `no_schedule`, `clock_invalid`), state 0, current 0, voltage `off_voltage_v` and `park=True`. `Decision` gains `park`.
- **Clock sanity**: the schedule needs Venus local time. If the wall clock is implausible (year < 2025, e.g. after a boot without NTP or RTC), the driver treats the window as closed with reason `clock_invalid` (park); overrides and `/Mode` Off still apply, and `no_schedule` (which needs no clock) is not affected. The driver re-evaluates every tick, so override expiry and clock recovery take effect within 100 ms.
- **EEPROM guard tripped**: the write is skipped and `/Control/EepromBudgetExceeded` = 1; nothing else changes (parking and control are independent of EEPROM writes).
- New D-Bus paths: `/Control/Override` (w), `/Control/OverrideTimeout` (w), `/Control/OverrideExpires` (unix ts or null), `/Control/WindowOpen`, `/Control/WindowReason`, `/Control/NextChange` (unix ts), `/Control/EepromWrites`, `/Control/EepromBudgetExceeded`, `/Control/FailsafeMode`, `/Control/FailsafeVoltage`, `/Units/<n>/Parked`, `/Units/<n>/ParkConfirmed`.
- The driver reads the ESS schedule settings via velib `DBusMonitor` (or `SettingsDevice` read-only). Wall clock comes from `datetime.now()` (Venus local time); everything else stays monotonic.

### 7.5 Hardware verification additions

Park/release on the real unit (ack or not, LEDs dark, 0 A); fail-safe observed by stopping the service (unit settles at the configured fail-safe voltage within ~15 s, or ~5 s after the last park keepalive); whether `0x28 0x15` reads the default back (grammar suggests read = write op - 1; CLI `read-default-voltage`, experimental).

### 7.6 Later (phase 3)

Efficiency manager (50/80% band, N+1, make-before-break rotation); SetupHelper / `/data/apps` packaging; multi-bank grouping.

## 8. Hardware verification items (owner, on the Cerbo)

1. With the VE.Can port profile *Disabled*, does `ip link set canX type can bitrate 125000` persist, or does venus-platform reset it? Which `canX` is the VE.Can port (`/etc/venus/canbus_ports`)?
2. Does the GX's VE.Can transceiver tolerate the Flatpack's CAN reference (PSU negative = battery negative, shared with the GX)?
3. Does DVCC's CCL distribution behave with the Quattro + MPPTs + alternator service together? Check with `dbus-spy` that `/Link/ChargeCurrent` is written.
4. Confirm `/Units/*` telemetry against PowerSuite / the front panel.


## 9. Review findings (December 2026): rules adopted

Independent reviews of `main` found the issues below; these rules supersede anything above that conflicts.

**Frames on the bus (match upstream ngustas/eltek-flatpack2-esphome, bench-verified there)**
- Setpoint field 2 (measured voltage) carries the **target** voltage, as upstream does. Never the units' own output.
- The encoded per-unit current is floored at **0.1 A** (upstream never sends 0 A or `FF FF`; behaviour at 0 is undocumented).
- **Zero current means park**: a decision whose total current is <= `park_below_a` (0.5 A) for `park_hold_s` (10 s) parks the shelf (reason `zero_current`); it is released once the decision is >= `release_above_a` (1.0 A). Hysteresis prevents flapping. Startup grace and fallback default to **0 A** (so they park until DVCC provides a limit); configurable.
- Lowest commanded/written voltage is **43.7 V** (upstream's `voltage_min`), not 43.5 V, until a bench test verifies 43.5 V. Applies to `off_voltage_v`, the `off` fail-safe and protocol range checks.
- Enumeration at boot: wait 4 s, then 3 prompts 1.5 s apart, then every 30 s (upstream).
- Unit IDs: assign from **our own persisted map**, then the first free ID; never trust the ID a unit reports. A departed unit's ID is not reused for 30 s (`address_reuse_s`).
- Current divisor counts logged-in, unparked units (not just "online"), so a brief status gap cannot raise the per-unit share above the total.

**Automatic fail-safe EEPROM write (owner decision: automatic, kept simple)**

The aim is only that each rectifier holds the configured fail-safe value, with no needless writes. Per unit:
1. **Read back first** (when `[failsafe] readback = true`): request the unit's current EEPROM default. If it already equals the desired value (within 0.05 V), record it in the store and do **not** write. If the unit doesn't answer within 2 s, treat read-back as unavailable for that unit and use step 2.
2. **Otherwise use the store**: write only if the store has no record for this serial, or its recorded value differs from the desired value.
3. **Preconditions for a write**: the unit has sent a status frame after its latest login, and has been logged in for >= 10 s (3 refreshes). The write is recorded only after `transport.send()` returned True.
4. **Confirm**: with read-back on, read again after the write (allow ~15 s, since the new default takes effect at logout but the stored value should read back immediately); on a mismatch retry, at most 2 further writes per unit per process, then stop and flag `/Control/FailsafeVerified` = 0.
5. **One wear guard**: a persisted lifetime cap (`eeprom_lifetime_cap`, default 100, mirrored to localsettings, effective count = max of both). Over the cap the driver stops writing and raises `/Control/EepromBudgetExceeded`.

Removed (owner decision, simplicity): the wall-clock validity gate, the daily budget, the per-unit minimum interval, and the persisted write timestamps. Read-back-before-write makes restarts and crash loops write-free; the lifetime cap bounds everything else. The store's health rules stay (unreadable or unsaveable store means no writes), since the store holds the lifetime count.

`[failsafe] readback` defaults to **false** until the experimental read frame has been bench-verified with `flatpack2-cli.py read-default-voltage`; then set it to true. `/Control/FailsafeVerified`: 1 = all units read back OK, 0 = a mismatch after retries, None = not verified (read-back off or unanswered).

The wall clock is still used only by the charge window (year check, section 7.4). The store file format is version 5; files from versions 2-4 load, their timestamps are ignored and their write count seeds the lifetime counter.

**Robustness**
- `publish()` and D-Bus/ESS callbacks are isolated (try/except + rate-limited log); only control-core errors may end the process.
- `ip` invocations never block the mainloop for more than 2 s each (short timeouts; link recovery runs in a worker thread and hands the result back via `GLib.idle_add`).
- After any transport reopen the GLib IO watch is always removed and re-added.
- SIGTERM/SIGINT: stop the mainloop, flush settings, exit cleanly.
- DVCC supplying only `/Link/ChargeCurrent` (no voltage ever received): source `dvcc_no_voltage`, fallback voltage, warning logged, `/ErrorCode` stays 0 but `/Control/Source` makes it visible.
- `/Settings/ChargeCurrentLimit` is re-clamped to `max_current_a` at start.
- ProductId **0xB091** (Victron "generic alternator") so the stock gui-v2 alternator page shows Mode/State/Error; the plugin is keyed to it and its pages check `/Mgmt/ProcessName` before showing Flatpack-specific rows.

**Packaging, CLI, docs**
- The `rc.local` block is inserted before a trailing `exit` if one is present.
- `install-gui.sh` fails loudly if `vam` is unavailable (the `/data/apps` symlink route is kept only behind `--legacy-apps-dir`).
- The CLI fails closed if `svstat` is missing (unless `--force`), reads `max_voltage_v` from config, and applies the same strict preconditions before an EEPROM write.
- Logs: `multilog t s250000 n10`.
- Docs show MQTT override examples and that the CAN interface name is validated (`^[A-Za-z0-9_.:-]+$`, no leading `-`).
