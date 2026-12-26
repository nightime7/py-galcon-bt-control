"""Offline MQTT command-contract test for all zone singles and pairs.

This does not connect to MQTT or BLE and does not operate a controller. It
verifies that every zone command topic is accepted, routed to the correct
zone, and serialized by the bridge handler.
"""

import argparse
import asyncio
import json
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import galcon_mqtt as mqtt_module  # noqa: E402
from control_galcon import (  # noqa: E402
    SEASONAL_DISABLED_PERCENT,
    build_rainoff_payload,
    build_seasonal_payload,
    decode_battery_status,
    decode_device_status_details,
    decode_seasonal_percent,
    read_schedule,
    write_schedule,
)
from galcon_mqtt import (  # noqa: E402
    GalconMqttBridge,
    apply_program_changes,
    build_zone_command_payload,
)


class FakeBridge(GalconMqttBridge):
    def __init__(self, args):
        super().__init__(args)
        self.commands = []
        self.program_commands = []
        self.program_error = None
        self.ble_connect_calls = 0
        self.in_flight = 0
        self.max_in_flight = 0
        self.ble_writes = []

    async def _ensure_ble_connected(self, load_programs=False):
        self.ble_connect_calls += 1

    async def _set_zone(self, zone, value):
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        await asyncio.sleep(0.001)
        self.commands.append((zone, value))
        self.in_flight -= 1

    async def _disconnect_ble(self):
        pass

    async def _set_program(self, zone, text):
        if self.program_error is not None:
            raise self.program_error
        self.program_commands.append((zone, json.loads(text)))


class FakeMqtt:
    def __init__(self):
        self.messages = []
        self.retained = {}
        self.publish_threads = []

    def publish(self, topic, payload, **kwargs):
        self.messages.append((topic, payload, kwargs))
        self.publish_threads.append((topic, threading.get_ident()))
        if kwargs.get("retain"):
            if payload == "":
                self.retained.pop(topic, None)
            else:
                self.retained[topic] = payload

    def subscribe(self, topic, **kwargs):
        pass


async def check_pending_reverts(args):
    bridge = FakeBridge(args)
    bridge.mqtt = FakeMqtt()
    record = bytes((1, 0, 15, 0, 1, 6, 30, 255, 0, 255, 0, 255, 0, 0, 0, 0, 0, 0, 0, 0))
    bridge.programs[1] = record
    for suffix, changed, original in (
        ("duration", "20", "15"),
        ("day/sunday", "OFF", "ON"),
        ("window/1/hour", "7", "6"),
        ("window/1/minute", "45", "30"),
        ("window/1/enabled", "OFF", "ON"),
        ("window/2/enabled", "ON", "OFF"),
    ):
        topic = f"test/zone/1/program/pending/{suffix}/set"
        await bridge._handle_mqtt(topic, changed.encode())
        assert bridge._has_pending_program_changes(1), suffix
        await bridge._handle_mqtt(topic, original.encode())
        assert not bridge._has_pending_program_changes(1), suffix
        assert 1 not in bridge.pending_program_baselines
        assert bridge.mqtt.retained["test/zone/1/program/pending"] == "OFF"
        await bridge._handle_mqtt(topic, original.encode())
        assert not bridge._has_pending_program_changes(1), suffix
    await bridge._handle_mqtt("test/zone/1/program/pending/duration/set", b"20")
    await bridge._handle_mqtt("test/zone/1/program/pending/day/sunday/set", b"OFF")
    await bridge._handle_mqtt("test/zone/1/program/pending/duration/set", b"15")
    assert bridge._has_pending_program_changes(1)
    assert 1 not in bridge.pending_duration_changes
    await bridge._handle_mqtt("test/zone/1/program/pending/day/sunday/set", b"ON")
    assert not bridge._has_pending_program_changes(1)
    await bridge._handle_mqtt("test/zone/1/program/commit", b"commit")
    assert not bridge.program_commands
    bridge.seasonal_percent = 100
    bridge.rainoff_days = 0
    await bridge._handle_mqtt("test/device/seasonal/set", b"30")
    await bridge._handle_mqtt("test/device/rainoff/set", b"4")
    await bridge._handle_mqtt("test/device/seasonal/set", b"100")
    assert bridge.pending_seasonal_percent is None
    assert bridge._has_pending_device_settings()
    await bridge._handle_mqtt("test/device/rainoff/set", b"0")
    assert not bridge._has_pending_device_settings()
    assert bridge.mqtt.retained["test/device/program/pending"] == "OFF"
    await bridge._handle_mqtt("test/device/program/commit", b"commit")
    assert bridge.ble_connect_calls == 0
    assert not bridge.ble_writes


