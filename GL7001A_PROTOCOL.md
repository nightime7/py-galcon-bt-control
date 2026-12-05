# Galcon GL7001A protocol notes

Reverse-engineered particularities of the Galcon GL7001A Bluetooth irrigation
controller, recorded so the support code can be rebuilt from this document
alone. This file describes the device; it does not change any bridge code.

Validation basis: live device on 2026-12-05 (advertised name
`GL7001A--CF290B2`, address `B2:90:F2:5C:01:70`), reached through an ESPHome
Bluetooth proxy (ESP32-C3, ESPHome 2026.11.2) at about -53 to -63 dBm, plus
two public reverse-engineering references for the same `e868…` profile family
(see [Sources and credits](#sources-and-credits)).

Confidence labels used below:

- **Observed** — read or exercised on this GL7001A unit.
- **Reference** — taken from the GL9001A/9001BT implementations named in the
  credits; may not transfer to the GL7001A unchanged.
- **Hypothesis** — plausible but unproven.
- **Unknown** — not yet identified; do not write to these characteristics
  blindly.

## 1. Identity and discovery

- The GL7001A is a **single-zone** controller. (Confirmed by the owner;
  there is no per-zone schedule or zone-selection concept like the
  GL6100's zones 1-4.)
- It does **not** expose the GL6100 `20900100-bdee-…` service family that
  `control_galcon.py`/`galcon_mqtt.py` implement. It exposes the `e868…`
  family instead. Code written for the GL6100 cannot talk to it beyond
  connecting.
- Advertisement: complete local name `GL7001A--CF290B2` with trailing NUL
  padding (AD type `0x09`), reported address type `0` (public).
  Connecting with the advertised type 0 works.
- The standard Device Name characteristic (`00002a00`) reads `Galcon`.
- Discovery by MAC address is recommended for this unit (see
  `esphome_ble.py`); name-based discovery uses the shared `gl6100` hint for
  the GL6100 and does not match `GL7001A`.

## 2. GATT map (observed)

UUID base for vendor services: `e868<service><char>-9c4b-11e4-b5f7-0002a5d5c51b`.
Handles below were observed on this unit; rebuild code must discover
characteristics by UUID, not hard-code handles.

| Service | Characteristic | Handle | Properties | Size | Role |
| --- | --- | --- | --- | --- | --- |
| `00001801` | `00002a05` | 3 | indicate | - | Service Changed (standard) |
| `00001800` | `00002a00` | 7 | read/write | 6 | Device Name = `Galcon` |
| `00001800` | `00002a01` | 9 | read/write | 2 | Appearance (standard) |
| `00001800` | `00002a04` | 11 | read | 8 | Peripheral Preferred Connection Parameters (standard) |
| `e8680100` | `e8680101` | 14 | read/write | 20 | **Unknown** - stable non-zero value, see section 9 |
| `e8680100` | `e8680102` | 16 | read/notify | 7 | Runtime status (section 5) |
| `e8680100` | `e8680103` | 19 | read/write | 7 | Valve and lock commands (section 6) |
| `e8680200` | `e8680201` | 27 | write | - | Auth/wake poke (section 3) |
| `e8680200` | `e8680202` | 29 | read/notify | 8 | Device-clock timestamp (section 8) |
| `e8680200` | `e8680203` | 32 | write | - | Date/time sync (section 4) |
| `e8680300` | `e8680301` | 40 | write | - | **Unknown** (section 9) |
| `e8680300` | `e8680302` | 42 | read/notify | 20 | **Unknown** (section 9) |
| `e8680400` | `e8680401` | 53 | read/write | 8 read / 4 write | PIN display (section 7) |
| `e8680400` | `e8680402` | 55 | read/notify | 6 | **Unknown** (section 9) |

The GL9001A gateway code only references services `01`, `02` and `04`;
service `03` exists on the GL7001A but is unused by that implementation.

## 3. Session sequence

A minimal session that works on this unit:

1. Connect (any BLE transport; see the ESPHome note in section 10).
2. **Auth/wake:** write to `e8680201` before transactions (section 3.1).
3. Optionally sync the date/time via `e8680203` (section 4).
4. Read status from `e8680102` (section 5). Re-write the auth poke before
   each poll, as the GL9001A gateway does.
5. Send valve/lock commands via `e8680103` (section 6).
6. **Poll status until the expected state appears.** Status can lag a
   command by a few seconds; a single read 2 s after a close once still
   showed the valve open, while later polls/reconnect showed it closed.
7. Disconnect cleanly.

Notifications on `e8680102`/`e8680202`/`e8680302`/`e8680402` were subscribed
during validation, but **no notifications were observed** across lock,
unlock, open and close transitions. Reads are the reliable path; do not
depend on notifications for this profile.

### 3.1 Auth/wake characteristic `e8680201` (write-only)

- Reference (GL9001A gateway): write a single byte `0xFF` before every
  poll/command.
- Reference (9001BT script): write `01 02` once after connecting to
  "log in" so status returns sensible values.
- **Observed:** both `FF` and `01 02` work on the GL7001A; status reads
  are sensible immediately after either. The payload content appears to be
  ignored - any write seems to act as the wake/auth poke. Rebuild code
  should write `FF` before each transaction (the GL9001A pattern).

## 4. Date/time sync `e8680203` (write-only)

Reference format (GL9001A gateway `mkSync`), 8 bytes:

| Byte | Meaning |
| --- | --- |
| 0 | century (`year / 100 + 19`, e.g. 20 for 2026) |
| 1 | year within century |
| 2 | month (1-12) |
| 3 | day of month |
| 4 | hour (0-23) |
| 5 | minute |
| 6 | second |
| 7 | weekday (convention varies, see below) |

Example frame written and accepted on this unit for local time
2026-12-05 18:32:02 (Saturday): `14 1a 0c 05 12 20 02 06`.

Weekday convention is **unresolved**: the GL9001A code emits Sunday=0, or
Monday=0 depending on a configuration flag. The validation frame used
Sunday=0 (Saturday=6). Whether the GL7001A clock/program logic expects the
other convention has not been tested; validate before relying on
device-side schedules.

After this sync, the `e8680202` timestamp (section 8) matched wall-clock
time, which is evidence the frame is accepted as-is.

## 5. Runtime status `e8680102` (read, 7 bytes)

| Byte | Meaning | Confidence |
| --- | --- | --- |
| 0 bit0 | Valve open (1) / closed (0) | Observed + both references |
| 0 bit2 | Low-battery flag: set = battery empty (GL9001A code publishes 0%, else 100%) | Reference |
| 0 bits 1,3 and high nibble | Unknown. GL7001A frames are `0x58` closed / `0x59` open; 9001-family samples are `0x98`/`0x99`. Do **not** validate frames with the GL9001A `(byte0 & 0xf0) == 0x90` mask - it rejects GL7001A frames | Observed discrepancy |
| 1 | Manual-operation flag (set after a manual open) | Observed + 9001BT reference |
| 2 | Remaining hours | Observed (countdown test) |
| 3 | Remaining minutes | Observed (countdown test) |
| 4 | Remaining seconds | Observed (countdown test) |
| 5 | Unknown. Constant `0x47` (71) across closed/open/manual states on this unit; 9001BT samples show `0x3d` (61). **Hypothesis:** battery percent - unproven | Observed constant |
| 6 | Lock state: `0x00` unlocked, `0xFF` locked | Observed + GL9001A reference |

Sample frames (observed):

- Closed, unlocked: `58 00 00 00 00 47 00`
- Locked: `58 00 00 00 00 47 ff`
- Manual open, default duration: `59 01 01 0e 3c 47 00`
- Manual open, 2-minute timed run, +3 s: `59 01 00 01 39 47 00`
  (remaining 0 h 1 m 57 s), counting down by seconds on later polls.

Anomaly: the first status read after a default-duration open showed
seconds = 60 (`… 01 0e 3c …`, also seen in 9001BT samples). With an
explicit timed duration the seconds field counts down normally
(57, 55, 53, …). Treat a freshly-opened `60` as a start-boundary artefact
rather than literal time.

## 6. Valve and lock commands `e8680103` (write, 7 bytes)

| Byte | Meaning |
| --- | --- |
| 0 | bit0 = close valve |
| 1 | bit0 (0x01) = open valve with default duration; bit1 (0x02) = also set -> use duration from bytes 3-5 |
| 2 | Command selector: `0x00` valve, `0x01` lock, `0x02` unlock |
| 3 | Manual duration hours (only when byte1 bit1 set) |
| 4 | Manual duration minutes (only when byte1 bit1 set) |
| 5 | Manual duration seconds (only when byte1 bit1 set) |
| 6 | Lock value: `0xFF` when locking, otherwise `0x00` |

Payloads validated on this unit:

- Open, default duration: `00 01 00 00 00 00 00`
- Open, timed 2 minutes: `00 03 00 00 02 00 00` (status then counted
  down 0 h 1 m 57 s, 55 s, 53 s, …)
- Close: `01 00 00 00 00 00 00`
- Lock: `00 00 01 00 00 00 ff` (status byte6 became `0xFF`)
- Unlock: `00 00 02 00 00 00 00` (status byte6 returned to `0x00`)

Reading `e8680103` while closed returned seven zero bytes. After a valve
command, poll `e8680102` until the expected state shows (section 3).

Timed-open construction (GL9001A gateway): set byte1 to `0x03` if any of
hours/minutes/seconds is non-zero, else `0x01`.

## 7. PIN display `e8680401`

- Write the 4-digit PIN as four raw digit bytes (PIN `7159` ->
  `07 01 05 09`), accepted on this unit.
- Reads return 8 zero bytes before and after the write: the value is
  **display-only** (the controller shows the digits; per the 9001BT
  notes this is the whole "pairing" ceremony - the client invents the PIN
  and the device displays it). It is not a session credential; session
  auth is the `e8680201` write. Do not confuse this with the GL6100's
  application-level PIN register used at enrollment.

## 8. Timestamp characteristic `e8680202` (read/notify, 8 bytes)

Partially identified by observation:

- Bytes 0-3 were `0x00` in every read.
- Bytes 4-7 form a device-clock time `[hour][minute][second][byte7]`
  that updates on each `e8680201` auth write:
  - after the section 4 time sync, successive auth writes stamped
    `… 12 21 09 06` then `… 12 21 0d 06` (18:33:09, 18:33:13 local),
    matching wall time at those moments;
  - a read before any auth in a session returned the previous session's
    last-auth stamp, and the first-ever read returned eight zero bytes.
- Byte7 is unresolved: `06` on 2026-12-05 fits both "Saturday with
  Sunday=0" and a month-like value. The first post-connect read of the
  validation day (before our time sync) showed `14 1f 39 06`
  (20:31:57 on the then-unsynced device clock).

Rebuild code does not need this characteristic for control; it is useful
evidence that auth writes and the section 4 frame are accepted.

## 9. Unknown characteristics - do not write blindly

- **`e8680101`** (read/write, 20 bytes): stable value
  `01 0f 24 06 1e ff 00 ff 00 ff 00 00 00 00 00 00 00 00 00 00`
  across sessions and states. Candidate: stored program/schedule or
  device configuration. No layout is known; writing it could corrupt
  stored settings. Only read so far.
- **`e8680301`** (write-only): no known payload. Candidate command/select
  for service `03`.
- **`e8680302`** (read/notify, 20 bytes): all-zero in every read so far,
  including after auth writes, time sync, lock/unlock and manual watering,
  with notifications subscribed. Candidate: program/schedule/status data
  for service `03` that needs an unknown query via `e8680301`, or simply
  an empty/unused slot on this unit. No query sequence is known.
- **`e8680402`** (read/notify, 6 bytes): all-zero in every read. Unknown.

Identifying these requires observing the official app (e.g. set a program
in the app while logging reads/notifications on `e8680101`, `e8680301`,
`e8680302`, `e8680402`), not blind write fuzzing on a valve controller.

## 10. ESPHome proxy transport particularity

When the GL7001A is reached through an ESPHome Bluetooth proxy, the
advertisement subscription must be held for the whole session:
ESPHome routes BLE replies only to the subscribing API connection and
tears down connections while no subscriber is registered
(`BluetoothProxy::loop` disconnect sweep). `esphome_ble.py` implements
this; a rebuild on another ESPHome client must do the same. With the
subscription held, connects to this unit take ~2-8 s. Without it, the
proxy cancels the pending open within a second and the client hangs
until its connect timeout.

Other observed transport behaviour: RSSI at the relocated proxy is
-53 to -63 dBm; status may lag commands by a few seconds (poll, section 3).

## 11. Mapping to this repo's MQTT bridge (for a rebuild)

Single zone: map everything to zone 1. Topics are the bridge's existing
GL6100-oriented names.

Can be populated confidently:

- `status` (idle/running), `active_zone` (1/0), `active_zones` (`[1]`/`[]`)
- `zone/1/state`, `zone/1/remaining` (bytes 2-4 -> seconds)
- Manual flag (byte1) - needs a new topic, e.g. `zone/1/manual`
- Lock state (byte6) - needs a new topic, e.g. `device/lock`
- `last_update`, bridge `error` handling
- Commands: zone 1 open (default or timed), close, lock/unlock,
  refresh (auth + status read), manual-duration setting (H/M/S components)

Cannot be populated without the section 9 unknowns - leave unset rather
than publishing guesses:

- All `zone/<n>/program/**` topics (duration, mode, days, windows,
  next run, pending edits) and program commit/discard commands
- `device/seasonal*`, `device/rainoff`, `device/sensor_wet`,
  `device/master_open`, `device/fertilizer`, `device/ac_present`,
  `device/supply_type`, `device/firmware_version`, `device/valve_count`
- `battery/raw`, `battery/input_voltage`, `battery/details`:
  byte0 bit2 only supports a binary low/healthy indication like the
  GL9001A gateway's 0%/100% entity; byte5 may be a percentage but that is
  a hypothesis. `device/signal_strength` can come from discovery RSSI.

Recommended session additions: auth poke before each transaction and the
section 4 time sync periodically/on connect.

## 12. Validation log (2026-12-05, this unit)

- Discovery by MAC in ~2.6 s; connect in ~2-8 s; 14 characteristics.
- Auth `FF` and `01 02` both yield sensible status immediately.
- Time-sync frame (section 4) accepted without error; `e8680202`
  timestamps afterwards matched wall clock.
- Lock payload -> status byte6 `0xFF`; unlock payload -> byte6 `0x00`.
- Default-duration open -> status `59 01 …` (open + manual).
- Timed 2-minute open -> remaining counted down 0h1m57s, 55s, 53s, …
- Close -> status polled back to `58 …` (closed, manual cleared).
- PIN `7159` written as raw digits; readback remained zero bytes.
- No notifications received on any subscribed notify characteristic.
- Unit left closed and unlocked at the end of testing.

## 13. Safety notes for anyone extending this

- Never write `e8680101` or fuzz `e8680301` until their semantics are
  known; both may alter stored programs/configuration.
- A lock command left in effect may block normal operation - always
  unlock in a `finally` path after testing lock.
- After any valve command, poll status until the expected state is
  confirmed; do not assume a single delayed read (section 3).
- Keep the official app's behaviour as the reference when probing the
  section 9 characteristics.

## Sources and credits

Protocol facts above were adapted (in this document's own words) from:

- **alutov/ESP32-R4sGate-for-Redmond** (MIT License, Copyright (c) 2021
  Andrey Lutov) - <https://github.com/alutov/ESP32-R4sGate-for-Redmond>
  GL9001A support (`DEV_TYP 73`) in `main/r4sGate.h`/`main/r4sGate.c`:
  UUID map, `0xFF` auth pattern, `e8680203` time frame, lock/unlock
  payloads, status/battery decode, manual-duration construction.
- **suborb/GalconController** (GNU GPL v3) -
  <https://github.com/suborb/GalconController>
  Galcon 9001BT script and README: `01 02` login, valve bit/payload
  semantics, status manual flag, PIN display encoding.

Also cross-checked against this repository's earlier research note in
`research/auth_galcon.py` (9001BT `e8680401` PIN as raw digit bytes), and
validated/adjusted against the live GL7001A unit as logged in section 12.
Where the GL7001A differed from those sources (status high nibble,
`e8680202` timestamps, extra service `03`), this document says so.
