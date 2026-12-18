# Changelog

## 1.2.40 - 2026-12-19

- Added an optional ESPHome Bluetooth Proxy backend for the MQTT bridge.
  Set `ble_backend: "esphome"` to run the existing Galcon protocol through an
  ESPHome Native API BLE proxy (`aioesphomeapi`) instead of local `bleak`.
- Added ESPHome proxy configuration/CLI options (`esphome_host`,
  `esphome_port`, `esphome_noise_psk`, `esphome_password`,
  `ble_address_type`, `esphome_scan_mode`) and a diagnostic probe script at
  `research/probe_esphome_galcon.py`.
- Documented local and ESPHome backend setup for the installed Windows bridge
  and for source users. The Windows MSI bundles ESPHome support.
- The next refresh or scheduled poll recovers from a proxy or controller
  disconnect without replaying failed commands.
- Report 0 rain-off days for negative-looking controller readback values,
  including the 254-day reading reported in
  [#5](https://github.com/nightime7/py-galcon-bt-control/issues/5). Rain-off
  commands are unchanged.
- Lowered the provisional 9 V low-battery cutoff to 2500 raw ADC counts
  after the false warning reported in
  [#8](https://github.com/nightime7/py-galcon-bt-control/issues/8).
  The 18 V cutoff is unchanged.
- Thanks to [@elad-eyal](https://github.com/elad-eyal) for contributing the
  ESPHome backend in
  [PR #7](https://github.com/nightime7/py-galcon-bt-control/pull/7) and
  reporting both readback issues.

## 1.2.39 - 2026-12-13

### Added

- Added retained `zone/{zone}/program/pending` and `device/program/pending`
  MQTT state topics, exposed as Home Assistant binary sensors, so automations
  can tell when staged edits need to be applied or discarded. The flag stays
  on after a failed apply and clears after a successful apply, a discard, or
  reverting all staged values to their saved originals.
- Thanks to [@elad-eyal](https://github.com/elad-eyal) for contributing the
  pending-change indicators in
  [PR #6](https://github.com/nightime7/py-galcon-bt-control/pull/6) and
  collaborating on the follow-up improvements.

### Fixed

- Remove reverted zone and device settings from staged edits so pending flags
  reflect actual differences from saved values. Preserve other outstanding
  edits and avoid BLE writes when all changes have been reverted.
- Republish all five pending flags before announcing online on MQTT reconnect,
  including when the broker has lost retained state.
- Correct ARM64 MSI platform metadata and 64-bit component handling when using
  Python's legacy installer library.

### Testing

- Added offline reconnect and device-write failure/retry regressions and CI
  coverage for the MQTT command contract and status decoder.

## 1.2.38 - 2026-11-06

### Added

- Added Home Assistant entities for raw battery ADC level and low-battery
  state.
- Added decoding for the little-endian battery field in status bytes 10-11
  and the 9 V/18 V input class in status byte 1.
- Added controller diagnostics for rain-off readback, valve count, supply
  type, signal strength, status byte 14, and accessory status flags. Fields
  without locally verified semantics are disabled by default.
- Documented live battery samples and the remaining threshold-validation
  caveat.
- Thanks to [@Mitamar06](https://github.com/Mitamar06) for contributing the
  battery and additional status-field decoding in
  [issue #1](https://github.com/nightime7/py-galcon-bt-control/issues/1).

### Fixed

- Encoded manual run durations as hours/minutes/seconds in command bytes 3-5
  so durations over 59 minutes no longer wrap into a single minutes byte.
- Synchronized rain-off days from confirmed status byte 12 readback.

## 1.2.37 - 2026-11-06

### Added

- Added a Home Assistant seasonal status switch that can disable adjustment
  by staging the neutral `100%` value.
- Added seasonal percentage read-back from controller status byte 16.
- Added a seasonal enabled checkbox to the desktop GUI.
- Added device-level Apply and Discard actions for staged seasonal and
  rain-off changes.

### Fixed

- Matched the controller's seasonal semantics: `100%` reports disabled and
  every other percentage reports enabled, with percentage as the only value
  written to the controller.
- Limited Home Assistant seasonal adjustment to verified 10% increments.

## 1.2.36 - 2026-10-20

### Added

- Added a Home Assistant manual-duration number for each zone.
- Added MQTT topics at `zone/{zone}/manual_duration/set` for configuring how
  long a plain `ON` command should water.
- Added logging of the resolved manual watering duration.

### Fixed

- Fixed Home Assistant manual zone starts always watering for one minute.
- Added validation for manual watering durations from 1 through 255 minutes.

## 1.2.35 - 2026-09-05

### Added

- Added staged Home Assistant controls for program duration, weekdays, and
  four start windows per zone.
- Added per-zone Apply and Discard actions for schedule changes.