async def check_pending_reconnect(args):
    bridge = FakeBridge(args)
    bridge.mqtt = FakeMqtt()
    bridge._publish_discovery()
    await bridge._handle_mqtt("test/zone/2/program/pending/duration/set", b"25")
    await bridge._handle_mqtt("test/zone/3/program/pending/day/sunday/set", b"OFF")
    await bridge._handle_mqtt("test/zone/4/program/pending/window/1/hour/set", b"10")
    await bridge._handle_mqtt("test/device/rainoff/set", b"2")
    expected = {
        "test/zone/1/program/pending": "OFF",
        "test/zone/2/program/pending": "ON",
        "test/zone/3/program/pending": "ON",
        "test/zone/4/program/pending": "ON",
        "test/device/program/pending": "ON",
    }
    bridge.mqtt.retained.clear()
    bridge.mqtt.messages.clear()
    bridge.mqtt.publish_threads.clear()
    await asyncio.to_thread(bridge._on_mqtt_connect, None, None, None, 5)
    await asyncio.sleep(0)
    assert not bridge.mqtt.messages
    assert not bridge.mqtt_connected.is_set()
    for attempt in range(2):
        bridge.mqtt.retained.clear()
        bridge.mqtt.messages.clear()
        bridge.mqtt.publish_threads.clear()
        await asyncio.to_thread(bridge._on_mqtt_connect, None, None, None, 0)
        await asyncio.sleep(0)
        assert bridge.mqtt_connected.is_set()
        for topic, value in expected.items():
            assert bridge.mqtt.retained.get(topic) == value, (topic, bridge.mqtt.retained)
        flags = [(topic, kwargs) for topic, _payload, kwargs in bridge.mqtt.messages if topic in expected]
        assert len(flags) == 5
        assert all(kwargs == {"qos": 1, "retain": True} for _topic, kwargs in flags)
        assert all(owner == threading.get_ident() for topic, owner in bridge.mqtt.publish_threads if topic in expected)
        assert bridge.mqtt.messages[-1][:2] == ("test/availability", "online")
        if attempt == 0:
            assert bridge.pending_duration_changes == {2: 25}
            assert bridge.pending_day_changes == {3: {"sunday": False}}
            assert bridge.pending_window_changes == {4: {(1, "hour"): 10}}
            assert bridge.pending_rainoff_days == 2
            bridge._discard_pending_device_settings()
            for zone in range(1, 5):
                bridge._discard_pending_program(zone)
            expected = dict.fromkeys(expected, "OFF")
        else:
            assert not bridge.pending_duration_changes
            assert not bridge.pending_day_changes
            assert not bridge.pending_window_changes
            assert bridge.pending_rainoff_days is None
    assert bridge.ble_connect_calls == 0
    assert not bridge.ble_writes


async def check_pending_device_failures(args):
    for seasonal, rainoff, failing_write in ((30, None, 1), (None, 4, 1), (30, 4, 2)):
        bridge = FakeBridge(args)
        bridge.mqtt = FakeMqtt()
        original_seasonal = bridge.seasonal_percent
        original_rainoff = bridge.rainoff_days
        if seasonal is not None:
            await bridge._handle_mqtt("test/device/seasonal/set", str(seasonal).encode())
        if rainoff is not None:
            await bridge._handle_mqtt("test/device/rainoff/set", str(rainoff).encode())

        async def fail_once(_client, characteristic, payload, label, debug=False):
            bridge.ble_writes.append((characteristic, payload, label))
            if len(bridge.ble_writes) == failing_write:
                raise RuntimeError("simulated device write failure")

        with patch.object(mqtt_module, "write_char", fail_once):
            try:
                await bridge._handle_mqtt("test/device/program/commit", b"commit")
            except RuntimeError as error:
                assert str(error) == "simulated device write failure"
            else:
                raise AssertionError("failed device commit did not raise")
            assert bridge.pending_seasonal_percent == seasonal
            assert bridge.pending_rainoff_days == rainoff
            assert bridge.mqtt.retained["test/device/program/pending"] == "ON"
            assert bridge.seasonal_percent == original_seasonal
            assert bridge.rainoff_days == original_rainoff
            await bridge._handle_mqtt("test/device/program/commit", b"retry")
        assert bridge.pending_seasonal_percent is None
        assert bridge.pending_rainoff_days is None
        assert bridge.mqtt.retained["test/device/program/pending"] == "OFF"
        assert bridge.seasonal_percent == (seasonal if seasonal is not None else original_seasonal)
        assert bridge.rainoff_days == (rainoff if rainoff is not None else original_rainoff)
        assert bridge.ble_connect_calls == 2


