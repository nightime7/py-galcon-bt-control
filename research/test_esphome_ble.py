"""Offline proxy regressions: all Native API, BLE and MQTT I/O is faked."""

import argparse
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from aioesphomeapi import BluetoothProxyFeature
from aioesphomeapi.core import APIConnectionError, BluetoothGATTAPIError, TimeoutAPIError
from aioesphomeapi.model import BluetoothGATTError

import esphome_ble
import galcon_mqtt
from control_galcon import CHAR_POLL, CHAR_STATUS, CHAR_VALVE, SERVICE_UUID
from esphome_ble import EsphomeBleDevice, EsphomeBleProxy

DEVICE = EsphomeBleDevice("AA:BB:CC:DD:EE:FF", 0xAABBCCDDEEFF, 1, "GL6100", -60)


class FakeAPI:
    api_version = None

    def __init__(self, handle=10):
        self.handle = handle
        self.is_connected = False
        self.closed = set()
        self.adv = None
        self.ble = None
        self.notify = None
        self.writes = []
        self.scan_started = asyncio.Event()
        self.fail_connect = False
        self.write_error = None

    async def connect(self, *, login):
        if self.fail_connect:
            raise APIConnectionError("proxy unreachable")
        self.is_connected = True

    async def device_info(self):
        return SimpleNamespace(
            bluetooth_proxy_feature_flags_compat=lambda _: int(BluetoothProxyFeature.ACTIVE_CONNECTIONS)
        )

    def add_connection_closed_callback(self, callback):
        self.closed.add(callback)
        return lambda: self.closed.discard(callback)

    def subscribe_bluetooth_le_raw_advertisements(self, callback):
        self.adv = callback
        return lambda: setattr(self, "adv", None)

    def bluetooth_scanner_set_mode(self, mode):
        self.scan_started.set()
        adv = SimpleNamespace(address=DEVICE.address_int, address_type=DEVICE.address_type, data=b"", rssi=DEVICE.rssi)
        self.adv(SimpleNamespace(advertisements=[adv]))

    def force_disconnect(self):
        if self.is_connected:
            self.is_connected = False
            for callback in tuple(self.closed):
                callback(SimpleNamespace(expected_disconnect=False, reason="socket closed"))
        self.adv = self.ble = self.notify = None

    async def disconnect(self):
        self.force_disconnect()

    async def bluetooth_device_connect(self, address, callback, **kwargs):
        self.ble = callback
        callback(True, 23, 0)
        return lambda: setattr(self, "ble", None)

    async def bluetooth_device_disconnect(self, address):
        self.ble(False, 0, 0)

    async def bluetooth_gatt_get_services(self, address):
        chars = [
            SimpleNamespace(uuid=CHAR_POLL, handle=self.handle),
            SimpleNamespace(uuid=CHAR_VALVE, handle=self.handle + 1),
            SimpleNamespace(uuid=CHAR_STATUS, handle=99),
        ]
        return SimpleNamespace(services=[SimpleNamespace(characteristics=chars)])

    async def bluetooth_gatt_start_notify(self, address, handle, callback, **kwargs):
        self.notify = callback

        def remove():
            self.notify = None

        return AsyncMock(side_effect=remove), remove

    async def bluetooth_gatt_write(self, address, handle, payload, **kwargs):
        self.writes.append((handle, payload))
        if self.write_error:
            raise self.write_error
        self.notify(99, b"\xff" + bytes(19))


class ProxyLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_starts_mqtt_and_recovers_without_replaying_write(self):
        offline, first, after = FakeAPI(), FakeAPI(10), FakeAPI(40)
        offline.fail_connect = True
        args = argparse.Namespace(
            ble_backend="esphome",
            esphome_host="proxy",
            esphome_port=6053,
            mac=DEVICE.address,
            scan_time=1,
            ble_connect_timeout=1,
            prefix="galcon",
            poll_interval=0,
            keep_connected=True,
            mqtt_timeout=1,
            http_port=0,
            initial_refresh=True,
        )
        with patch.object(esphome_ble, "APIClient", side_effect=[offline, first, after]) as factory:
            bridge = galcon_mqtt.GalconMqttBridge(args)
            bridge._publish = Mock()
            bridge._publish_discovery = Mock()
            bridge._poll_programs = AsyncMock()
            bridge._ble_loop = AsyncMock()

            def start_mqtt():
                factory.assert_not_called()
                bridge.mqtt_connected.set()

            bridge._start_mqtt = start_mqtt
            await bridge.start()
            bridge._ble_loop.assert_awaited_once()
            bridge._publish.assert_any_call("error", "proxy unreachable", retain=False)
            refresh = bridge.topic("refresh")

            async def assert_request(request_id, success, topic=refresh, value=b""):
                await bridge._handle_mqtt_request(topic, value, request_id)
                [(topic, payload)] = [
                    call.args for call in bridge._publish.call_args_list if call.args[0].endswith(f"/{request_id}")
                ]
                self.assertEqual(topic, f"command/result/{request_id}")
                self.assertIs(json.loads(payload)["success"], success)

            try:
                with patch.object(
                    first, "bluetooth_gatt_start_notify", side_effect=APIConnectionError("notify setup failed")
                ):
                    await assert_request("failed-setup", False)
                self.assertIsNone(bridge.client)
                self.assertIsNone(first.ble)
                self.assertEqual(len(first.closed), 1)

                await assert_request("first", True)
                first_client = bridge.client
                first.writes.clear()
                first.write_error = BluetoothGATTAPIError(
                    BluetoothGATTError(address=DEVICE.address_int, handle=11, error=133)
                )
                await assert_request("failed-command", False, bridge.topic("zone/1/set"), b"ON")
                self.assertEqual(first.writes, [(11, galcon_mqtt.build_zone_command_payload(1, "ON")[0])])
                self.assertTrue(first_client.is_connected)

                first.writes.clear()
                first.write_error = TimeoutAPIError("GATT write did not acknowledge")
                await assert_request("failed-poll", False)
                self.assertEqual(first.writes, [(10, galcon_mqtt.STATUS_POLL)])
                self.assertIsNone(first.notify)
                self.assertEqual(len(first.closed), 1)

                first.write_error = None
                await assert_request("timeout-recovered", True)
                self.assertEqual(factory.call_count, 2)
                second_client = bridge.client
                self.assertIsNot(first_client, second_client)

                first.ble(False, 0, 0)
                await assert_request("controller-recovered", True)
                self.assertEqual(factory.call_count, 2)
                third_client = bridge.client
                self.assertIsNot(second_client, third_client)

                first.force_disconnect()
                with self.assertRaisesRegex(RuntimeError, "disconnected"):
                    await third_client.write_gatt_char(CHAR_POLL, b"stale")
                self.assertEqual(factory.call_count, 2)
                await assert_request("api-recovered", True)
                self.assertEqual(factory.call_count, 3)
                self.assertTrue(after.adv and after.notify)
                self.assertEqual(after.writes, [(40, galcon_mqtt.STATUS_POLL)] * 2)
                self.assertFalse(first.closed)
            finally:
                await bridge.stop()
            self.assertFalse(after.is_connected or after.closed)

    async def test_api_setup_failures_and_cancellation_leave_no_live_connection(self):
        bad, cancelled, recovered = FakeAPI(), FakeAPI(), FakeAPI()
        bad.subscribe_bluetooth_le_raw_advertisements = Mock(side_effect=APIConnectionError("subscribe failed"))
        entered = asyncio.Event()

        async def pending_info():
            entered.set()
            await asyncio.Future()

        cancelled.device_info = pending_info
        proxy = EsphomeBleProxy("proxy")
        with patch.object(esphome_ble, "APIClient", side_effect=[bad, cancelled, recovered]):
            with self.assertRaisesRegex(APIConnectionError, "subscribe failed"):
                await proxy.ensure_connected()
            self.assertFalse(bad.is_connected or bad.closed)
            task = asyncio.create_task(proxy.ensure_connected())
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(cancelled.is_connected or cancelled.closed)
            await proxy.ensure_connected()
            self.assertIs(proxy.api, recovered)
            await proxy.stop()

    async def test_services_or_notify_cancellation_clear_callbacks_and_release_slot(self):
        api = FakeAPI()
        proxy = EsphomeBleProxy("proxy")
        for phase in ("bluetooth_gatt_get_services", "bluetooth_gatt_start_notify"):
            with self.subTest(phase=phase), patch.object(esphome_ble, "APIClient", return_value=api):
                client = proxy.create_client(DEVICE, 1)
                entered = asyncio.Event()

                async def pending(*args, **kwargs):
                    entered.set()
                    await asyncio.Future()

                with patch.object(api, phase, pending):
                    if phase == "bluetooth_gatt_get_services":
                        task = asyncio.create_task(client.connect())
                    else:
                        await client.connect()
                        task = asyncio.create_task(client.start_notify(CHAR_STATUS, Mock()))
                    await asyncio.wait_for(entered.wait(), 1)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                self.assertFalse(client.is_connected)
                self.assertIsNone(api.ble)
                self.assertEqual(len(api.closed), 1)
                await proxy.stop()

    async def test_discovery_reports_api_loss_without_waiting_for_scan_timeout(self):
        api = FakeAPI()
        api.bluetooth_scanner_set_mode = Mock(side_effect=lambda _: api.scan_started.set())
        proxy = EsphomeBleProxy("proxy")
        with patch.object(esphome_ble, "APIClient", return_value=api):
            scan = asyncio.create_task(proxy.find_device(60, DEVICE.address))
            await asyncio.wait_for(api.scan_started.wait(), 1)
            api.force_disconnect()
            with self.assertRaisesRegex(RuntimeError, "disconnected during discovery"):
                await asyncio.wait_for(scan, 1)
            await proxy.stop()


class BackendSelectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_local_ignores_proxy_fields_and_uses_original_bleak_options(self):
        args = argparse.Namespace(ble_backend=None, esphome_port="invalid", esphome_scan_mode="invalid")
        galcon_mqtt.configure_ble_args(argparse.ArgumentParser(), args)
        with (
            patch.dict("sys.modules", {"esphome_ble": None, "aioesphomeapi": None}),
            patch.object(galcon_mqtt, "find_device", new_callable=AsyncMock, return_value=DEVICE) as find,
            patch("bleak.BleakClient") as bleak,
        ):
            backend = galcon_mqtt._create_ble_backend(args)
            device = await backend.find_device(5, mac=DEVICE.address)
            callback = Mock()
            backend.create_client(device, 10, callback)
        find.assert_awaited_once_with(5, mac=DEVICE.address)
        bleak.assert_called_once_with(
            DEVICE,
            timeout=10,
            disconnected_callback=callback,
            services=[SERVICE_UUID],
            winrt={"use_cached_services": False},
        )

    def test_proxy_requires_host_and_valid_native_api_port(self):
        parser = argparse.ArgumentParser()
        for host, port, error in ((" ", 6053, "--esphome-host"), ("proxy", 65536, "--esphome-port")):
            args = argparse.Namespace(ble_backend="esphome", esphome_host=host, esphome_port=port)
            with self.subTest(host=host, port=port), patch.object(parser, "error", side_effect=ValueError) as fail:
                with self.assertRaises(ValueError):
                    galcon_mqtt.configure_ble_args(parser, args)
                self.assertIn(error, fail.call_args.args[0])
