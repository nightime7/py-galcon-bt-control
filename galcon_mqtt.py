"""Headless MQTT bridge for Home Assistant and a Galcon GL6100 controller.

The bridge keeps one BLE connection open, publishes Home Assistant MQTT
Discovery entities, polls status/programs, and accepts MQTT commands.

Run:
    python galcon_mqtt.py --mqtt-host homeassistant.local

State topics:
    galcon_gl6100/status
    galcon_gl6100/zone/1/state
    galcon_gl6100/zone/1/remaining
    galcon_gl6100/zone/1/program
    galcon_gl6100/zone/1/program/pending  ON while staged program edits await commit
    galcon_gl6100/device/program/pending  ON while staged device edits await commit

Command topics:
    galcon_gl6100/zone/1/set       ON, OFF, or OPEN:5
    galcon_gl6100/zone/1/program/set  JSON schedule record/edit
    galcon_gl6100/zone/1/program/pending/duration/set  0-600
    galcon_gl6100/zone/1/program/pending/window/1/enabled/set  ON or OFF
    galcon_gl6100/zone/1/program/pending/window/1/hour/set  0-23
    galcon_gl6100/zone/1/program/pending/window/1/minute/set  0-59
    galcon_gl6100/zone/1/program/commit  apply pending program values
    galcon_gl6100/zone/1/program/discard  discard pending program changes
    galcon_gl6100/device/seasonal/set  0-250 in increments of 10
    galcon_gl6100/device/seasonal/enabled/set  OFF to stage 100%
    galcon_gl6100/device/rainoff/set  0
    galcon_gl6100/device/program/commit  apply pending device settings
    galcon_gl6100/device/program/discard  discard pending device settings
    galcon_gl6100/refresh           any payload
"""

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import paho.mqtt.client as mqtt

from control_galcon import (
    CHAR_COMMAND,
    APP_VERSION,
    CHAR_POLL,
    CHAR_STATUS,
    CHAR_VALVE,
    DAY_NAMES,
    DEFAULT_SEASONAL_PERCENT,
    GITHUB_REPO,
    NAME_HINT,
    REPAIR_HINT,
    SEASONAL_DISABLED_PERCENT,
    SERVICE_UUID,
    STATUS_POLL,
    build_close_payload,
    build_open_payload,
    build_rainoff_payload,
    build_seasonal_payload,
    decode_active_zones,
    decode_battery_status,
    decode_device_status_details,
    decode_seasonal_percent,
    find_device,
    is_schedule_record,
    load_saved_mac,
    modify_schedule,
    read_schedule,
    validate_schedule_record,
    write_char,
)

DEFAULT_PREFIX = "galcon_gl6100"
ZONE_COUNT = 4
DEFAULT_POLL_INTERVAL = 0
DEFAULT_IDLE_GRACE = 120
DEFAULT_BLE_CONNECT_TIMEOUT = 60
BLE_IDLE_KEEPALIVE_INTERVAL = 15
DEFAULT_MANUAL_DURATION = 1
DEFAULT_BLE_BACKEND = "local"
DEFAULT_ESPHOME_PORT = 6053
DEFAULT_BLE_ADDRESS_TYPE = "auto"
DEFAULT_ESPHOME_SCAN_MODE = "active"
WEEKDAY_SLUGS = tuple(name.lower() for name in DAY_NAMES)
APP_CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / "Galcon GL6100 Control"
MQTT_CONFIG_PATH = APP_CONFIG_DIR / "galcon_mqtt.json"
LEGACY_MQTT_CONFIG_PATH = Path(__file__).with_name("galcon_mqtt.json")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def version_tuple(value):
    return tuple(int(part) if part.isdigit() else 0 for part in str(value).lstrip("v").split("."))


def load_mqtt_config(path=MQTT_CONFIG_PATH):
    paths = [path]
    if path == MQTT_CONFIG_PATH:
        paths.extend([LEGACY_MQTT_CONFIG_PATH, Path(sys.executable).with_name("galcon_mqtt.json")])
    for candidate in dict.fromkeys(paths):
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def apply_program_changes(record, changes):
    allowed = {
        "duration": "duration_minutes",
        "days": "days_mask",
        "cadence": "cadence_days",
        "start_in": "start_in_days",
    }
    kwargs = {allowed[key]: value for key, value in changes.items() if key in allowed}
    weekdays = changes.get("weekdays")
    if weekdays is not None:
        if not isinstance(weekdays, dict):
            raise TypeError("weekdays must be a JSON object")
        days_mask = int(changes.get("days", record[4])) & 0x7F
        for day, enabled in weekdays.items():
            if day not in WEEKDAY_SLUGS:
                raise ValueError(f"unknown weekday: {day}")
            if not isinstance(enabled, bool):
                raise TypeError("weekday values must be true or false")
            bit = 1 << WEEKDAY_SLUGS.index(day)
            days_mask = days_mask | bit if enabled else days_mask & ~bit
        kwargs["days_mask"] = days_mask
    updated = modify_schedule(record, **kwargs)
    windows = changes.get("windows")
    if windows is not None:
        if not isinstance(windows, list):
            raise ValueError("windows must be a JSON array")
        for window_changes in windows:
            if not isinstance(window_changes, dict):
                raise TypeError("each windows item must be a JSON object")
            updated = apply_program_changes(updated, window_changes)
        return updated

    window = changes.get("window")
    if window is None:
        legacy = {key: changes[key] for key in ("hour", "minute") if key in changes}
        return modify_schedule(updated, **legacy)

    try:
        window = int(window)
    except (TypeError, ValueError) as exc:
        raise ValueError("window must be 1-4") from exc
    if not 1 <= window <= 4:
        raise ValueError("window must be 1-4")

    updated = bytearray(updated)
    position = 5 + (window - 1) * 2
    if "hour" in changes:
        hour = int(changes["hour"])
        if not 0 <= hour <= 23:
            raise ValueError("window hour must be 0-23")
        updated[position] = hour
    if "minute" in changes:
        minute = int(changes["minute"])
        if not 0 <= minute <= 59:
            raise ValueError("window minute must be 0-59")
        updated[position + 1] = minute
    enabled = changes.get("enabled")
    if enabled is not None:
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be true or false")
        if enabled:
            if updated[position] == 0xFF:
                updated[position] = 0
                updated[position + 1] = 0
        else:
            updated[position] = 0xFF
            updated[position + 1] = 0
    return bytes(updated)


def validate_http_program_changes(changes):
    def check_fields(fields, allowed):
        unknown = fields.keys() - allowed
        if unknown:
            raise ValueError(f"unknown program field: {min(unknown)}")

    def check_int(fields, field, minimum, maximum):
        if field in fields and (type(fields[field]) is not int or not minimum <= fields[field] <= maximum):
            raise ValueError(f"{field} must be an integer from {minimum} to {maximum}")

    def check_window(fields, require_number):
        if require_number and "window" not in fields:
            raise ValueError("each windows item must specify a window number")
        check_int(fields, "window", 1, 3)
        check_int(fields, "hour", 0, 23)
        check_int(fields, "minute", 0, 59)
        if "enabled" in fields and not isinstance(fields["enabled"], bool):
            raise ValueError("enabled must be true or false")
        if not fields.keys() & {"hour", "minute", "enabled"}:
            raise ValueError("window edit must specify hour, minute, or enabled")
        if fields.get("enabled") is False and fields.keys() & {"hour", "minute"}:
            raise ValueError("cannot specify a time when disabling a window")

    if not isinstance(changes, dict) or not changes:
        raise ValueError("program body must be a nonempty JSON object")
    window_fields = {"window", "hour", "minute", "enabled"}
    check_fields(changes, window_fields | {"duration", "days", "weekdays", "cadence", "start_in", "windows"})
    check_int(changes, "duration", 0, 600)
    check_int(changes, "days", 0, 128)
    check_int(changes, "cadence", 1, 63)
    check_int(changes, "start_in", 0, 127)
    if changes.get("days") == 128 and not {"cadence", "start_in"} <= changes.keys():
        raise ValueError("setting cyclic mode requires both cadence and start_in")
    if "weekdays" in changes:
        weekdays = changes["weekdays"]
        if not isinstance(weekdays, dict) or not weekdays:
            raise ValueError("weekdays must be a nonempty JSON object")
        if weekdays.keys() - set(WEEKDAY_SLUGS):
            raise ValueError("weekdays contains an unknown day")
        if not all(isinstance(enabled, bool) for enabled in weekdays.values()):
            raise ValueError("weekday values must be true or false")
        if changes.get("days") == 128:
            raise ValueError("weekdays cannot be set in cyclic mode")
    if changes.keys() & {"cadence", "start_in"} and ("weekdays" in changes or changes.get("days", 128) < 128):
        raise ValueError("cadence and start_in require cyclic mode")
    if "windows" in changes:
        windows = changes["windows"]
        if changes.keys() & window_fields:
            raise ValueError("use windows or a single window edit, not both")
        if not isinstance(windows, list) or not windows:
            raise ValueError("windows must be a nonempty JSON array")
        seen = set()
        for fields in windows:
            if not isinstance(fields, dict):
                raise ValueError("each windows item must be a JSON object")
            check_fields(fields, window_fields)
            check_window(fields, require_number=True)
            if fields["window"] in seen:
                raise ValueError("each window can be edited only once")
            seen.add(fields["window"])
    elif changes.keys() & window_fields:
        check_window(changes, require_number="enabled" in changes)


