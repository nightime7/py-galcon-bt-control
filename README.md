# Galcon GL6100 BLE Control

Unofficial Windows tools for controlling a Galcon GL6100 / 6100BT DC4
Bluetooth LE irrigation controller without using the official app for
day-to-day operation.

The BLE protocol was reverse-engineered from Android HCI captures. This
project is not affiliated with or endorsed by Galcon.

## Acknowledgments

Special thanks to [@Mitamar06](https://github.com/Mitamar06) for contributing
the battery and additional status-field decoding documented in
[issue #1](https://github.com/nightime7/py-galcon-bt-control/issues/1). The
worked protocol examples substantially accelerated the Home Assistant
diagnostic support added in version 1.2.38.

Special thanks to [@elad-eyal](https://github.com/elad-eyal) for contributing
the Home Assistant pending-change indicators in
[PR #6](https://github.com/nightime7/py-galcon-bt-control/pull/6), making it
easier to see when zone programs and device settings need to be applied or
discarded; for collaborating on the follow-up improvements; and for contributing
the ESPHome Bluetooth Proxy backend in
[PR #7](https://github.com/nightime7/py-galcon-bt-control/pull/7).

## What Is Included

- `GalconControlGUI.exe` / `galcon_gui.py`: desktop control, live status,
  countdowns, and weekly or cyclic program editing.
- `galcon-cli.exe` / `control_galcon.py`: command-line control and diagnostics.
- `GalconMqttTray.exe` / `galcon_mqtt_tray.py`: notification-area MQTT bridge
  with configuration, logs, and automatic startup controls.
- `galcon-mqtt.exe` / `galcon_mqtt.py`: headless MQTT bridge with Home
  Assistant MQTT Discovery.

## Install

### Windows Installer

Download the MSI for your architecture from
[Releases](https://github.com/nightime7/py-galcon-bt-control/releases):

- `x64`: most Intel and AMD Windows PCs
- `arm64`: ARM-based Windows devices such as Snapdragon laptops

The MSI includes Python and all dependencies. It installs the GUI, CLI, MQTT
bridge, tray application, and Start Menu shortcuts. Installing a newer version
upgrades the existing installation and preserves configuration in AppData.

The installer is not code-signed, so Windows may display an **Unknown
publisher** or SmartScreen warning. Verify the SHA-256 checksum against the
release notes before continuing:

```powershell
Get-FileHash .\GalconGL6100Control-<version>-x64.msi -Algorithm SHA256
```

### Run From Source

Requirements:

- Windows with Bluetooth LE support for the default local BLE backend
- Python 3.11 or newer if you want the optional ESPHome Bluetooth Proxy backend
  (`aioesphomeapi`)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## Controller Setup

First pair and configure the controller with the official Galcon app. This
project does not automate initial BLE enrollment.

Save the controller's four-digit PIN locally:

```powershell
python control_galcon.py --set-pin 1234
```

For an installed copy, run this from the installation directory, normally
`C:\Program Files\Galcon GL6100 Control`:

```powershell
.\galcon-cli.exe --set-pin 1234
```

The PIN and optional MAC address are stored in the gitignored
`galcon_device.json`. Scanning normally identifies the controller by its
advertised `GL6100...` name. To select a specific controller, save its MAC:

```powershell
python control_galcon.py --set-mac AA:BB:CC:DD:EE:FF
```

## Use The Controller

Start the installed **Galcon GL6100 Control** shortcut, or run from source:

```powershell
python galcon_gui.py
```

Common CLI commands:

```powershell
python control_galcon.py --status
python control_galcon.py --programs
python control_galcon.py --open 1 --minutes 5
python control_galcon.py --close 1
python control_galcon.py --interactive
```

Run `python control_galcon.py --help` for all commands.

## Home Assistant And MQTT

The MQTT bridge always needs network access to the broker. By default it uses
the bridge computer's local Bluetooth adapter (`ble_backend: "local"`).
Alternatively, set `ble_backend: "esphome"` to reach the controller through an
ESPHome Bluetooth Proxy without a local adapter. This setting applies only to
the MQTT bridge; the desktop control app and `galcon-cli` still use local BLE.

### Installed Bridge

Start **Galcon MQTT Bridge** from the Start Menu. Right-click its tray icon to:

- Configure MQTT and controller connection settings
- View bridge activity and connection status
- Enable **Start with Windows**
- Quit the bridge

The installed bridge reads `%APPDATA%\Galcon GL6100 Control\galcon_mqtt.json`.
For local BLE, leave `ble_backend` unset or set it to `"local"`. To switch to
ESPHome, edit the file as shown below, then quit and restart the tray app.
Set up your MQTT settings in the tray first: saving **Configure MQTT** replaces
the configuration file and removes ESPHome options added by hand.

### Bridge From Source

Copy the example configuration and edit the broker settings:

```powershell
Copy-Item .\galcon_mqtt.example.json .\galcon_mqtt.json
python galcon_mqtt.py
```

You can also provide settings on the command line:

```powershell
python galcon_mqtt.py --mqtt-host homeassistant.local
```

Configuration is stored in `%APPDATA%\Galcon GL6100 Control` for installed
applications. Source runs also accept `galcon_mqtt.json` beside the scripts.
Command-line options override file settings. Do not commit configuration files
containing broker credentials.

### Using an ESPHome Bluetooth Proxy

The ESPHome backend works with the Windows bridge and can also run from source
on Linux or in a container. MQTT settings, topics, and Home Assistant entities
are the same in both modes.

Requirements:

- ESPHome firmware with the Native API (`api:`) and Bluetooth proxy active
  connections (`bluetooth_proxy:` with `active: true`) enabled
- For source installs, Python 3.11+ and `pip install -r requirements-esphome.txt`.
  The Windows MSI already bundles the proxy dependency.
- Network access from the bridge to the proxy's Native API port (default `6053`)

Add the `ble_backend` and `esphome_host` entries to your `galcon_mqtt.json`.
Use the proxy's IP address or hostname, not the address of Home Assistant or the
MQTT broker. `esphome_port` is optional unless the API uses a port other than 6053.
Example:

```json
{
  "ble_backend": "esphome",
  "esphome_host": "10.55.0.81",
  "esphome_port": 6053,
  "esphome_noise_psk": "",
  "esphome_password": "",
  "mqtt_host": "mqtt",
  "mqtt_port": 1883,
  "prefix": "galcon_gl6100",
  "mac": "",
  "scan_time": 60,
  "ble_connect_timeout": 60,
  "poll_interval": 0,
  "keep_connected": false,
  "idle_grace": 120
}
```

Command-line example (dev container / Linux):

```bash
python galcon_mqtt.py --ble-backend esphome --esphome-host 10.55.0.81 \
  --esphome-port 6053 --mqtt-host mqtt --mqtt-port 1883 --http-port 8765
```

Notes:

- After restarting, open **Show Log** from the tray (or check the headless
  bridge output) and look for `BLE backend: esphome`.
- If the proxy or controller is unavailable, MQTT stays online. The next refresh
  or scheduled poll reconnects on demand; failed commands are not automatically retried.
- Discovery matches the advertised `GL6100` name; `mac` is optional.
- By default the bridge disconnects after the normal idle grace (120 seconds)
  to conserve controller battery. Avoid `--keep-connected` unless you
  specifically need a persistent link, because it can increase battery drain.
- If you know the controller MAC but discovery reports a different address type,
  set `ble_address_type` to `public` or `random`.
- The dev container MQTT service is usually `mqtt:1883` (not `1833`).
- Set `esphome_noise_psk` to the proxy's Native API encryption key if configured.
  For a legacy API that requires a password, use `esphome_password` instead.
  Keep these values private.

### Home Assistant Entities

MQTT Discovery creates:

- Controller connection, status, active-zone, and last-update sensors
- Raw battery ADC level and a low-battery diagnostic; the raw value is not a
  percentage or voltage measurement
- Diagnostic entities for controller input class, valve count, DC/AC supply
  type, BLE signal strength, and disabled-by-default status byte 14; the byte
  is reported as firmware by independent analysis but is not locally verified
- Disabled-by-default diagnostic flags for sensor wet, master valve,
  fertilizer, and AC status; these accessory meanings still need isolated
  transition testing
- A manual on/off switch, duration input, and remaining-time sensor for each
  zone
- Program mode, next-run, and pending duration input for each zone
- Seven pending weekday switches per zone; the selected days apply to every
  enabled window in that zone
- Pending enable, hour, and minute inputs for four program windows per zone,
  with per-zone buttons to apply or discard all pending program values
- A pending-changes binary sensor for each zone and for device settings, on
  while staged values differ from saved settings and off after reverting,
  **Apply**, or **Discard**
- Pending seasonal-adjustment percentage and rain-off controls, a
  disable-only seasonal status switch, and device-level buttons to apply or
  discard those changes
- A status refresh button

The default topic prefix is `galcon_gl6100`. Change it with `--prefix` when
running more than one bridge.

The battery sensor publishes the controller's raw 16-bit ADC count. Home
Assistant also receives a **Battery low** binary sensor using the controller
input class and the bridge's raw ADC cutoffs (`2500` for 9 V, `2947` for
18 V). The 9 V cutoff is provisional after a false low reading; the official
app's exact cutoff is unknown. The bridge does not estimate a battery percentage.

Rain-off days are synchronized from controller status byte 12. The seasonal
adjustment entity is the controller's water-budget percentage from status byte
16. Manual run durations are encoded as hours/minutes/seconds on the wire;
the MQTT input remains a whole-minute value.

### MQTT Commands

```text
galcon_gl6100/zone/1/set              ON, OFF, OPEN:5, or CLOSE
galcon_gl6100/zone/1/manual_duration/set                  30
galcon_gl6100/refresh                 any payload
galcon_gl6100/device/seasonal/set     110 (0-250 in increments of 10)
galcon_gl6100/device/seasonal/enabled/set                 OFF (stages 100%)
galcon_gl6100/device/rainoff/set      0
galcon_gl6100/device/program/commit                         commit
galcon_gl6100/device/program/discard                        discard
galcon_gl6100/zone/1/program/set      {"duration": 15, "days": 127}
galcon_gl6100/zone/1/program/set      {"window": 2, "enabled": true, "hour": 14, "minute": 30}
galcon_gl6100/zone/1/program/pending/duration/set         15
galcon_gl6100/zone/1/program/pending/day/monday/set       ON
galcon_gl6100/zone/1/program/pending/window/2/enabled/set ON
galcon_gl6100/zone/1/program/pending/window/2/hour/set    14
galcon_gl6100/zone/1/program/pending/window/2/minute/set  30
galcon_gl6100/zone/1/program/commit                         commit
galcon_gl6100/zone/1/program/discard                        discard
```

Seasonal adjustment has no separate BLE flag. The controller and official
app represent disabled as a neutral `100%`. The Home Assistant switch reports
`ON` for every other percentage and can only be turned `OFF`, which stages a
`100%` adjustment. Enable seasonal adjustment by selecting a non-`100%`
percentage; the switch does not choose a percentage itself. Seasonal values
must be multiples of 10. Seasonal percentage and rain-off days remain pending
until **Apply device settings** is pressed. **Discard device changes** restores
their controller-backed values without a BLE connection.

Set a zone's **Manual duration** before turning its zone switch on. A plain
`ON` command uses that per-zone value (one minute by default); `OPEN:30`
provides an explicit duration for one command. The separate **Program
duration** controls scheduled watering and does not set manual run time.

Program JSON supports `duration`, `days`, `cadence`, and `start_in`. Use
`window` from 1 through 4 with `enabled`, `hour`, or `minute` to edit a
specific start window. Without `window`, `hour` and `minute` target window 1.
Home Assistant's duration, window enable, window hour, and window minute
entities, along with Sunday-Saturday switches, use the `pending` topics:
changing them does not connect to the controller. The weekday selection is
shared by all enabled windows in a zone; changing a weekday on a cyclic program
converts it to weekly mode when committed. Press that zone's **Apply program
changes** button to write all pending values in one read-modify-write operation.
Pending values are kept after a failed commit so the operation can be retried.
Press **Discard pending changes** to restore every staged entity to its value
from before editing, without connecting to the controller.

Pending state is also published for automations: `zone/{zone}/program/pending`
and `device/program/pending` retain `ON` while any edits are staged and switch
to `OFF` after **Apply** or **Discard** (or at bridge startup when nothing is
staged). Home Assistant exposes them as the **Pending program changes** and
**Pending device changes** binary sensors. Returning a field to its saved value
removes that staged edit; the flag clears when no differing edits remain.
Setting an already-saved value does not mark it pending. Zone comparisons use
the program captured before editing. If that program has not been loaded, edits
remain pending because the original values are unknown.

### Connection Behavior

By default, the bridge connects over BLE when a command or refresh is needed.
After a successful setting change it keeps the connection open for 120 seconds
to make follow-up commands faster, then disconnects to conserve controller
battery. This is the recommended mode for battery-powered controllers. Relevant
settings are:

- `idle_grace`: seconds to retain the connection after a command; default is
  120. Use `0` to disconnect immediately.
- `poll_interval`: background refresh interval in seconds; `0` disables it.
- `keep_connected`: retain the BLE connection between operations. Not
  recommended for normal use because it can drain the controller battery faster.
- `initial_refresh`: load status and programs when the bridge starts.
- `ble_connect_timeout`: connection timeout for weak BLE signals.

MQTT state messages are retained. Retained command messages are ignored so an
old command cannot run after the bridge reconnects.

## Optional HTTP API

The MQTT bridge can expose a small local API:

```powershell
python galcon_mqtt.py --mqtt-host homeassistant.local `
  --http-host 127.0.0.1 --http-port 8765
```

Endpoints include `GET /api/status`, `GET /api/programs`,
`POST /api/refresh`, `POST /api/zone/<zone>/set`,
`POST /api/zone/<zone>/program`, and device setting POST endpoints.
`GET /api/programs` returns the bridge's cached schedules without connecting
to the controller. It may be empty until a refresh or successful save. The
raw 20-byte `record` and fourth window entry remain for compatibility and
diagnostics; the fourth entry represents controller-internal fields.

The program POST accepts structured JSON edits only. It reads the current
schedule for that zone from the controller, applies the changes, and returns
the readback after verifying the schedule settings:

```json
{
  "duration": 15,
  "weekdays": {"monday": true, "wednesday": true},
  "windows": [
    {"window": 1, "hour": 7, "minute": 30},
    {"window": 2, "enabled": false}
  ]
}
```

Only windows 1-3 are editable. Use `windows` for a list of edits or `window`
with `enabled`, `hour`, or `minute` for one edit. Without `window`, `hour` and
`minute` target window 1. Include an hour when setting the time on a disabled
window. `duration` is 0-600 minutes and `days` is a weekly mask (0-127), or
128 for cyclic mode. Setting `days` to 128 requires `cadence` (1-63 days)
and `start_in` (0-127 days); those fields may also be edited on an existing
cyclic schedule. Editing `weekdays` sets weekly mode.

HTTP POST does not accept `record` or restore raw bytes. The existing MQTT
raw-record command still accepts a 20-byte record for the addressed zone.
The API has no authentication; do not expose it outside a trusted network or
bind it publicly without a secured reverse proxy. Set `http_port` to `0` to
disable it.

## Build The Installer

```powershell
pip install cx_Freeze
python setup_msi.py bdist_msi
```

The MSI is written to `dist/`. cx_Freeze builds for the current Python
interpreter's architecture and cannot cross-compile between x64 and ARM64.
The release workflow builds both architectures when a `v*` tag is pushed.

## Development Notes

See [BLUETOOTH_PROTOCOL.md](BLUETOOTH_PROTOCOL.md) for GATT characteristics,
byte and bit layouts, operation sequences, captured frames, and known unknowns.
Scripts under `research/` were used for protocol investigation and are not
required for normal operation. Some send undocumented frames; read their
docstrings before running them.

The `20900101` characteristic is also the schedule-save pipe. Arbitrary short
writes can overwrite a saved program. The shipped applications avoid unsafe
writes.

## Disclaimer

Use this software at your own risk. The author is not responsible for property
damage, over-watering, or hardware failure resulting from its use.

## License

GPL-3.0. See `LICENSE`.