async def check_schedule_api(args):
    bridge = GalconMqttBridge(args)
    bridge.mqtt = FakeMqtt()
    bridge._ensure_ble_connected = AsyncMock()
    bridge._disconnect_ble = AsyncMock()
    bridge._arm_idle_disconnect = Mock()
    bridge._write_ble_command = AsyncMock(return_value=True)

    async def post(changes):
        body = json.dumps(changes).encode()
        reader = asyncio.StreamReader()
        reader.feed_data(f"POST /api/zone/2/program HTTP/1.1\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
        reader.feed_eof()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        await bridge._handle_http(reader, writer)
        headers, response = writer.write.call_args.args[0].split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(response)

    fresh = bytes((2, 0, 15, 42, 1, 6, 30, 255, 0, 255, 0, 23, 0, 128, 0, 1, 2, 3, 4, 5))
    cached = fresh[:2] + bytes((5,)) + fresh[3:]
    bridge.programs[2] = cached
    with patch.object(mqtt_module, "read_schedule", new_callable=AsyncMock) as read:
        for changes in (
            {},
            {"record": None},
            {"duration": True},
            {"duration": 601},
            {"weekdays": {"monday": "false"}},
            {"window": 4, "hour": 7},
            {"windows": [{"window": 4, "enabled": False}]},
            {"windows": [{"window": 2, "enabled": True, "duration": 20}]},
            {"windows": [{"window": 2, "hour": 9}], "hour": 8},
        ):
            status, response = await post(changes)
            assert status == 400 and response["error"], (changes, status, response)
        status, response = await bridge._http_request("GET", "/api/programs", b"")
        assert status == 200 and response["2"]["record"] == cached.hex()
        assert len(response["2"]["windows"]) == 4
        bridge._ensure_ble_connected.assert_not_awaited()
        read.assert_not_awaited()

        for invalid in (None, fresh[:-1], bytes((1,)) + fresh[1:]):
            read.return_value = invalid
            assert (await post({"duration": 20}))[0] == 503
        read.return_value = fresh
        assert (await post({"window": 2, "minute": 20}))[0] == 400
        bridge._write_ble_command.assert_not_awaited()
        assert bridge.programs[2] == cached

        updated = fresh[:4] + bytes((3, 7, 30)) + fresh[7:]
        normalized = updated[:3] + bytes((0,)) + updated[4:11] + b"\xff\x00" + updated[13:15] + bytes(5)
        read.side_effect = [fresh, normalized[:-1], normalized]
        with patch.object(mqtt_module.asyncio, "sleep", new_callable=AsyncMock):
            status, response = await post({"weekdays": {"monday": True}, "windows": [{"window": 1, "hour": 7}]})
        assert status == 200 and response["program"]["record"] == normalized.hex()
        assert response["program"]["duration_minutes"] == 15
        assert bridge.programs[2] == normalized
        bridge._write_ble_command.assert_awaited_once_with(mqtt_module.CHAR_COMMAND, updated, "SAVE zone 2 schedule")

        cyclic = fresh[:4] + b"\x80" + fresh[5:13] + b"\x82\xc3" + fresh[15:]
        read.side_effect = [fresh, cyclic]
        with patch.object(mqtt_module.asyncio, "sleep", new_callable=AsyncMock):
            assert (await post({"days": 128, "start_in": 2, "cadence": 3}))[0] == 200
        bridge._write_ble_command.assert_awaited_with(mqtt_module.CHAR_COMMAND, cyclic, "SAVE zone 2 schedule")

        weekly = cyclic[:4] + b"\x01" + cyclic[5:11] + b"\xff\x00\x80\x00" + cyclic[15:]
        read.side_effect = [cyclic, weekly]
        with patch.object(mqtt_module.asyncio, "sleep", new_callable=AsyncMock):
            assert (await post({"days": 1}))[0] == 200
        bridge._write_ble_command.assert_awaited_with(mqtt_module.CHAR_COMMAND, weekly, "SAVE zone 2 schedule")

        read.side_effect = None
        read.return_value = fresh
        with patch.object(mqtt_module.asyncio, "sleep", new_callable=AsyncMock):
            status, response = await post({"duration": 20})
        assert status == 503 and "not accepted" in response["error"]
        assert bridge.programs[2] == weekly
        bridge._write_ble_command.return_value = False
        assert (await post({"duration": 20}))[0] == 503
        assert bridge.programs[2] == weekly

        bridge._write_ble_command.reset_mock()
        bridge._write_ble_command.return_value = True
        for invalid in (fresh[:-1], bytes((1,)) + fresh[1:]):
            await bridge._handle_mqtt_request(
                "test/zone/2/program/set", json.dumps({"record": invalid.hex()}).encode(), "invalid"
            )
            assert not json.loads(bridge.mqtt.messages[-1][1])["success"]
            client = Mock(write_gatt_char=AsyncMock())
            try:
                await write_schedule(client, 2, invalid)
            except ValueError:
                client.write_gatt_char.assert_not_awaited()
            else:
                raise AssertionError("invalid schedule record accepted")
        bridge._write_ble_command.assert_not_awaited()
        with patch.object(mqtt_module.asyncio, "sleep", new_callable=AsyncMock):
            await bridge._handle_mqtt_request(
                "test/zone/2/program/set", json.dumps({"record": fresh.hex()}).encode(), "valid"
            )
        bridge._write_ble_command.assert_awaited_once_with(mqtt_module.CHAR_COMMAND, fresh, "SAVE zone 2 schedule")
        assert json.loads(bridge.mqtt.messages[-1][1])["success"]

    client = Mock(
        write_gatt_char=AsyncMock(),
        read_gatt_char=AsyncMock(side_effect=[b"", fresh[:-1], bytes((1,)) + fresh[1:], fresh]),
    )
    with patch.object(asyncio, "sleep", new_callable=AsyncMock):
        assert await read_schedule(client, 2, debug=True, display=False) == fresh
    assert client.read_gatt_char.await_count == 4


async def main():
    args = argparse.Namespace(
        prefix="test", keep_connected=False, idle_grace=120, mqtt_host="offline-test", mqtt_port=1883
    )
    bridge = FakeBridge(args)

    async def fake_write_char(_client, characteristic, payload, label, debug=False):
        bridge.ble_writes.append((characteristic, payload, label))

    mqtt_module.write_char = fake_write_char
    expected = []

    seasonal = build_seasonal_payload(30)
    assert seasonal == bytes.fromhex("000002000000001e000000000000000000000000")
    status = bytearray(20)
    status[16] = 30
    assert decode_seasonal_percent(status) == 30
    live_status = bytes.fromhex("ff0000000000000000085a0e001b2fb71e000027")
    assert decode_battery_status(live_status) == (3674, 9, 2500, False)
    assert decode_device_status_details(live_status)["valve_count"] == 4

    for zone in range(1, 5):
        topic = f"test/zone/{zone}/set"
        await bridge._handle_mqtt(topic, b"OPEN:1")
        expected.append((zone, "OPEN:1"))

    for first in range(1, 5):
        for second in range(first + 1, 5):
            for zone in (first, second):
                topic = f"test/zone/{zone}/set"
                await bridge._handle_mqtt(topic, b"OPEN:1")
                expected.append((zone, "OPEN:1"))

    assert bridge.commands == expected
    bridge.commands.clear()
    await asyncio.gather(
        bridge._handle_mqtt("test/zone/1/set", b"OPEN:1"),
        bridge._handle_mqtt("test/zone/2/set", b"OPEN:1"),
    )
    assert bridge.max_in_flight == 1

    manual_payload, manual_minutes = build_zone_command_payload(2, "ON", 30)
    assert manual_minutes == 30
    assert manual_payload[1] == 0x82
    assert manual_payload[4] == 30
    override_payload, override_minutes = build_zone_command_payload(2, "OPEN:45", 30)
    assert override_minutes == 45
    assert override_payload[4] == 45
    long_payload, long_minutes = build_zone_command_payload(2, "OPEN:125", 30)
    assert long_minutes == 125
    assert long_payload[3:6] == b"\x02\x05\x00"

    record = bytes.fromhex("01000f007f06001e00ff00ff0080000000000000")
    duration_update = apply_program_changes(record, {"duration": 125})
    assert duration_update[1:3] == b"\x02\x05"
    weekday_update = apply_program_changes(
        record,
        {
            "weekdays": {
                "sunday": False,
                "monday": False,
            }
        },
    )
    assert weekday_update[4] == 0x7C
    cyclic_record = record[:4] + b"\x80" + record[5:]
    weekly_update = apply_program_changes(
        cyclic_record,
        {
            "weekdays": {
                "wednesday": True,
                "saturday": True,
            }
        },
    )
    assert weekly_update[4] == 0x48
    batch_update = apply_program_changes(
        record,
        {
            "windows": [
                {"window": 1, "hour": 8, "minute": 10},
                {"window": 2, "hour": 14, "minute": 35},
            ]
        },
    )
    assert batch_update[5:9] == b"\x08\x0a\x0e\x23"
    positions = (5, 7, 9, 11)
    for window, position in enumerate(positions, 1):
        updated = apply_program_changes(
            record,
            {
                "window": window,
                "enabled": True,
                "hour": window + 10,
                "minute": window * 5,
            },
        )
        assert updated[position : position + 2] == bytes((window + 10, window * 5))
        for other_position in positions:
            if other_position != position:
                assert updated[other_position : other_position + 2] == record[other_position : other_position + 2]
        disabled = apply_program_changes(
            updated,
            {
                "window": window,
                "enabled": False,
                "hour": 12,
                "minute": 30,
            },
        )
        assert disabled[position : position + 2] == b"\xff\x00"

    bridge.mqtt = FakeMqtt()
    bridge._publish_discovery()
    discovery = {
        topic: json.loads(payload)
        for topic, payload, _kwargs in bridge.mqtt.messages
        if topic.endswith("/config") and payload
    }
    seasonal_enabled = discovery["homeassistant/switch/test/seasonal_enabled/config"]
    assert seasonal_enabled["state_topic"] == "test/device/seasonal/enabled"
    assert seasonal_enabled["command_topic"] == "test/device/seasonal/enabled/set"
    assert any(
        topic == "homeassistant/binary_sensor/test/seasonal_enabled/config" and payload == ""
        for topic, payload, _kwargs in bridge.mqtt.messages
    )
    seasonal = discovery["homeassistant/number/test/seasonal/config"]
    assert seasonal["step"] == 10
    battery_raw = discovery["homeassistant/sensor/test/battery_raw/config"]
    assert battery_raw["state_topic"] == "test/battery/raw"
    assert battery_raw["unit_of_measurement"] == "counts"
    assert battery_raw["json_attributes_topic"] == "test/battery/details"
    battery_low = discovery["homeassistant/binary_sensor/test/battery_low/config"]
    assert battery_low["state_topic"] == "test/battery/low"
    assert battery_low["device_class"] == "battery"
    firmware = discovery["homeassistant/sensor/test/firmware_version/config"]
    assert firmware["name"] == "Status byte 14"
    assert firmware["enabled_by_default"] is False
    signal = discovery["homeassistant/sensor/test/signal_strength/config"]
    assert signal["state_topic"] == "test/device/signal_strength"
    assert signal["device_class"] == "signal_strength"
    sensor_wet = discovery["homeassistant/binary_sensor/test/sensor_wet/config"]
    assert sensor_wet["enabled_by_default"] is False
    assert sensor_wet["device_class"] == "moisture"
    device_commit = discovery["homeassistant/button/test/device_program_commit/config"]
    assert device_commit["command_topic"] == "test/device/program/commit"
    device_discard = discovery["homeassistant/button/test/device_program_discard/config"]
    assert device_discard["command_topic"] == "test/device/program/discard"
    device_pending = discovery["homeassistant/binary_sensor/test/device_program_pending/config"]
    assert device_pending["state_topic"] == "test/device/program/pending"
    assert device_pending["payload_on"] == "ON"
    assert device_pending["payload_off"] == "OFF"
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/device/program/pending"] == "OFF"
    for zone in range(1, 5):
        assert latest[f"test/zone/{zone}/program/pending"] == "OFF"
    for zone in range(1, 5):
        manual_duration_topic = f"homeassistant/number/test/zone_{zone}_manual_duration/config"
        manual_duration = discovery[manual_duration_topic]
        manual_state = f"test/zone/{zone}/manual_duration"
        assert manual_duration["state_topic"] == manual_state
        assert manual_duration["command_topic"] == f"{manual_state}/set"
        assert manual_duration["min"] == 1
        assert manual_duration["max"] == 255
        duration_topic = f"homeassistant/number/test/zone_{zone}_program_duration/config"
        duration = discovery[duration_topic]
        pending_duration = f"test/zone/{zone}/program/pending/duration"
        assert duration["state_topic"] == pending_duration
        assert duration["command_topic"] == f"{pending_duration}/set"
        assert duration["max"] == 600
        assert "command_template" not in duration
        pending_flag = discovery[f"homeassistant/binary_sensor/test/zone_{zone}_program_pending/config"]
        assert pending_flag["state_topic"] == f"test/zone/{zone}/program/pending"
        assert pending_flag["payload_on"] == "ON"
        assert pending_flag["payload_off"] == "OFF"
        old_duration_topic = f"homeassistant/sensor/test/zone_{zone}_program_duration/config"
        assert any(topic == old_duration_topic and payload == "" for topic, payload, _kwargs in bridge.mqtt.messages)
        commit_topic = f"homeassistant/button/test/zone_{zone}_program_commit/config"
        commit = discovery[commit_topic]
        assert commit["command_topic"] == f"test/zone/{zone}/program/commit"
        discard_topic = f"homeassistant/button/test/zone_{zone}_program_discard/config"
        discard = discovery[discard_topic]
        assert discard["command_topic"] == f"test/zone/{zone}/program/discard"
        for day in ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"):
            topic = f"homeassistant/switch/test/zone_{zone}_day_{day}/config"
            config = discovery[topic]
            pending = f"test/zone/{zone}/program/pending/day/{day}"
            assert config["state_topic"] == pending
            assert config["command_topic"] == f"{pending}/set"
        for window in range(1, 5):
            base = f"homeassistant/switch/test/zone_{zone}_window_{window}"
            enabled = discovery[f"{base}_enabled/config"]
            pending_window = f"test/zone/{zone}/program/pending/window/{window}"
            assert enabled["state_topic"] == f"{pending_window}/enabled"
            assert enabled["command_topic"] == f"{pending_window}/enabled/set"
            assert "command_template" not in enabled
            for field, maximum in (("hour", 23), ("minute", 59)):
                topic = f"homeassistant/number/test/zone_{zone}_window_{window}_{field}/config"
                config = discovery[topic]
                assert config["max"] == maximum
                pending = f"test/zone/{zone}/program/pending/window/{window}/{field}"
                assert config["state_topic"] == pending
                assert config["command_topic"] == f"{pending}/set"
                assert "command_template" not in config

    device_connects = bridge.ble_connect_calls
    device_writes = len(bridge.ble_writes)
    try:
        await bridge._handle_mqtt("test/device/seasonal/set", b"31")
        raise AssertionError("31% seasonal adjustment was accepted")
    except ValueError as exc:
        assert "10% increments" in str(exc)
    await bridge._handle_mqtt("test/device/seasonal/set", b"30")
    await bridge._handle_mqtt("test/device/rainoff/set", b"4")
    assert bridge.ble_connect_calls == device_connects
    assert len(bridge.ble_writes) == device_writes
    assert bridge.pending_seasonal_percent == 30
    assert bridge.pending_rainoff_days == 4
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/device/program/pending"] == "ON"
    controller_status = bytearray(live_status)
    controller_status[16] = SEASONAL_DISABLED_PERCENT
    bridge._publish_status(controller_status)
    assert bridge.seasonal_enabled is False
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/device/seasonal"] == "30"
    assert latest["test/device/seasonal/enabled"] == "ON"
    assert latest["test/device/rainoff"] == "4"
    assert latest["test/battery/raw"] == "3674"
    assert latest["test/battery/low"] == "OFF"
    assert latest["test/battery/input_voltage"] == "9"
    assert latest["test/device/valve_count"] == "4"
    assert latest["test/device/supply_type"] == "DC"
    assert latest["test/device/firmware_version"] == "47"
    assert latest["test/device/signal_strength"] == "-73"
    assert latest["test/device/sensor_wet"] == "OFF"
    assert latest["test/device/ac_present"] == "ON"
    assert json.loads(latest["test/battery/details"]) == {
        "input_voltage_class": 9,
        "low_threshold": 2500,
    }
    low_status = bytearray(controller_status)
    low_status[10:12] = (2500).to_bytes(2, "little")
    bridge._publish_status(low_status)
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/battery/low"] == "ON"

    await bridge._handle_mqtt("test/device/program/discard", b"discard")
    assert bridge.ble_connect_calls == device_connects
    assert len(bridge.ble_writes) == device_writes
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/device/seasonal"] == "100"
    assert latest["test/device/seasonal/enabled"] == "OFF"
    assert latest["test/device/rainoff"] == "0"
    assert latest["test/device/program/pending"] == "OFF"

    rain_status = bytearray(controller_status)
    rain_status[12] = 1
    bridge._publish_status(rain_status)
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert bridge.rainoff_days == 1
    assert latest["test/device/rainoff"] == "1"

    await bridge._handle_mqtt("test/device/seasonal/set", b"30")
    await bridge._handle_mqtt("test/device/rainoff/set", b"4")
    await bridge._handle_mqtt("test/device/program/commit", b"commit")
    assert bridge.ble_connect_calls == device_connects + 1
    assert bridge.ble_writes[-2][1] == build_seasonal_payload(30)
    assert bridge.ble_writes[-1][1] == build_rainoff_payload(4)
    assert bridge.seasonal_percent == 30
    assert bridge.seasonal_enabled is True
    assert bridge.rainoff_days == 4
    assert not bridge._has_pending_device_settings()
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/device/program/pending"] == "OFF"

    await bridge._handle_mqtt("test/device/seasonal/enabled/set", b"OFF")
    assert bridge.pending_seasonal_percent == 100
    assert bridge.ble_connect_calls == device_connects + 1
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/device/seasonal"] == "100"
    assert latest["test/device/seasonal/enabled"] == "OFF"
    await bridge._handle_mqtt("test/device/program/discard", b"discard")
    assert bridge.pending_seasonal_percent is None
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/device/seasonal"] == "30"
    assert latest["test/device/seasonal/enabled"] == "ON"
    await bridge._handle_mqtt("test/device/seasonal/enabled/set", b"ON")
    assert bridge.pending_seasonal_percent is None

    await bridge._handle_mqtt("test/device/seasonal/set", b"100")
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/device/seasonal/enabled"] == "OFF"
    await bridge._handle_mqtt("test/device/program/commit", b"commit")
    assert bridge.ble_writes[-1][1] == build_seasonal_payload(100)
    assert bridge.seasonal_percent == 100
    assert bridge.seasonal_enabled is False

    before_pending = bridge.ble_connect_calls
    await bridge._handle_mqtt("test/zone/2/manual_duration/set", b"30")
    assert bridge.ble_connect_calls == before_pending
    assert bridge.manual_durations[2] == 30
    await bridge._handle_mqtt("test/zone/2/program/pending/duration/set", b"125")
    await bridge._handle_mqtt("test/zone/2/program/pending/day/sunday/set", b"OFF")
    await bridge._handle_mqtt("test/zone/2/program/pending/day/wednesday/set", b"ON")
    await bridge._handle_mqtt("test/zone/2/program/pending/window/3/hour/set", b"16")
    await bridge._handle_mqtt("test/zone/2/program/pending/window/3/minute/set", b"45")
    await bridge._handle_mqtt("test/zone/2/program/pending/window/3/enabled/set", b"ON")
    assert bridge.ble_connect_calls == before_pending
    assert bridge.pending_duration_changes[2] == 125
    assert bridge.pending_day_changes[2] == {
        "sunday": False,
        "wednesday": True,
    }
    assert bridge.pending_window_changes[2] == {
        (3, "hour"): 16,
        (3, "minute"): 45,
        (3, "enabled"): True,
    }
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/zone/2/program/pending"] == "ON"
    await bridge._handle_mqtt("test/zone/2/program/commit", b"commit")
    assert bridge.ble_connect_calls == before_pending + 1
    assert bridge.program_commands == [
        (
            2,
            {
                "duration": 125,
                "weekdays": {"sunday": False, "wednesday": True},
                "windows": [
                    {
                        "window": 3,
                        "enabled": True,
                        "hour": 16,
                        "minute": 45,
                    }
                ],
            },
        )
    ]
    assert 2 not in bridge.pending_duration_changes
    assert 2 not in bridge.pending_day_changes
    assert 2 not in bridge.pending_window_changes
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/zone/2/program/pending"] == "OFF"
    after_commit = bridge.ble_connect_calls
    await bridge._handle_mqtt("test/zone/2/program/commit", b"commit")
    assert bridge.ble_connect_calls == after_commit

    await bridge._handle_mqtt("test/zone/4/program/pending/duration/set", b"30")
    await bridge._handle_mqtt("test/zone/4/program/pending/day/friday/set", b"OFF")
    bridge.program_error = RuntimeError("simulated write failure")
    try:
        await bridge._handle_mqtt("test/zone/4/program/commit", b"commit")
    except RuntimeError as exc:
        assert str(exc) == "simulated write failure"
    else:
        raise AssertionError("failed commit did not raise")
    assert bridge.pending_duration_changes[4] == 30
    assert bridge.pending_day_changes[4] == {"friday": False}
    latest = {topic: payload for topic, payload, _kwargs in bridge.mqtt.messages}
    assert latest["test/zone/4/program/pending"] == "ON"

    bridge.program_error = None
    bridge.programs[1] = record
    before_discard = bridge.ble_connect_calls
    await bridge._handle_mqtt("test/zone/1/program/pending/duration/set", b"90")
    await bridge._handle_mqtt("test/zone/1/program/pending/day/sunday/set", b"OFF")
    await bridge._handle_mqtt("test/zone/1/program/pending/window/1/enabled/set", b"OFF")
    await bridge._handle_mqtt("test/zone/1/program/pending/window/1/hour/set", b"12")
    before_discard_messages = len(bridge.mqtt.messages)
    await bridge._handle_mqtt("test/zone/1/program/discard", b"discard")
    assert bridge.ble_connect_calls == before_discard
    assert 1 not in bridge.pending_program_baselines
    assert 1 not in bridge.pending_day_changes
    assert 1 not in bridge.pending_duration_changes
    assert 1 not in bridge.pending_window_changes
    latest = {}
    for topic, payload, _kwargs in bridge.mqtt.messages:
        latest[topic] = payload
    assert latest["test/zone/1/program/pending/duration"] == "15"
    assert latest["test/zone/1/program/pending/day/sunday"] == "ON"
    assert latest["test/zone/1/program/pending/day/saturday"] == "ON"
    assert latest["test/zone/1/program/pending/window/1/enabled"] == "ON"
    assert latest["test/zone/1/program/pending/window/1/hour"] == "6"
    assert latest["test/zone/1/program/pending/window/1/minute"] == "0"
    assert latest["test/zone/1/program/pending"] == "OFF"
    restored = bridge.mqtt.messages[before_discard_messages:]
    restored_topics = {topic for topic, _payload, _kwargs in restored}
    assert len(restored_topics) == 21
    assert all(topic.startswith("test/zone/1/program/pending") for topic in restored_topics)

    await check_pending_reverts(args)
    await check_pending_reconnect(args)
    await check_pending_device_failures(args)
    await check_schedule_api(args)

    print(f"MQTT command routing passed: {len(expected)} zone commands")
    print("Concurrent MQTT commands serialized: yes")
    print("Indexed program window edits: windows 1, 2, 3, 4")
    print("Home Assistant window controls: 48 discovery entities")
    print("Home Assistant weekday controls: 28 discovery entities")
    print("Home Assistant duration controls: 4 number entities")
    print("Pending-change binary sensors: 4 zone + 1 device")
    print("Reverted settings: flags clear only when all differing edits are removed, without BLE")
    print("MQTT reconnect: all pending flags restored before online, without BLE")
    print("Device write failures: seasonal, rain-off, and partial apply preserve edits for retry")
    print("Manual ON duration: per-zone value encoded in BLE bytes 3-5")
    print("Pending duration/day/window edits: staged until zone commit")
    print("Discard pending changes: restores pre-edit values without BLE")
    print("Singles: zones 1, 2, 3, 4")
    print("Pairs: 1+2, 1+3, 1+4, 2+3, 2+4, 3+4")


asyncio.run(main())