def http_program_settings(record):
    cyclic = bool(record[4] & 0x80)
    windows = tuple(None if record[pos] == 0xFF else record[pos : pos + 2] for pos in (5, 7, 9))
    return record[1:3], record[4], windows, record[13:15] if cyclic else None


def build_zone_command_payload(zone, value, default_minutes=1):
    if not 1 <= zone <= ZONE_COUNT:
        raise ValueError("zone must be 1-4")
    normalized = value.strip().upper()
    if normalized in ("OFF", "0", "CLOSE"):
        return build_close_payload(zone), None

    minutes = default_minutes
    if ":" in value:
        command, raw_minutes = value.split(":", 1)
        if command.strip().upper() not in ("ON", "OPEN"):
            raise ValueError("zone command must be ON, OFF, OPEN:n, or CLOSE")
        minutes = int(raw_minutes)
    elif normalized not in ("ON", "OPEN", "1"):
        raise ValueError("zone command must be ON, OFF, OPEN:n, or CLOSE")
    if not 1 <= minutes <= 255:
        raise ValueError("manual duration must be 1-255 minutes")
    return build_open_payload(zone, minutes), minutes


class LocalBleBackend:
    name = "local"

    def __init__(self, args, log=None):
        self.args = args
        self._log = log or (lambda _msg: None)

    async def stop(self):
        return None

    async def find_device(self, scan_time, mac=None):
        return await find_device(scan_time, mac=mac)

    def create_client(self, device, timeout, disconnected_callback):
        return __import__("bleak", fromlist=["BleakClient"]).BleakClient(
            device,
            timeout=timeout,
            disconnected_callback=disconnected_callback,
            services=[SERVICE_UUID],
            winrt={"use_cached_services": False},
        )


class EsphomeBleBackend:
    name = "esphome"

    def __init__(self, args, log=None):
        self.args = args
        self._log = log or (lambda _msg: None)
        try:
            from esphome_ble import EsphomeBleProxy
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "ESPHome proxy backend requires aioesphomeapi and Python 3.11+. "
                "Install requirements-esphome.txt before using --ble-backend esphome."
            ) from exc
        self._proxy = EsphomeBleProxy(
            host=args.esphome_host,
            port=args.esphome_port,
            noise_psk=getattr(args, "esphome_noise_psk", None) or None,
            password=getattr(args, "esphome_password", None) or None,
            name_hint=NAME_HINT,
            address_type=getattr(args, "ble_address_type", DEFAULT_BLE_ADDRESS_TYPE),
            scan_mode=getattr(args, "esphome_scan_mode", DEFAULT_ESPHOME_SCAN_MODE),
            log=self._log,
        )

    async def stop(self):
        await self._proxy.stop()

    async def find_device(self, scan_time, mac=None):
        return await self._proxy.find_device(scan_time, mac=mac)

    def create_client(self, device, timeout, disconnected_callback):
        return self._proxy.create_client(device, timeout=timeout, disconnected_callback=disconnected_callback)


def _create_ble_backend(args, log=None):
    backend = getattr(args, "ble_backend", DEFAULT_BLE_BACKEND)
    if backend == "local":
        return LocalBleBackend(args, log=log)
    if backend == "esphome":
        return EsphomeBleBackend(args, log=log)
    raise ValueError(f"unknown BLE backend: {backend!r}")


def configure_ble_args(parser, args):
    args.ble_backend = str(args.ble_backend or DEFAULT_BLE_BACKEND).strip().lower()
    if args.ble_backend not in {"local", "esphome"}:
        parser.error("--ble-backend must be local or esphome")
    if args.ble_backend == "local":
        return
    if not isinstance(args.esphome_host, str) or not args.esphome_host.strip():
        parser.error("--esphome-host is required when --ble-backend esphome")
    args.esphome_host = args.esphome_host.strip()
    port = args.esphome_port if args.esphome_port is not None else DEFAULT_ESPHOME_PORT
    try:
        args.esphome_port = int(str(port))
    except ValueError:
        parser.error("--esphome-port must be an integer from 1 to 65535")
    if not 1 <= args.esphome_port <= 65535:
        parser.error("--esphome-port must be an integer from 1 to 65535")
    args.ble_address_type = str(args.ble_address_type or DEFAULT_BLE_ADDRESS_TYPE).strip().lower()
    if args.ble_address_type not in {"auto", "public", "random"}:
        parser.error("--ble-address-type must be auto, public, or random")
    args.esphome_scan_mode = str(args.esphome_scan_mode or DEFAULT_ESPHOME_SCAN_MODE).strip().lower()
    if args.esphome_scan_mode not in {"active", "passive"}:
        parser.error("--esphome-scan-mode must be active or passive")


class GalconMqttBridge:
    def __init__(self, args):
        self.args = args
        self.loop = asyncio.get_running_loop()
        self.mqtt = None
        self.mqtt_connected = asyncio.Event()
        self.client = None
        self.ble_state = "disconnected"
        self.state_change_callback = None
        self.log_callback = None
        self.ble_backend = _create_ble_backend(args, log=self.log)
        self.device = None
        self.status = bytes([0xFF]) + bytes(19)
        self.programs = {}
        self.pending_program_baselines = {}
        self.pending_day_changes = {}
        self.pending_duration_changes = {}
        self.pending_window_changes = {}
        self.manual_durations = {zone: DEFAULT_MANUAL_DURATION for zone in range(1, ZONE_COUNT + 1)}
        self.seasonal_percent = DEFAULT_SEASONAL_PERCENT
        self.seasonal_enabled = False
        self.rainoff_days = 0
        self.pending_seasonal_percent = None
        self.pending_rainoff_days = None
        self.last_status_at = 0.0
        self.active_zone = None
        self.active_zones = []
        self.remaining_by_zone = {}
        self.remaining_seconds = 0
        self.command_lock = asyncio.Lock()
        self.request_lock = asyncio.Lock()
        self.stop_event = asyncio.Event()
        self.status_event = asyncio.Event()
        self.http_server = None
        self.last_device = None
        self.idle_disconnect_task = None

    @property
    def prefix(self):
        return self.args.prefix.rstrip("/")

    def log(self, message):
        line = f"[{datetime.now():%H:%M:%S}] {message}"
        if self.log_callback is not None:
            try:
                self.log_callback(line)
            except Exception:  # noqa: BLE001
                # Keep bridge alive if UI callback breaks.
                self.log_callback = None
        if sys.stdout is not None:
            print(line, flush=True)

    def topic(self, suffix):
        return f"{self.prefix}/{suffix}"

    async def start(self):
        self.log(f"BLE backend: {self.ble_backend.name}")
        self._start_mqtt()
        try:
            await asyncio.wait_for(self.mqtt_connected.wait(), self.args.mqtt_timeout)
        except asyncio.TimeoutError as exc:
            if self.mqtt:
                self.mqtt.loop_stop()
                self.mqtt.disconnect()
            raise RuntimeError(
                f"MQTT broker did not respond within {self.args.mqtt_timeout:.0f}s. "
                f"Check --mqtt-host, --mqtt-port, credentials, and TLS settings."
            ) from exc
        self._publish_discovery()
        if self.args.http_port:
            self.http_server = await asyncio.start_server(self._handle_http, self.args.http_host, self.args.http_port)
            self.log(f"HTTP API listening on {self.args.http_host}:{self.args.http_port}")
        if self.args.initial_refresh:
            self.log("Collecting initial controller status and programs...")
            await self._handle_mqtt_request(self.topic("refresh"), b"startup")
        await self._ble_loop()

    async def _handle_http(self, reader, writer):
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            method, target, _version = request_line.decode("ascii").split()
            headers = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if line in (b"\r\n", b"\n", b""):
                    break
                key, value = line.decode("ascii").split(":", 1)
                headers[key.lower()] = value.strip()
            body = b""
            length = int(headers.get("content-length", "0"))
            if length:
                body = await asyncio.wait_for(reader.readexactly(length), timeout=5.0)
            status, response = await self._http_request(method, target, body)
        except Exception as exc:  # noqa: BLE001
            status, response = 400, {"error": str(exc)}
        encoded = json.dumps(response).encode("utf-8")
        reason = {200: "OK", 202: "Accepted", 400: "Bad Request", 404: "Not Found", 503: "Service Unavailable"}.get(
            status, "Error"
        )
        writer.write(
            (
                f"HTTP/1.1 {status} {reason}\r\n"
                "Content-Type: application/json\r\n"
                "Cache-Control: no-store\r\n"
                f"Content-Length: {len(encoded)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            + encoded
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def _http_request(self, method, target, body):
        path = urlsplit(target).path.rstrip("/") or "/"
        if method == "GET" and path == "/api/status":
            return 200, self._status_json()
        if method == "GET" and path == "/api/programs":
            return 200, {str(zone): self._program_json(record) for zone, record in self.programs.items()}
        path_parts = path.strip("/").split("/")
        is_program_update = (
            method == "POST"
            and len(path_parts) == 4
            and path_parts[:2] == ["api", "zone"]
            and path_parts[3] == "program"
        )
        if is_program_update:
            zone = int(path_parts[2])
            if not 1 <= zone <= ZONE_COUNT:
                raise ValueError("zone must be 1-4")
            changes = json.loads(body.decode("utf-8")) if body else None
            validate_http_program_changes(changes)
            try:
                record = await self._set_http_program(zone, changes)
            except RuntimeError as exc:
                self.log(str(exc))
                return 503, {"error": str(exc)}
            return 200, {"success": True, "zone": zone, "program": self._program_json(record)}
        if method == "POST" and path == "/api/refresh":
            asyncio.create_task(self._handle_mqtt(self.topic("refresh"), b"refresh"))
            return 202, {"accepted": True}
        if method == "POST" and path.startswith("/api/zone/") and path.endswith("/set"):
            zone = int(path.split("/")[3])
            command = json.loads(body.decode("utf-8")) if body else {}
            value = command.get("command", "") if isinstance(command, dict) else command
            asyncio.create_task(self._handle_mqtt(self.topic(f"zone/{zone}/set"), str(value).encode()))
            return 202, {"accepted": True, "zone": zone}
        if method == "POST" and path == "/api/device/seasonal":
            value = int(json.loads(body.decode("utf-8")).get("value"))
            asyncio.create_task(self._handle_mqtt(self.topic("device/seasonal/set"), str(value).encode()))
            return 202, {"accepted": True, "value": value}
        if method == "POST" and path == "/api/device/rainoff":
            value = int(json.loads(body.decode("utf-8")).get("value"))
            asyncio.create_task(self._handle_mqtt(self.topic("device/rainoff/set"), str(value).encode()))
            return 202, {"accepted": True, "value": value}
        return 404, {"error": "not found"}

    def _status_json(self):
        elapsed = int(time.monotonic() - self.last_status_at)
        remaining = max(0, self.remaining_seconds - elapsed)
        remaining_by_zone = {str(zone): max(0, seconds - elapsed) for zone, seconds in self.remaining_by_zone.items()}
        return {
            "status": "idle" if not self.active_zones else "running",
            "active_zone": self.active_zone or 0,
            "active_zones": self.active_zones,
            "remaining_seconds": remaining,
            "remaining_by_zone": remaining_by_zone,
            "ble": self.client is not None and self.client.is_connected,
            "updated_at": utc_now(),
        }

    def _program_json(self, record):
        days = record[4]
        cyclic = bool(days & 0x80)
        next_run = self._next_program_run(record)
        return {
            "zone": record[0],
            "record": record.hex(),
            "duration_minutes": record[1] * 60 + record[2],
            "mode": "cyclic" if cyclic else "weekly",
            "enabled": next_run is not None,
            "days_mask": days & 0x7F,
            "weekdays": {day: bool(days & (1 << index)) for index, day in enumerate(WEEKDAY_SLUGS)},
            "start_hour": record[5],
            "start_minute": record[6],
            "windows": [
                {
                    "enabled": record[position] != 0xFF,
                    "hour": None if record[position] == 0xFF else record[position],
                    "minute": None if record[position] == 0xFF else record[position + 1],
                }
                for position in (5, 7, 9, 11)
            ],
            "next_run": next_run.isoformat() if next_run else None,
            **(
                {
                    "start_in_days": max(0, record[13] - 0x80),
                    "cadence_days": max(0, record[14] - 0xC0),
                }
                if cyclic
                else {}
            ),
        }

    def _start_mqtt(self):
        self.mqtt = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=self.args.mqtt_client_id)
        if self.args.mqtt_username:
            self.mqtt.username_pw_set(self.args.mqtt_username, self.args.mqtt_password)
        if self.args.mqtt_tls:
            self.mqtt.tls_set()
        self.mqtt.will_set(self.topic("availability"), "offline", qos=1, retain=True)
        self.mqtt.on_connect = self._on_mqtt_connect
        self.mqtt.on_message = self._on_mqtt_message
        self.mqtt.connect_async(self.args.mqtt_host, self.args.mqtt_port, keepalive=60)
        self.mqtt.loop_start()

    def _on_mqtt_connect(self, _client, _userdata, _flags, reason_code, _properties=None):
        if reason_code != 0:
            self.log(f"MQTT connection failed: {reason_code}")
            return
        self.log(f"MQTT connected to {self.args.mqtt_host}:{self.args.mqtt_port}")
        self.mqtt.subscribe(self.topic("zone/+/set"), qos=1)
        self.mqtt.subscribe(self.topic("zone/+/manual_duration/set"), qos=1)
        self.mqtt.subscribe(self.topic("zone/+/program/set"), qos=1)
        self.mqtt.subscribe(self.topic("zone/+/program/pending/duration/set"), qos=1)
        self.mqtt.subscribe(self.topic("zone/+/program/pending/day/+/set"), qos=1)
        self.mqtt.subscribe(self.topic("zone/+/program/pending/window/+/+/set"), qos=1)
        self.mqtt.subscribe(self.topic("zone/+/program/commit"), qos=1)
        self.mqtt.subscribe(self.topic("zone/+/program/discard"), qos=1)
        self.mqtt.subscribe(self.topic("device/seasonal/set"), qos=1)
        self.mqtt.subscribe(self.topic("device/seasonal/enabled/set"), qos=1)
        self.mqtt.subscribe(self.topic("device/rainoff/set"), qos=1)
        self.mqtt.subscribe(self.topic("device/program/commit"), qos=1)
        self.mqtt.subscribe(self.topic("device/program/discard"), qos=1)
        self.mqtt.subscribe(self.topic("refresh"), qos=1)
        self.loop.call_soon_threadsafe(self._publish_mqtt_connection_state)

    def _publish_mqtt_connection_state(self):
        for zone in range(1, ZONE_COUNT + 1):
            self._publish_pending_program_flag(zone)
        self._publish_pending_device_flag()
        self._publish("availability", "online")
        self.mqtt_connected.set()

    def _on_mqtt_message(self, _client, _userdata, message):
        if message.retain:
            self.log(f"Ignoring retained MQTT command on {message.topic}")
            return
        self.log(f"MQTT command received on {message.topic}")
        request_id = None
        payload = message.payload
        try:
            envelope = json.loads(payload.decode("utf-8"))
            if isinstance(envelope, dict) and "request_id" in envelope and "value" in envelope:
                request_id = str(envelope["request_id"])
                payload = str(envelope["value"]).encode("utf-8")
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        future = asyncio.run_coroutine_threadsafe(
            self._handle_mqtt_request(message.topic, payload, request_id), self.loop
        )
        future.add_done_callback(self._log_future_error)

    async def _handle_mqtt_request(self, topic, payload, request_id=None):
        try:
            await self._handle_mqtt(topic, payload)
        except Exception as exc:  # noqa: BLE001
            self.log(f"MQTT command failed: {type(exc).__name__}: {exc}")
            self._publish("error", str(exc), retain=False)
            if request_id:
                self._publish(
                    f"command/result/{request_id}",
                    json.dumps(
                        {
                            "success": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    ),
                    retain=False,
                )
            return
        if request_id:
            self._publish(f"command/result/{request_id}", json.dumps({"success": True}), retain=False)

    def _log_future_error(self, future):
        try:
            future.result()
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            self.log(f"MQTT command failed: {type(exc).__name__}: {exc}")
            self._publish("error", str(exc), retain=False)

    async def _ble_loop(self):
        if self.args.poll_interval <= 0:
            await self.stop_event.wait()
            return
        while not self.stop_event.is_set():
            client = None
            try:
                async with self.request_lock:
                    await self._connect_ble()
                    client = self.client
                    if not self.args.keep_connected:
                        await self._disconnect_ble()
                if self.args.keep_connected:
                    await self._connected_loop(client)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.log(f"BLE session failed: {type(exc).__name__}: {exc}")
                self._publish("error", f"{type(exc).__name__}: {exc}", retain=False)
            finally:
                async with self.request_lock:
                    if client is not None and self.client is client:
                        await self._disconnect_ble()
            await asyncio.sleep(self.args.poll_interval)

    async def _connect_ble(self, load_programs=True):
        if self.client and self.client.is_connected:
            return
        if self.client is not None:
            await self._disconnect_ble()
        try:
            await self._open_ble_client()
            client = self.client
            if client is None or self.stop_event.is_set():
                raise RuntimeError("MQTT bridge is stopping")
            await client.start_notify(CHAR_STATUS, self._on_status_notify)
            if not client.is_connected:
                raise RuntimeError("BLE link closed during setup")
            self._set_ble_state("connected")
            await self._poll_status()
            if load_programs:
                await self._poll_programs()
        except (Exception, asyncio.CancelledError):
            await self._disconnect_ble()
            raise

    async def _open_ble_client(self):
        if self.stop_event.is_set():
            raise RuntimeError("MQTT bridge is stopping")
        self._set_ble_state("scanning")
        mac = self.args.mac or load_saved_mac()
        if self.last_device is not None:
            try:
                self.device = self.last_device
                self._set_ble_state("connecting")
                self.client = self.ble_backend.create_client(
                    self.device,
                    timeout=self.args.ble_connect_timeout,
                    disconnected_callback=self._on_ble_disconnected,
                )
                await self.client.connect()
            except Exception as exc:  # noqa: BLE001
                self.log(f"Cached BLE connection failed: {exc}; scanning again")
                await self._disconnect_ble()

        if self.client is None:
            if self.stop_event.is_set():
                raise RuntimeError("MQTT bridge is stopping")
            self._set_ble_state("scanning")
            self.device = await self.ble_backend.find_device(self.args.scan_time, mac=mac)
            if self.device is None:
                raise RuntimeError("Controller not found; press a controller button to wake it")
            self.last_device = self.device
            self._set_ble_state("connecting")
            last_error = None
            for attempt in range(2):
                if self.stop_event.is_set():
                    raise RuntimeError("MQTT bridge is stopping")
                self.client = self.ble_backend.create_client(
                    self.device,
                    timeout=self.args.ble_connect_timeout,
                    disconnected_callback=self._on_ble_disconnected,
                )
                try:
                    await self.client.connect()
                    break
                except Exception as exc:  # noqa: BLE001
                    last_error = exc
                    await self._disconnect_ble()
                    if attempt == 0:
                        self.log("BLE connect timed out/failed; retrying the discovered device...")
            else:
                assert last_error is not None
                raise last_error

    async def _disconnect_ble(self):
        client, self.client = self.client, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception as exc:  # noqa: BLE001
                self.log(f"BLE disconnect failed: {exc}")
        self._set_ble_state("disconnected")

    def _on_ble_disconnected(self, client):
        self.loop.call_soon_threadsafe(self._handle_ble_disconnected, client)

    def _handle_ble_disconnected(self, client):
        if self.client is client and not client.is_connected:
            self.log("BLE link was closed")
            self._set_ble_state("disconnected")

    def _reset_idle_disconnect(self):
        if self.idle_disconnect_task is not None:
            self.idle_disconnect_task.cancel()
            self.idle_disconnect_task = None

    def _arm_idle_disconnect(self):
        if self.args.keep_connected:
            return
        self._reset_idle_disconnect()
        self.idle_disconnect_task = asyncio.create_task(self._disconnect_after_idle())
        if self.client and self.client.is_connected:
            self.log(f"BLE idle disconnect scheduled in {self.args.idle_grace:.0f}s")

    async def _disconnect_after_idle(self):
        try:
            deadline = self.loop.time() + self.args.idle_grace
            while self.client is not None:
                remaining = deadline - self.loop.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(BLE_IDLE_KEEPALIVE_INTERVAL, remaining))
                async with self.request_lock:
                    if self.client is not None and self.client.is_connected and self.loop.time() < deadline:
                        await self._poll_status()
            async with self.request_lock:
                if self.client is not None:
                    self.log(f"BLE idle for {self.args.idle_grace:.0f}s; disconnecting")
                    await self._disconnect_ble()
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001
            self.log(f"BLE keepalive failed: {type(exc).__name__}: {exc}")
            await self._disconnect_ble()

    async def _connected_loop(self, client):
        while not self.stop_event.is_set():
            async with self.request_lock:
                if self.client is not client or not client.is_connected:
                    return
                await self._poll_status()
            await asyncio.sleep(self.args.poll_interval)

    async def _ensure_ble_connected(self, load_programs=False):
        if self.client and self.client.is_connected:
            return
        await self._connect_ble(load_programs=load_programs)

    def _on_status_notify(self, _sender, data):
        self.status = bytes(data)
        self.status_event.set()
        self._publish_status(self.status)

    async def _poll_status(self):
        async with self.command_lock:
            client = self.client
            if client is None or not client.is_connected:
                raise RuntimeError("BLE link is disconnected")
            self.status_event.clear()
            await client.write_gatt_char(CHAR_POLL, STATUS_POLL, response=True)
            try:
                await asyncio.wait_for(self.status_event.wait(), timeout=1.0)
                value = self.status
            except asyncio.TimeoutError:
                value = bytes(await client.read_gatt_char(CHAR_STATUS))
            if value is not None and any(value):
                self.status = value
        self._publish_status(self.status)

    def _publish_status(self, value):
        if not value or not any(value):
            return
        zone_times = decode_active_zones(value)
        if zone_times == []:
            self.active_zone = None
            self.active_zones = []
            self.remaining_by_zone = {}
            self.remaining_seconds = 0
        elif zone_times is not None:
            self.remaining_by_zone = dict(zone_times)
            self.active_zones = [zone for zone, seconds in self.remaining_by_zone.items() if seconds > 0]
            if self.active_zones:
                self.active_zone = self.active_zones[0]
                self.remaining_seconds = self.remaining_by_zone[self.active_zone]
            else:
                self.active_zone = None
                self.remaining_seconds = 0
        else:
            self.log(f"Ignoring invalid status frame zone byte 0x{value[0]:02x}")
            self._publish("status", "unknown")
            self._publish("active_zone", 0)
            self._publish("active_zones", "[]")
            self._publish("error", f"Invalid status frame: 0x{value[0]:02x}", retain=False)
            return
        self.last_status_at = time.monotonic()
        active = self.active_zone
        self._publish("status", "idle" if not self.active_zones else "running")
        self._publish("active_zone", active or 0)
        self._publish("active_zones", json.dumps(self.active_zones))
        for zone in range(1, ZONE_COUNT + 1):
            zone_remaining = self.remaining_by_zone.get(zone, 0)
            is_active = zone in self.active_zones and zone_remaining > 0
            self._publish(f"zone/{zone}/state", "ON" if is_active else "OFF")
            self._publish(f"zone/{zone}/remaining", zone_remaining if is_active else 0)
        seasonal_percent = decode_seasonal_percent(value)
        if seasonal_percent is not None:
            self.seasonal_percent = seasonal_percent
            self.seasonal_enabled = seasonal_percent != SEASONAL_DISABLED_PERCENT
            if self.pending_seasonal_percent is None:
                self._publish("device/seasonal", self.seasonal_percent)
                self._publish("device/seasonal/enabled", "ON" if self.seasonal_enabled else "OFF")
        battery = decode_battery_status(value)
        if battery is not None:
            level, input_volts, threshold, is_low = battery
            self._publish("battery/raw", level)
            self._publish("battery/low", "ON" if is_low else "OFF")
            self._publish("battery/input_voltage", input_volts)
            self._publish(
                "battery/details",
                json.dumps(
                    {
                        "input_voltage_class": input_volts,
                        "low_threshold": threshold,
                    }
                ),
            )
        details = decode_device_status_details(value)
        if details is not None:
            self.rainoff_days = details["rainoff_days"]
            if self.pending_rainoff_days is None:
                self._publish("device/rainoff", self.rainoff_days)
            self._publish("device/valve_count", details["valve_count"])
            self._publish("device/supply_type", details["supply_type"])
            self._publish("device/firmware_version", details["firmware_version"])
            self._publish("device/signal_strength", details["signal_strength"])
            for flag in ("sensor_wet", "master_open", "fertilizer", "ac_present"):
                self._publish(f"device/{flag}", "ON" if details[flag] else "OFF")
        self._publish("last_update", utc_now())
        self._publish("error", "", retain=True)

    async def _poll_programs(self):
        async with self.command_lock:
            client = self.client
            for zone in range(1, ZONE_COUNT + 1):
                if client is None or not client.is_connected:
                    raise RuntimeError("BLE link is disconnected")
                record = await read_schedule(client, zone, display=False)
                if not client.is_connected:
                    raise RuntimeError("BLE link closed while reading programs")
                if is_schedule_record(record, zone):
                    self.programs[zone] = record
                    self._publish_program(zone, record)

    async def _handle_mqtt(self, topic, payload):
        text = payload.decode("utf-8").strip()
        retain_ble = False
        suffix = topic[len(self.prefix) + 1 :].split("/") if topic.startswith(f"{self.prefix}/") else []
        async with self.request_lock:
            if topic == self.topic("device/seasonal/set"):
                self._set_pending_seasonal_percent(text)
                return
            if topic == self.topic("device/seasonal/enabled/set"):
                self._set_pending_seasonal_disabled(text)
                return
            if topic == self.topic("device/rainoff/set"):
                self._set_pending_rainoff(text)
                return
            if topic == self.topic("device/program/discard"):
                self._discard_pending_device_settings()
                return
            if topic == self.topic("device/program/commit") and not self._has_pending_device_settings():
                self.log("Device settings have no pending changes")
                return
            if len(suffix) == 4 and suffix[:1] == ["zone"] and suffix[2:] == ["manual_duration", "set"]:
                self._set_manual_duration(int(suffix[1]), text)
                return
            if len(suffix) == 4 and suffix[:1] == ["zone"] and suffix[2:] == ["program", "discard"]:
                self._discard_pending_program(int(suffix[1]))
                return
            if (
                len(suffix) == 6
                and suffix[:1] == ["zone"]
                and suffix[2:5] == ["program", "pending", "duration"]
                and suffix[5] == "set"
            ):
                self._set_pending_duration(int(suffix[1]), text)
                return
            if (
                len(suffix) == 7
                and suffix[:1] == ["zone"]
                and suffix[2:5] == ["program", "pending", "day"]
                and suffix[6] == "set"
            ):
                self._set_pending_day(int(suffix[1]), suffix[5], text)
                return
            if (
                len(suffix) == 8
                and suffix[:1] == ["zone"]
                and suffix[2:5] == ["program", "pending", "window"]
                and suffix[7] == "set"
            ):
                self._set_pending_window_value(int(suffix[1]), int(suffix[5]), suffix[6], text)
                return
            if (
                len(suffix) == 4
                and suffix[:1] == ["zone"]
                and suffix[2:] == ["program", "commit"]
                and not self._has_pending_program_changes(int(suffix[1]))
            ):
                self.log(f"Zone {suffix[1]} has no pending program changes")
                return

            if not self.args.keep_connected:
                self._reset_idle_disconnect()
            try:
                await self._ensure_ble_connected()
                if topic == self.topic("refresh"):
                    await self._poll_status()
                    await self._poll_programs()
                    self.log("Controller status and programs refreshed")
                    return
                if topic == self.topic("device/program/commit"):
                    await self._commit_pending_device_settings()
                    retain_ble = True
                    return
                parts = topic.split("/")
                if len(parts) >= 3 and parts[-1] == "set" and parts[-2].isdigit():
                    zone = int(parts[-2])
                    if parts[-3] == "zone":
                        await self._set_zone(zone, text)
                        retain_ble = True
                        return
                if len(parts) >= 4 and parts[-2:] == ["program", "set"]:
                    zone = int(parts[-3])
                    await self._set_program(zone, text)
                    retain_ble = True
                    return
                if len(suffix) == 4 and suffix[:1] == ["zone"] and suffix[2:] == ["program", "commit"]:
                    await self._commit_pending_program(int(suffix[1]))
                    retain_ble = True
                    return
            finally:
                if not self.args.keep_connected and not self.stop_event.is_set():
                    if retain_ble:
                        self._arm_idle_disconnect()
                    else:
                        await self._disconnect_ble()

    async def _set_zone(self, zone, value):
        payload, minutes = build_zone_command_payload(
            zone, value, self.manual_durations.get(zone, DEFAULT_MANUAL_DURATION)
        )
        if minutes is not None:
            self.log(f"Zone {zone} manual watering requested for {minutes} minutes")
        async with self.command_lock:
            await self._write_ble_command(CHAR_VALVE, payload, f"ZONE {zone} {value}")
        await asyncio.sleep(1.0)
        await self._poll_status()

    async def _write_ble_command(self, characteristic, payload, label):
        if self.ble_backend.name == "esphome":
            # A lost acknowledgement does not mean the controller missed the write.
            await self.client.write_gatt_char(characteristic, payload, response=True)
            return True
        return await write_char(self.client, characteristic, payload, label)

    def _set_manual_duration(self, zone, value):
        if not 1 <= zone <= ZONE_COUNT:
            raise ValueError("zone must be 1-4")
        minutes = int(value)
        if not 1 <= minutes <= 255:
            raise ValueError("manual duration must be 1-255 minutes")
        self.manual_durations[zone] = minutes
        self._publish(f"zone/{zone}/manual_duration", minutes)
        self.log(f"Zone {zone} manual duration set to {minutes} minutes")

    async def _set_program(self, zone, text):
        if not 1 <= zone <= ZONE_COUNT:
            raise ValueError("zone must be 1-4")
        try:
            changes = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"program command must be JSON: {exc}") from exc
        if not isinstance(changes, dict):
            raise TypeError("program command must be a JSON object")
        raw_record = changes.get("record")
        if raw_record is not None:
            try:
                updated = bytes.fromhex(str(raw_record))
            except ValueError as exc:
                raise ValueError("program record must be hexadecimal") from exc
            async with self.command_lock:
                await self._save_program(zone, updated)
            return
        async with self.command_lock:
            record = self.programs.get(zone)
            if record is None:
                record = await read_schedule(self.client, zone, display=False)
            if not is_schedule_record(record, zone):
                raise RuntimeError(f"could not read zone {zone} program")
            await self._save_program(zone, apply_program_changes(record, changes))

    async def _set_http_program(self, zone, changes):
        async with self.request_lock:
            if not self.args.keep_connected:
                self._reset_idle_disconnect()
            confirmed = None
            try:
                await self._ensure_ble_connected()
                async with self.command_lock:
                    record = await read_schedule(self.client, zone, display=False)
                    if not is_schedule_record(record, zone):
                        raise RuntimeError(f"could not read zone {zone} program")
                    was_cyclic = bool(record[4] & 0x80)
                    cyclic = "weekdays" not in changes and bool(changes.get("days", record[4]) & 0x80)
                    if not cyclic and changes.keys() & {"cadence", "start_in"}:
                        raise ValueError("cadence and start_in require cyclic mode")
                    for edit in changes.get("windows", [changes]):
                        position = 5 + (edit.get("window", 1) - 1) * 2
                        if "minute" in edit and "hour" not in edit and record[position] == 0xFF:
                            raise ValueError("setting a time on a disabled window requires an hour")
                    updated = apply_program_changes(record, changes)
                    if not was_cyclic and not cyclic:
                        # Only a transition to weekly requires rewriting the internal bytes.
                        updated = updated[:11] + record[11:15] + updated[15:]
                    confirmed = await self._save_program(zone, updated, settings=http_program_settings)
                return confirmed
            finally:
                if not self.args.keep_connected and not self.stop_event.is_set():
                    if confirmed is not None:
                        self._arm_idle_disconnect()
                    else:
                        await self._disconnect_ble()

    async def _save_program(self, zone, updated, settings=None):
        validate_schedule_record(updated, zone)
        if not await self._write_ble_command(CHAR_COMMAND, updated, f"SAVE zone {zone} schedule"):
            raise RuntimeError(REPAIR_HINT)
        confirmed = await self._confirm_program_save(zone, updated, settings)
        self.programs[zone] = confirmed
        self._publish_program(zone, confirmed)
        return confirmed

    def _set_pending_seasonal_percent(self, value):
        value = int(value)
        if not 0 <= value <= 250 or value % 10:
            raise ValueError("seasonal adjustment must be 0-250 in 10% increments")
        self.pending_seasonal_percent = value if value != self.seasonal_percent else None
        self._publish("device/seasonal", value)
        self._publish("device/seasonal/enabled", "OFF" if value == SEASONAL_DISABLED_PERCENT else "ON")
        self._publish_pending_device_flag()
        self.log(f"Seasonal adjustment pending: {value}%")

    def _set_pending_seasonal_disabled(self, value):
        normalized = str(value).strip().upper()
        if normalized in ("OFF", "FALSE", "0"):
            self._set_pending_seasonal_percent(SEASONAL_DISABLED_PERCENT)
            return
        if normalized not in ("ON", "TRUE", "1"):
            raise ValueError("seasonal enabled accepts OFF only")
        self._publish_device_setting_states()
        self.log("Seasonal adjustment can only be enabled by setting a non-100% adjustment")

    def _set_pending_rainoff(self, value):
        value = int(value)
        if not 0 <= value <= 255:
            raise ValueError("rain-off days must be 0-255")
        self.pending_rainoff_days = value if value != self.rainoff_days else None
        self._publish("device/rainoff", value)
        self._publish_pending_device_flag()
        self.log(f"Rain off pending: {value} days")

    def _has_pending_device_settings(self):
        return self.pending_seasonal_percent is not None or self.pending_rainoff_days is not None

    def _publish_pending_device_flag(self):
        self._publish("device/program/pending", "ON" if self._has_pending_device_settings() else "OFF")

    def _publish_device_setting_states(self):
        seasonal = self.pending_seasonal_percent if self.pending_seasonal_percent is not None else self.seasonal_percent
        rainoff = self.pending_rainoff_days if self.pending_rainoff_days is not None else self.rainoff_days
        self._publish("device/seasonal", seasonal)
        self._publish("device/seasonal/enabled", "OFF" if seasonal == SEASONAL_DISABLED_PERCENT else "ON")
        self._publish("device/rainoff", rainoff)
        self._publish_pending_device_flag()

    def _discard_pending_device_settings(self):
        had_changes = self._has_pending_device_settings()
        self.pending_seasonal_percent = None
        self.pending_rainoff_days = None
        self._publish_device_setting_states()
        self.log(f"Pending device settings {'discarded' if had_changes else 'already clear'}")

    async def _commit_pending_device_settings(self):
        seasonal_changed = self.pending_seasonal_percent is not None
        seasonal = self.pending_seasonal_percent if self.pending_seasonal_percent is not None else self.seasonal_percent

        async with self.command_lock:
            if seasonal_changed:
                await self._write_ble_command(CHAR_VALVE, build_seasonal_payload(seasonal), f"SEASONAL {seasonal}%")
            if self.pending_rainoff_days is not None:
                await self._write_ble_command(
                    CHAR_VALVE,
                    build_rainoff_payload(self.pending_rainoff_days),
                    f"RAIN OFF {self.pending_rainoff_days} days",
                )

        if seasonal_changed:
            self.seasonal_percent = seasonal
            self.seasonal_enabled = seasonal != SEASONAL_DISABLED_PERCENT
        if self.pending_rainoff_days is not None:
            self.rainoff_days = self.pending_rainoff_days
        self.pending_seasonal_percent = None
        self.pending_rainoff_days = None
        self._publish_device_setting_states()
        self.log("Pending device settings committed")

    def _set_pending_window_value(self, zone, window, field, value):
        if not 1 <= zone <= ZONE_COUNT:
            raise ValueError("zone must be 1-4")
        if not 1 <= window <= 4:
            raise ValueError("window must be 1-4")
        self._capture_pending_program_baseline(zone)
        if field == "enabled":
            normalized = str(value).strip().upper()
            if normalized not in ("ON", "OFF", "TRUE", "FALSE", "1", "0"):
                raise ValueError("window enabled must be ON or OFF")
            value = normalized in ("ON", "TRUE", "1")
            published_value = "ON" if value else "OFF"
        else:
            maximum = {"hour": 23, "minute": 59}.get(field)
            if maximum is None:
                raise ValueError("pending window field must be enabled, hour, or minute")
            value = int(value)
            if not 0 <= value <= maximum:
                raise ValueError(f"window {field} must be 0-{maximum}")
            published_value = value
        changes = self.pending_window_changes.setdefault(zone, {})
        changes[(window, field)] = value
        self._prune_pending_program_changes(zone)
        self._publish(f"zone/{zone}/program/pending/window/{window}/{field}", published_value)
        self._publish_pending_program_flag(zone)
        self.log(f"Zone {zone} window {window} {field} pending: {published_value}")

    def _set_pending_duration(self, zone, value):
        if not 1 <= zone <= ZONE_COUNT:
            raise ValueError("zone must be 1-4")
        value = int(value)
        if not 0 <= value <= 600:
            raise ValueError("program duration must be 0-600")
        self._capture_pending_program_baseline(zone)
        self.pending_duration_changes[zone] = value
        self._prune_pending_program_changes(zone)
        self._publish(f"zone/{zone}/program/pending/duration", value)
        self._publish_pending_program_flag(zone)
        self.log(f"Zone {zone} duration pending: {value} minutes")

    def _set_pending_day(self, zone, day, value):
        if not 1 <= zone <= ZONE_COUNT:
            raise ValueError("zone must be 1-4")
        day = day.lower()
        if day not in WEEKDAY_SLUGS:
            raise ValueError(f"unknown weekday: {day}")
        normalized = str(value).strip().upper()
        if normalized not in ("ON", "OFF", "TRUE", "FALSE", "1", "0"):
            raise ValueError("weekday enabled must be ON or OFF")
        enabled = normalized in ("ON", "TRUE", "1")
        self._capture_pending_program_baseline(zone)
        self.pending_day_changes.setdefault(zone, {})[day] = enabled
        self._prune_pending_program_changes(zone)
        self._publish(f"zone/{zone}/program/pending/day/{day}", "ON" if enabled else "OFF")
        self._publish_pending_program_flag(zone)
        self.log(f"Zone {zone} {day} pending: {'ON' if enabled else 'OFF'}")

    def _prune_pending_program_changes(self, zone):
        record = self.pending_program_baselines.get(zone)
        if record is None:
            return
        if self.pending_duration_changes.get(zone) == record[1] * 60 + record[2]:
            self.pending_duration_changes.pop(zone, None)
        days = self.pending_day_changes.get(zone, {})
        for bit, day in enumerate(WEEKDAY_SLUGS):
            if day in days and days[day] == bool(record[4] & (1 << bit)):
                days.pop(day)
        if not days:
            self.pending_day_changes.pop(zone, None)
        windows = self.pending_window_changes.get(zone, {})
        for window, position in enumerate((5, 7, 9, 11), 1):
            enabled = record[position] != 0xFF
            actual = {
                "enabled": enabled,
                "hour": record[position] if enabled else 0,
                "minute": record[position + 1] if enabled else 0,
            }
            for field, value in actual.items():
                key = (window, field)
                if key in windows and windows[key] == value:
                    windows.pop(key)
        if not windows:
            self.pending_window_changes.pop(zone, None)
        if not self._has_pending_program_changes(zone):
            self.pending_program_baselines.pop(zone, None)

    def _has_pending_program_changes(self, zone):
        return (
            bool(self.pending_day_changes.get(zone))
            or zone in self.pending_duration_changes
            or bool(self.pending_window_changes.get(zone))
        )

    def _publish_pending_program_flag(self, zone):
        self._publish(f"zone/{zone}/program/pending", "ON" if self._has_pending_program_changes(zone) else "OFF")

    def _capture_pending_program_baseline(self, zone):
        if zone not in self.pending_program_baselines:
            self.pending_program_baselines[zone] = self.programs.get(zone)

    def _discard_pending_program(self, zone):
        if not 1 <= zone <= ZONE_COUNT:
            raise ValueError("zone must be 1-4")
        had_changes = self._has_pending_program_changes(zone)
        baseline = self.pending_program_baselines.pop(zone, None)
        self.pending_day_changes.pop(zone, None)
        self.pending_duration_changes.pop(zone, None)
        self.pending_window_changes.pop(zone, None)
        record = baseline or self.programs.get(zone)
        if record is not None:
            self._publish_pending_program_states(zone, record)
        else:
            self._clear_pending_program_states(zone)
        self._publish_pending_program_flag(zone)
        self.log(f"Zone {zone} pending program changes {'discarded' if had_changes else 'already clear'}")

    async def _commit_pending_program(self, zone):
        changes = self.pending_window_changes.get(zone, {})
        if not self._has_pending_program_changes(zone):
            self.log(f"Zone {zone} has no pending program changes")
            return
        windows = []
        for window in range(1, 5):
            window_changes = {
                field: changes[(window, field)] for field in ("enabled", "hour", "minute") if (window, field) in changes
            }
            if window_changes:
                windows.append({"window": window, **window_changes})
        program_changes = {"windows": windows}
        if zone in self.pending_day_changes:
            program_changes["weekdays"] = self.pending_day_changes[zone]
        if zone in self.pending_duration_changes:
            program_changes["duration"] = self.pending_duration_changes[zone]
        await self._set_program(zone, json.dumps(program_changes))
        self.pending_program_baselines.pop(zone, None)
        self.pending_day_changes.pop(zone, None)
        self.pending_duration_changes.pop(zone, None)
        self.pending_window_changes.pop(zone, None)
        record = self.programs.get(zone)
        if record is not None:
            self._publish_pending_program_states(zone, record)
        self._publish_pending_program_flag(zone)
        self.log(f"Zone {zone} pending program changes committed")

    async def _confirm_program_save(self, zone, requested, settings=None):
        expected = settings(requested) if settings else requested[:15]
        for _attempt in range(10):
            await asyncio.sleep(0.6)
            confirmed = await read_schedule(self.client, zone, display=False)
            if not is_schedule_record(confirmed, zone):
                continue
            actual = settings(confirmed) if settings else confirmed[:15]
            if actual == expected:
                return confirmed
        raise RuntimeError(f"Zone {zone} schedule was not accepted by the controller")

    def _publish_program(self, zone, record):
        days = record[4]
        payload = {
            "zone": zone,
            "record": record.hex(),
            "duration_minutes": record[1] * 60 + record[2],
            "mode": "cyclic" if days & 0x80 else "weekly",
            "days_mask": days & 0x7F,
            "start_hour": record[5],
            "start_minute": record[6],
            "windows": [
                {
                    "enabled": record[pos] != 0xFF,
                    "hour": None if record[pos] == 0xFF else record[pos],
                    "minute": None if record[pos] == 0xFF else record[pos + 1],
                }
                for pos in (5, 7, 9, 11)
            ],
        }
        if days & 0x80:
            payload["start_in_days"] = max(0, record[13] - 0x80)
            payload["cadence_days"] = max(0, record[14] - 0xC0)
        next_run = self._next_program_run(record)
        payload["mode"] = payload["mode"] if next_run else "off"
        self._publish(f"zone/{zone}/program/details", json.dumps(payload))
        self._publish(f"zone/{zone}/program", payload["mode"])
        self._publish(f"zone/{zone}/program/duration", payload["duration_minutes"])
        self._publish(f"zone/{zone}/program/next_run", next_run.isoformat() if next_run else "off")
        self._publish_pending_program_states(zone, record)

    def _publish_pending_program_states(self, zone, record):
        day_changes = self.pending_day_changes.get(zone, {})
        days_mask = record[4] & 0x7F
        for bit, day in enumerate(WEEKDAY_SLUGS):
            enabled = day_changes.get(day, bool(days_mask & (1 << bit)))
            self._publish(f"zone/{zone}/program/pending/day/{day}", "ON" if enabled else "OFF")
        duration = self.pending_duration_changes.get(zone, record[1] * 60 + record[2])
        self._publish(f"zone/{zone}/program/pending/duration", duration)
        changes = self.pending_window_changes.get(zone, {})
        for window, position in enumerate((5, 7, 9, 11), 1):
            enabled = record[position] != 0xFF
            actual = {
                "enabled": enabled,
                "hour": record[position] if enabled else 0,
                "minute": record[position + 1] if enabled else 0,
            }
            for field in ("enabled", "hour", "minute"):
                value = changes.get((window, field), actual[field])
                if field == "enabled":
                    value = "ON" if value else "OFF"
                self._publish(f"zone/{zone}/program/pending/window/{window}/{field}", value)
        self._publish_pending_program_flag(zone)

    def _clear_pending_program_states(self, zone):
        for day in WEEKDAY_SLUGS:
            self._publish(f"zone/{zone}/program/pending/day/{day}", "")
        self._publish(f"zone/{zone}/program/pending/duration", "")
        for window in range(1, 5):
            for field in ("enabled", "hour", "minute"):
                self._publish(f"zone/{zone}/program/pending/window/{window}/{field}", "")
        self._publish_pending_program_flag(zone)

    def _next_program_run(self, record):
        now = datetime.now().astimezone().replace(second=0, microsecond=0)
        if record[4] & 0x80:
            hour, minute = record[5], record[6]
            if hour == 0xFF or hour > 23 or minute > 59:
                return None
            start_time = now.replace(hour=hour, minute=minute)
            offset = max(0, record[13] - 0x80)
            cadence = max(1, record[14] - 0xC0)
            candidate = start_time + timedelta(days=offset)
            while candidate <= now:
                candidate += timedelta(days=cadence)
            return candidate

        candidates = []
        for pos in (5, 7, 9, 11):
            hour, minute = record[pos], record[pos + 1]
            if hour == 0xFF or hour > 23 or minute > 59:
                continue
            start_time = now.replace(hour=hour, minute=minute)
            for day_offset in range(8):
                candidate = start_time + timedelta(days=day_offset)
                sunday_first = (candidate.weekday() + 1) % 7
                if record[4] & (1 << sunday_first) and candidate > now:
                    candidates.append(candidate)
        return min(candidates) if candidates else None

    def _publish_discovery(self):
        device = {
            "identifiers": [self.prefix],
            "name": "Galcon GL6100",
            "manufacturer": "Galcon",
            "model": "GL6100",
            "sw_version": APP_VERSION,
            "configuration_url": f"https://github.com/{GITHUB_REPO}",
        }
        self._discovery(
            "binary_sensor",
            "connection",
            "Connection",
            "ble",
            None,
            {"payload_on": "connected", "payload_off": "disconnected"},
            device,
        )
        self._discovery("sensor", "status", "Status", "status", "status", {}, device)
        self._discovery("sensor", "active_zones", "Active zones", "active_zones", None, {"icon": "mdi:valve"}, device)
        self._discovery("sensor", "last_update", "Last update", "last_update", "last_update", {}, device)
        self._discovery(
            "sensor",
            "battery_raw",
            "Battery raw level",
            "battery/raw",
            None,
            {
                "icon": "mdi:battery",
                "unit_of_measurement": "counts",
                "state_class": "measurement",
                "entity_category": "diagnostic",
                "json_attributes_topic": self.topic("battery/details"),
            },
            device,
        )
        self._discovery(
            "binary_sensor",
            "battery_low",
            "Battery low",
            "battery/low",
            None,
            {"device_class": "battery", "payload_on": "ON", "payload_off": "OFF", "entity_category": "diagnostic"},
            device,
        )
        self._discovery(
            "sensor",
            "battery_input_voltage",
            "Controller input class",
            "battery/input_voltage",
            None,
            {"device_class": "voltage", "unit_of_measurement": "V", "entity_category": "diagnostic"},
            device,
        )
        self._discovery(
            "sensor",
            "valve_count",
            "Valve count",
            "device/valve_count",
            None,
            {"icon": "mdi:valve", "entity_category": "diagnostic"},
            device,
        )
        self._discovery(
            "sensor",
            "supply_type",
            "Controller supply type",
            "device/supply_type",
            None,
            {"icon": "mdi:current-dc", "entity_category": "diagnostic"},
            device,
        )
        self._discovery(
            "sensor",
            "firmware_version",
            "Status byte 14",
            "device/firmware_version",
            None,
            {"icon": "mdi:chip", "entity_category": "diagnostic", "enabled_by_default": False},
            device,
        )
        self._discovery(
            "sensor",
            "signal_strength",
            "Controller signal strength",
            "device/signal_strength",
            None,
            {
                "device_class": "signal_strength",
                "unit_of_measurement": "dBm",
                "state_class": "measurement",
                "entity_category": "diagnostic",
            },
            device,
        )
        for object_id, name, icon, device_class in (
            ("sensor_wet", "Sensor wet", "mdi:water", "moisture"),
            ("master_open", "Master valve open", "mdi:valve-open", None),
            ("fertilizer", "Fertilizer active", "mdi:sprout", None),
            ("ac_present", "AC status flag", "mdi:power-plug", None),
        ):
            fields = {
                "icon": icon,
                "entity_category": "diagnostic",
                "enabled_by_default": False,
                "payload_on": "ON",
                "payload_off": "OFF",
            }
            if device_class is not None:
                fields["device_class"] = device_class
            self._discovery("binary_sensor", object_id, name, f"device/{object_id}", None, fields, device)
        self._discovery(
            "button",
            "refresh",
            "Update Status",
            None,
            "refresh",
            {"icon": "mdi:refresh"},
            device,
            payload_press="refresh",
        )
        for zone in range(1, ZONE_COUNT + 1):
            zd = {**device, "identifiers": [f"{self.prefix}_zone_{zone}"], "name": f"Galcon GL6100 Zone {zone}"}
            self._discovery(
                "switch",
                f"zone_{zone}",
                f"Zone {zone}",
                f"zone/{zone}/state",
                f"zone/{zone}/set",
                {},
                zd,
                payload_on="ON",
                payload_off="OFF",
            )
            self._discovery(
                "number",
                f"zone_{zone}_manual_duration",
                f"Zone {zone} manual duration",
                f"zone/{zone}/manual_duration",
                f"zone/{zone}/manual_duration/set",
                {"min": 1, "max": 255, "step": 1, "mode": "box", "unit_of_measurement": "min"},
                zd,
            )
            self._publish(f"zone/{zone}/manual_duration", self.manual_durations[zone])
            self._discovery(
                "sensor",
                f"zone_{zone}_remaining",
                f"Zone {zone} remaining",
                f"zone/{zone}/remaining",
                f"zone/{zone}/remaining",
                {"unit_of_measurement": "s"},
                zd,
            )
            self._discovery(
                "sensor",
                f"zone_{zone}_program",
                f"Zone {zone} program",
                f"zone/{zone}/program",
                None,
                {"icon": "mdi:calendar-clock", "json_attributes_topic": self.topic(f"zone/{zone}/program/details")},
                zd,
            )
            self._discovery(
                "binary_sensor",
                f"zone_{zone}_program_pending",
                "Pending program changes",
                f"zone/{zone}/program/pending",
                None,
                {"icon": "mdi:content-save-alert", "payload_on": "ON", "payload_off": "OFF"},
                zd,
            )
            self._publish_pending_program_flag(zone)
            self._discovery(
                "number",
                f"zone_{zone}_program_duration",
                f"Zone {zone} program duration",
                f"zone/{zone}/program/pending/duration",
                f"zone/{zone}/program/pending/duration/set",
                {"min": 0, "max": 600, "step": 1, "mode": "box", "unit_of_measurement": "min"},
                zd,
            )
            self._publish(f"zone/{zone}/program/pending/duration", "")
            self.mqtt.publish(
                f"homeassistant/sensor/{self.prefix}/zone_{zone}_program_duration/config", "", qos=1, retain=True
            )
            self._discovery(
                "sensor",
                f"zone_{zone}_program_next_run",
                f"Zone {zone} next run",
                f"zone/{zone}/program/next_run",
                None,
                {"device_class": "timestamp", "icon": "mdi:calendar-clock"},
                zd,
            )
            self._discovery(
                "button",
                f"zone_{zone}_program_commit",
                "Apply program changes",
                None,
                f"zone/{zone}/program/commit",
                {"icon": "mdi:content-save"},
                zd,
                payload_press="commit",
            )
            self._discovery(
                "button",
                f"zone_{zone}_program_discard",
                "Discard pending changes",
                None,
                f"zone/{zone}/program/discard",
                {"icon": "mdi:undo-variant"},
                zd,
                payload_press="discard",
            )
            for day in WEEKDAY_SLUGS:
                pending_day = f"zone/{zone}/program/pending/day/{day}"
                self._discovery(
                    "switch",
                    f"zone_{zone}_day_{day}",
                    day.title(),
                    pending_day,
                    f"{pending_day}/set",
                    {"icon": "mdi:calendar-week"},
                    zd,
                    payload_on="ON",
                    payload_off="OFF",
                )
                self._publish(pending_day, "")
            for window in range(1, 5):
                pending = f"zone/{zone}/program/pending/window/{window}"
                self._discovery(
                    "switch",
                    f"zone_{zone}_window_{window}_enabled",
                    f"Window {window}",
                    f"{pending}/enabled",
                    f"{pending}/enabled/set",
                    {"icon": "mdi:calendar-clock"},
                    zd,
                    payload_on="ON",
                    payload_off="OFF",
                )
                self._publish(f"{pending}/enabled", "")
                for field, maximum in (("hour", 23), ("minute", 59)):
                    self._discovery(
                        "number",
                        f"zone_{zone}_window_{window}_{field}",
                        f"Window {window} {field}",
                        f"{pending}/{field}",
                        f"{pending}/{field}/set",
                        {"min": 0, "max": maximum, "step": 1, "mode": "box"},
                        zd,
                    )
                    self._publish(f"{pending}/{field}", "")
        self._discovery(
            "number",
            "seasonal",
            "Seasonal adjustment",
            "device/seasonal",
            "device/seasonal/set",
            {"min": 0, "max": 250, "step": 10, "unit_of_measurement": "%"},
            device,
        )
        self._discovery(
            "switch",
            "seasonal_enabled",
            "Seasonal adjustment enabled",
            "device/seasonal/enabled",
            "device/seasonal/enabled/set",
            {"icon": "mdi:percent"},
            device,
            payload_on="ON",
            payload_off="OFF",
        )
        self.mqtt.publish(f"homeassistant/binary_sensor/{self.prefix}/seasonal_enabled/config", "", qos=1, retain=True)
        self._discovery(
            "number",
            "rainoff",
            "Rain off",
            "device/rainoff",
            "device/rainoff/set",
            {"min": 0, "max": 255, "step": 1, "unit_of_measurement": "d"},
            device,
        )
        self._discovery(
            "binary_sensor",
            "device_program_pending",
            "Pending device changes",
            "device/program/pending",
            None,
            {"icon": "mdi:content-save-alert", "payload_on": "ON", "payload_off": "OFF"},
            device,
        )
        self._discovery(
            "button",
            "device_program_commit",
            "Apply device settings",
            None,
            "device/program/commit",
            {"icon": "mdi:content-save-check"},
            device,
            payload_press="commit",
        )
        self._discovery(
            "button",
            "device_program_discard",
            "Discard device changes",
            None,
            "device/program/discard",
            {"icon": "mdi:undo-variant"},
            device,
            payload_press="discard",
        )
        self._publish_device_setting_states()
        # Clear the old single-zone entity from brokers that retained it.
        self.mqtt.publish(f"homeassistant/sensor/{self.prefix}/active_zone/config", "", qos=1, retain=True)

    def _discovery(self, component, object_id, name, state_suffix, command_suffix, extra, device, **kwargs):
        config = {
            "name": name,
            "unique_id": f"{self.prefix}_{object_id}",
            "availability_topic": self.topic("availability"),
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device,
            **extra,
        }
        if state_suffix:
            config["state_topic"] = self.topic(state_suffix)
        if command_suffix:
            config["command_topic"] = self.topic(command_suffix)
        config.update(kwargs)
        self.mqtt.publish(
            f"homeassistant/{component}/{self.prefix}/{object_id}/config", json.dumps(config), qos=1, retain=True
        )

    def _publish(self, suffix, payload, retain=True):
        if self.mqtt is not None:
            self.mqtt.publish(self.topic(suffix), str(payload), qos=1, retain=retain)

    def _set_ble_state(self, state):
        if state == self.ble_state:
            return
        self.ble_state = state
        self.log(f"BLE {state}")
        self._publish("ble", state)
        if self.state_change_callback is not None:
            try:
                self.state_change_callback()
            except Exception as exc:  # noqa: BLE001
                self.log(f"State display update failed: {exc}")

    async def stop(self):
        self.stop_event.set()
        idle_task = self.idle_disconnect_task
        self._reset_idle_disconnect()
        if idle_task is not None:
            try:
                await idle_task
            except asyncio.CancelledError:
                pass
        await self._disconnect_ble()
        try:
            await self.ble_backend.stop()
        except Exception as exc:  # noqa: BLE001
            self.log(f"BLE backend stop failed: {exc}")
        if self.http_server:
            self.http_server.close()
            await self.http_server.wait_closed()
        if self.mqtt:
            self.mqtt.publish(self.topic("availability"), "offline", qos=1, retain=True)
            self.mqtt.loop_stop()
            self.mqtt.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mqtt-host")
    parser.add_argument("--mqtt-port", type=int)
    parser.add_argument("--mqtt-username")
    parser.add_argument("--mqtt-password")
    parser.add_argument("--mqtt-tls", action="store_true", default=None)
    parser.add_argument("--mqtt-client-id")
    parser.add_argument("--mqtt-timeout", type=float)
    parser.add_argument("--http-host")
    parser.add_argument("--http-port", type=int, help="Optional local HTTP API port; 0 disables it")
    parser.add_argument("--prefix")
    parser.add_argument("--mac")
    parser.add_argument(
        "--ble-backend",
        choices=("local", "esphome"),
        help="BLE backend: local bleak (default) or esphome proxy",
    )
    parser.add_argument("--esphome-host", help="ESPHome proxy host/IP when --ble-backend esphome")
    parser.add_argument("--esphome-port", help="ESPHome Native API port (default 6053)")
    parser.add_argument("--esphome-noise-psk", help="ESPHome API encryption key (optional)")
    parser.add_argument("--esphome-password", help="ESPHome legacy API password (optional)")
    parser.add_argument(
        "--ble-address-type",
        help="BLE address type for ESPHome backend: auto (default), public, or random",
    )
    parser.add_argument(
        "--esphome-scan-mode",
        help="ESPHome scanner mode while discovering: active (default) or passive",
    )
    parser.add_argument("--scan-time", type=float)
    parser.add_argument(
        "--poll-interval",
        type=float,
        help="Enable background BLE polling at this many "
        "seconds. Disabled by default; set 0 for "
        "command-only on-demand connections.",
    )
    parser.add_argument(
        "--keep-connected",
        action="store_true",
        default=None,
        help="Keep BLE connected between polls/commands. Off by default to reduce controller battery use.",
    )
    parser.add_argument(
        "--idle-grace",
        type=float,
        help="Seconds to keep BLE connected after a command for follow-up commands; default 120",
    )
    parser.add_argument(
        "--ble-connect-timeout", type=float, help="Seconds allowed for Windows/Bleak BLE connect; default 60"
    )
    parser.add_argument(
        "--no-initial-refresh",
        action="store_false",
        dest="initial_refresh",
        default=None,
        help="Skip the one status/program collection at startup",
    )
    parser.add_argument("--reconnect-delay", type=float, help=argparse.SUPPRESS)
    args = parser.parse_args()
    config = load_mqtt_config()
    for name in (
        "mqtt_host",
        "mqtt_port",
        "mqtt_username",
        "mqtt_password",
        "mqtt_tls",
        "mqtt_client_id",
        "mqtt_timeout",
        "http_host",
        "http_port",
        "prefix",
        "mac",
        "ble_backend",
        "esphome_host",
        "esphome_port",
        "esphome_noise_psk",
        "esphome_password",
        "ble_address_type",
        "esphome_scan_mode",
        "scan_time",
        "poll_interval",
        "keep_connected",
        "idle_grace",
        "ble_connect_timeout",
        "initial_refresh",
        "reconnect_delay",
    ):
        if getattr(args, name) is None and name in config:
            setattr(args, name, config[name])
    args.mqtt_host = args.mqtt_host or ""
    args.mqtt_port = args.mqtt_port if args.mqtt_port is not None else 1883
    args.mqtt_client_id = args.mqtt_client_id or "galcon-gl6100-bridge"
    args.mqtt_timeout = args.mqtt_timeout if args.mqtt_timeout is not None else 30.0
    args.http_host = args.http_host or "127.0.0.1"
    args.http_port = args.http_port if args.http_port is not None else 0
    args.prefix = args.prefix or DEFAULT_PREFIX
    configure_ble_args(parser, args)
    args.scan_time = args.scan_time if args.scan_time is not None else 60.0
    args.poll_interval = args.poll_interval if args.poll_interval is not None else DEFAULT_POLL_INTERVAL
    args.keep_connected = bool(args.keep_connected)
    args.idle_grace = args.idle_grace if args.idle_grace is not None else DEFAULT_IDLE_GRACE
    if args.idle_grace < 0:
        parser.error("--idle-grace cannot be negative")
    args.ble_connect_timeout = (
        args.ble_connect_timeout if args.ble_connect_timeout is not None else DEFAULT_BLE_CONNECT_TIMEOUT
    )
    if args.ble_connect_timeout <= 0:
        parser.error("--ble-connect-timeout must be positive")
    args.initial_refresh = args.initial_refresh if args.initial_refresh is not None else True
    args.reconnect_delay = args.reconnect_delay if args.reconnect_delay is not None else 10.0
    if not args.mqtt_host:
        parser.error("--mqtt-host is required (or set mqtt_host in galcon_mqtt.json)")

    async def runner():
        bridge = GalconMqttBridge(args)
        try:
            await bridge.start()
        finally:
            await bridge.stop()

    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        print("\nStopped.")
    except RuntimeError as exc:
        print(f"MQTT bridge startup failed: {exc}")
        return 1


if __name__ == "__main__":
    main()
