"""ESPHome Native API Bluetooth proxy backend for the Galcon bridge.

This module adapts the ESPHome Native API BLE proxy into the small
BleakClient-like surface used by galcon_mqtt.py and control_galcon.py.
It is optional: the local bleak backend does not import it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from aioesphomeapi import APIClient, BluetoothProxyFeature, BluetoothScannerMode
from aioesphomeapi.core import to_human_readable_address
from aioesphomeapi.model import BluetoothScannerStateResponse


def _log(log: Callable[[str], None] | None, message: str) -> None:
    if log is not None:
        log(message)


def mac_to_int(mac: str, *, byteorder: str = "big") -> int:
    """Convert a colon/hex MAC string to an integer.

    ``big`` matches the network/ESPHome advertisement representation:
    "AA:BB:CC:DD:EE:FF" -> 0xAABBCCDDEEFF.
    ``little`` reverses the bytes, which is occasionally useful for
    reverse-endian diagnostic input.
    """
    if not isinstance(mac, str) or not mac:
        raise ValueError("mac must be a non-empty string")
    cleaned = mac.replace(":", "").replace("-", "").strip()
    if len(cleaned) != 12:
        raise ValueError(f"invalid MAC address: {mac!r}")
    try:
        raw = bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"invalid MAC address: {mac!r}") from exc
    if byteorder == "big":
        return int.from_bytes(raw, "big")
    if byteorder == "little":
        return int.from_bytes(raw, "little")
    raise ValueError("byteorder must be 'big' or 'little'")


def int_to_mac(value: int, *, byteorder: str = "big") -> str:
    """Convert an integer MAC to a colon-separated uppercase string."""
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 0xFFFFFFFFFFFF:
        raise ValueError("MAC integer must be in range 0..2**48-1")
    if byteorder not in {"big", "little"}:
        raise ValueError("byteorder must be 'big' or 'little'")
    raw = value.to_bytes(6, byteorder)
    return ":".join(f"{byte:02X}" for byte in raw)


def normalize_uuid(value: str) -> str:
    """Normalize a UUID string for comparisons."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("uuid must be a non-empty string")
    return value.strip().lower()


def parse_ad_structures(data: bytes | bytearray | memoryview) -> list[tuple[int, bytes]]:
    """Parse BLE advertising data structures into (ad_type, payload) tuples."""
    buf = bytes(data)
    out: list[tuple[int, bytes]] = []
    index = 0
    while index < len(buf):
        length = buf[index]
        if length == 0:
            break
        end = index + 1 + length
        if end > len(buf):
            break
        ad_type = buf[index + 1]
        out.append((ad_type, bytes(buf[index + 2 : end])))
        index = end
    return out


def parse_local_name(data: bytes | bytearray | memoryview) -> str | None:
    """Return the complete or shortened local name from raw AD bytes."""
    short: str | None = None
    for ad_type, payload in parse_ad_structures(data):
        if ad_type not in {0x08, 0x09}:
            continue
        try:
            # Some controllers pad the advertised name with trailing NUL bytes.
            name = payload.decode("utf-8", errors="ignore").split("\x00", 1)[0].strip()
        except Exception:  # noqa: BLE001,S112
            continue
        if not name:
            continue
        if ad_type == 0x09:
            return name
        short = short or name
    return short


@dataclass(slots=True)
class EsphomeBleDevice:
    address: str
    address_int: int
    address_type: int
    name: str
    rssi: int

    def __str__(self) -> str:
        name = self.name or "(unknown)"
        return f"{name} [{self.address}] ({self.rssi} dBm)"


class EsphomeBleProxy:
    """Manages an ESPHome Native API connection used as a BLE proxy."""

    def __init__(
        self,
        host: str,
        port: int = 6053,
        noise_psk: str | None = None,
        password: str | None = None,
        name_hint: str = "gl6100",
        address_type: str = "auto",
        scan_mode: str = "active",
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.noise_psk = noise_psk or None
        self.password = password or None
        self.name_hint = str(name_hint).lower()
        self.address_type = self._normalize_address_type(address_type)
        self.scan_mode = self._normalize_scan_mode(scan_mode)
        self._log_callback = log
        self._api: APIClient | None = None
        self._connect_lock = asyncio.Lock()
        self._feature_flags = 0
        self._device_info: Any = None
        self._scanner_mode: BluetoothScannerMode | None = None
        self._remove_connection_callback: Callable[[], None] | None = None
        self._remove_adv_callback: Callable[[], None] | None = None
        self._seen_devices: dict[int, EsphomeBleDevice] = {}
        self._scan_event: asyncio.Event | None = None
        self._scan_loop: asyncio.AbstractEventLoop | None = None
        self._scan_wanted_mac: int | None = None
        self._scan_wanted_name: str = ""
        self._scan_found: EsphomeBleDevice | None = None
        self._scan_fallback: EsphomeBleDevice | None = None

    @property
    def api(self) -> APIClient:
        if self._api is None:
            raise RuntimeError("ESPHome API is not connected")
        return self._api

    @property
    def feature_flags(self) -> int:
        return self._feature_flags

    def _log(self, message: str) -> None:
        _log(self._log_callback, message)

    @staticmethod
    def _normalize_address_type(value: str | int) -> str:
        if isinstance(value, int):
            if value not in {0, 1}:
                raise ValueError("ble_address_type integer must be 0 or 1")
            return "public" if value == 0 else "random"
        normalized = str(value).strip().lower()
        if normalized not in {"auto", "public", "random"}:
            raise ValueError("ble_address_type must be auto, public, or random")
        return normalized

    @staticmethod
    def _normalize_scan_mode(value: str) -> str:
        normalized = str(value).strip().lower()
        if normalized not in {"active", "passive"}:
            raise ValueError("scan_mode must be active or passive")
        return normalized

    def configured_address_type(self, discovered: int | None = None) -> int:
        if self.address_type == "public":
            return 0
        if self.address_type == "random":
            return 1
        if discovered is None:
            return 0
        return int(discovered)

    async def start(self) -> None:
        await self.ensure_connected()

    def _start_adv_subscription(self, api: APIClient) -> None:
        # The ESPHome firmware routes BLE connection/GATT replies only to the
        # API connection holding the advertisement subscription, and its
        # proxy loop tears down connections while no subscriber is registered
        # (BluetoothProxy::loop's disconnect sweep). The subscription must
        # therefore be held for the whole session: unsubscribing after
        # discovery (as a plain scanner stop would) makes every subsequent
        # connect get cancelled immediately and hang until the client timeout.
        if self._remove_adv_callback is not None:
            return
        self._remove_adv_callback = api.subscribe_bluetooth_le_raw_advertisements(self._on_advertisements)

    def _stop_adv_subscription(self) -> None:
        remove = self._remove_adv_callback
        self._remove_adv_callback = None
        if remove is not None:
            try:
                remove()
            except Exception:  # noqa: BLE001,S110
                pass
        self._seen_devices.clear()

    def _signal_found(self) -> None:
        event = self._scan_event
        if event is None:
            return
        if self._scan_loop is not None:
            self._scan_loop.call_soon_threadsafe(event.set)
        else:
            event.set()

    def _on_advertisements(self, msg: Any) -> None:
        for adv in getattr(msg, "advertisements", ()):
            address_int = int(adv.address)
            device = EsphomeBleDevice(
                address=to_human_readable_address(address_int),
                address_int=address_int,
                address_type=int(getattr(adv, "address_type", 0)),
                name=parse_local_name(getattr(adv, "data", b"")) or "",
                rssi=int(getattr(adv, "rssi", 0)),
            )
            prev = self._seen_devices.get(address_int)
            if prev is None or device.rssi >= prev.rssi:
                self._seen_devices[address_int] = device
            if self._scan_event is None:
                continue
            matches_mac = self._scan_wanted_mac == address_int
            matches_name = bool(self._scan_wanted_name) and self._scan_wanted_name in device.name.lower()
            if matches_mac:
                self._scan_found = device
                self._signal_found()
            elif matches_name:
                if self._scan_fallback is None or device.rssi > self._scan_fallback.rssi:
                    self._scan_fallback = device
                if self._scan_wanted_mac is None:
                    self._scan_found = device
                    self._signal_found()

    def _on_connection_closed(self, event: Any) -> None:
        reason = getattr(event, "reason", None)
        self._log(f"ESPHome API connection closed ({reason!r}); will reconnect on demand")

    async def ensure_connected(self) -> None:
        async with self._connect_lock:
            if self._api is not None and self._api.is_connected:
                return
            if self._api is not None:
                old = self._api
                self._api = None
                self._stop_adv_subscription()
                remove = self._remove_connection_callback
                self._remove_connection_callback = None
                if remove is not None:
                    remove()
                try:
                    await old.disconnect()
                except Exception:  # noqa: BLE001,S110
                    pass
            api = APIClient(
                self.host,
                self.port,
                password=self.password,
                noise_psk=self.noise_psk,
            )
            self._log(f"Connecting to ESPHome API at {self.host}:{self.port}")
            await api.connect(login=True)
            info = await api.device_info()
            self._device_info = info
            self._feature_flags = info.bluetooth_proxy_feature_flags_compat(api.api_version)
            if not (self._feature_flags & int(BluetoothProxyFeature.ACTIVE_CONNECTIONS)):
                await api.disconnect()
                raise RuntimeError("ESPHome device does not advertise Bluetooth active-connection proxy support")
            self._api = api
            self._remove_connection_callback = api.add_connection_closed_callback(self._on_connection_closed)
            self._start_adv_subscription(api)
            name = getattr(info, "name", "") or self.host
            version = getattr(info, "esphome_version", "")
            self._log(f"ESPHome API connected to {name} ({version})")

    async def stop(self) -> None:
        async with self._connect_lock:
            api = self._api
            self._api = None
            self._stop_adv_subscription()
            remove = self._remove_connection_callback
            self._remove_connection_callback = None
            if remove is not None:
                try:
                    remove()
                except Exception:  # noqa: BLE001,S110
                    pass
            if api is not None:
                try:
                    await api.disconnect()
                except Exception as exc:  # noqa: BLE001
                    self._log(f"ESPHome API disconnect failed: {exc}")

    async def _get_scanner_mode(self) -> BluetoothScannerMode | None:
        api = self.api
        # Model shape differs a bit across versions; best-effort only.
        for attr in ("bluetooth_scanner_state", "bluetooth_scanner_mode"):
            mode = getattr(api, attr, None)
            if isinstance(mode, BluetoothScannerMode):
                return mode
        state_getter = getattr(api, "bluetooth_scanner_state_read", None)
        if callable(state_getter):
            try:
                state = state_getter()
            except Exception:  # noqa: BLE001
                state = None
            if isinstance(state, BluetoothScannerStateResponse):
                mode = state.mode
                if isinstance(mode, BluetoothScannerMode):
                    return mode
        return self._scanner_mode

    async def find_device(self, scan_time: float, mac: str | None = None) -> EsphomeBleDevice | None:
        await self.ensure_connected()
        api = self.api
        wanted_mac = mac_to_int(mac) if mac else None
        event = asyncio.Event()
        previous_mode = await self._get_scanner_mode()
        requested = BluetoothScannerMode.ACTIVE if self.scan_mode == "active" else BluetoothScannerMode.PASSIVE
        # Match against the persistent advertisement subscription (see
        # _start_adv_subscription): it must stay subscribed after discovery
        # returns, or the proxy tears down the GATT connection that follows.
        self._scan_event = event
        self._scan_loop = asyncio.get_running_loop()
        self._scan_wanted_mac = wanted_mac
        self._scan_wanted_name = self.name_hint.lower()
        self._scan_found = None
        self._scan_fallback = None
        try:
            self._log(f"Scanning for Galcon via ESPHome proxy ({self.host}) for {scan_time:.0f}s")
            api.bluetooth_scanner_set_mode(requested)  # sync
            self._scanner_mode = requested
            try:
                await asyncio.wait_for(event.wait(), timeout=scan_time)
            except asyncio.TimeoutError:
                pass
        finally:
            self._scan_event = None
            self._scan_loop = None
            self._scan_wanted_mac = None
            self._scan_wanted_name = ""
            found = self._scan_found or self._scan_fallback
            self._scan_found = None
            self._scan_fallback = None
            restore = previous_mode or BluetoothScannerMode.PASSIVE
            try:
                api.bluetooth_scanner_set_mode(restore)  # sync
                self._scanner_mode = restore
            except Exception as exc:  # noqa: BLE001
                self._log(f"Failed to restore ESPHome scanner mode: {exc}")

        if found is not None:
            self._log(f"Found {found}")
            if found.rssi < -80:
                self._log("WARNING: weak signal; the link may drop mid-session.")
        return found

    def create_client(
        self,
        device: EsphomeBleDevice,
        timeout: float,
        disconnected_callback: Callable[[Any], None] | None = None,
    ) -> EsphomeBleClient:
        return EsphomeBleClient(self, device, timeout=timeout, disconnected_callback=disconnected_callback)


class EsphomeBleClient:
    """A BleakClient-like shim backed by an ESPHome Bluetooth proxy."""

    def __init__(
        self,
        proxy: EsphomeBleProxy,
        device: EsphomeBleDevice,
        timeout: float,
        disconnected_callback: Callable[[Any], None] | None = None,
    ) -> None:
        self._proxy = proxy
        self._device = device
        self._timeout = float(timeout)
        self._disconnected_callback = disconnected_callback
        self._connected = False
        self._char_handles: dict[str, int] = {}
        self._notify_removers: dict[str, Callable[[], None]] = {}
        self._remove_connect_cb: Callable[[], None] | None = None
        self._remove_api_closed_cb: Callable[[], None] | None = None
        self._disconnect_notified = False

    @property
    def is_connected(self) -> bool:
        return self._connected and self._proxy._api is not None and self._proxy.api.is_connected

    def _log(self, message: str) -> None:
        self._proxy._log(message)

    def _handle_disconnect(self) -> None:
        was_connected = self._connected or bool(self._notify_removers) or self._remove_connect_cb is not None
        self._connected = False
        self._char_handles.clear()
        for key, remover in list(self._notify_removers.items()):
            try:
                remover()
            except Exception:  # noqa: BLE001,S110
                pass
            self._notify_removers.pop(key, None)
        if self._remove_connect_cb is not None:
            try:
                self._remove_connect_cb()
            except Exception:  # noqa: BLE001,S110
                pass
            self._remove_connect_cb = None
        if was_connected and not self._disconnect_notified:
            self._disconnect_notified = True
            callback = self._disconnected_callback
            if callback is not None:
                try:
                    callback(self)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"Disconnect callback failed: {exc}")

    def _on_api_closed(self, _event: Any) -> None:
        self._handle_disconnect()

    def _on_connection_state(self, connected: bool, mtu: int, error: int) -> None:
        if not connected:
            self._log(f"ESPHome BLE link to {self._device.address} closed (mtu={mtu}, error={error})")
            self._handle_disconnect()
        else:
            self._connected = True

    async def connect(self) -> None:
        await self._proxy.ensure_connected()
        api = self._proxy.api
        self._disconnect_notified = False
        connected_future: asyncio.Future[tuple[bool, int, int]] = asyncio.get_running_loop().create_future()

        def on_state(connected: bool, mtu: int, error: int) -> None:
            if not connected_future.done():
                connected_future.set_result((connected, mtu, error))
            self._on_connection_state(connected, mtu, error)

        self._remove_connect_cb = await api.bluetooth_device_connect(
            self._device.address_int,
            on_state,
            timeout=self._timeout,
            feature_flags=self._proxy.feature_flags,
            address_type=self._proxy.configured_address_type(self._device.address_type),
        )
        try:
            connected, _mtu, error = await asyncio.wait_for(connected_future, timeout=self._timeout)
        except Exception:
            try:
                await api.bluetooth_device_disconnect(self._device.address_int)
            except Exception:  # noqa: BLE001,S110
                pass
            if self._remove_connect_cb is not None:
                try:
                    self._remove_connect_cb()
                except Exception:  # noqa: BLE001,S110
                    pass
                self._remove_connect_cb = None
            self._connected = False
            raise
        if not connected or error:
            if self._remove_connect_cb is not None:
                try:
                    self._remove_connect_cb()
                except Exception:  # noqa: BLE001,S110
                    pass
                self._remove_connect_cb = None
            self._connected = False
            raise RuntimeError(
                f"ESPHome BLE connect to {self._device.address} failed (connected={connected}, error={error})"
            )

        try:
            services = await api.bluetooth_gatt_get_services(self._device.address_int)
            self._char_handles = {}
            for service in services.services:
                for char in service.characteristics:
                    self._char_handles[normalize_uuid(char.uuid)] = int(char.handle)
            if not self._char_handles:
                raise RuntimeError("ESPHome BLE service discovery returned no characteristics")
            self._remove_api_closed_cb = api.add_connection_closed_callback(self._on_api_closed)
            self._connected = True
            self._log(f"ESPHome BLE connected to {self._device.address} ({len(self._char_handles)} chars)")
        except Exception:
            await self.disconnect()
            raise

    async def disconnect(self) -> None:
        api = self._proxy._api
        address_int = self._device.address_int
        for uuid in list(self._notify_removers):
            try:
                await self.stop_notify(uuid)
            except Exception:  # noqa: BLE001,S110
                pass
        if api is not None:
            try:
                await api.bluetooth_device_disconnect(address_int)
            except Exception:  # noqa: BLE001,S110
                pass
        self._handle_disconnect()
        if self._remove_api_closed_cb is not None:
            try:
                self._remove_api_closed_cb()
            except Exception:  # noqa: BLE001,S110
                pass
            self._remove_api_closed_cb = None

    def _handle_for_uuid(self, uuid: str) -> int:
        normalized = normalize_uuid(uuid)
        try:
            return self._char_handles[normalized]
        except KeyError as exc:
            known = ", ".join(sorted(self._char_handles))
            raise RuntimeError(f"Unknown GATT characteristic {uuid!r}; known: {known}") from exc

    async def read_gatt_char(self, uuid: str) -> bytes:
        await self._proxy.ensure_connected()
        handle = self._handle_for_uuid(uuid)
        data = await self._proxy.api.bluetooth_gatt_read(self._device.address_int, handle, timeout=self._timeout)
        return bytes(data)

    async def write_gatt_char(self, uuid: str, payload: bytes | bytearray | memoryview, response: bool = True) -> None:
        await self._proxy.ensure_connected()
        handle = self._handle_for_uuid(uuid)
        await self._proxy.api.bluetooth_gatt_write(
            self._device.address_int,
            handle,
            bytes(payload),
            response=bool(response),
            timeout=self._timeout,
        )

    async def start_notify(self, uuid: str, callback: Callable[[Any, bytes], Any]) -> None:
        await self._proxy.ensure_connected()
        handle = self._handle_for_uuid(uuid)
        normalized = normalize_uuid(uuid)

        def on_notify(_handle: int, data: bytearray) -> None:
            callback(uuid, bytes(data))

        stop_notify, remove_callback = await self._proxy.api.bluetooth_gatt_start_notify(
            self._device.address_int,
            handle,
            on_notify,
            timeout=self._timeout,
        )
        # Keep a sync remover for disconnect/loss paths.
        self._notify_removers[normalized] = remove_callback
        # Also remember async stop for explicit stop_notify() calls.
        setattr(self, f"_stop_notify_async_{handle}", stop_notify)

    async def stop_notify(self, uuid: str) -> None:
        normalized = normalize_uuid(uuid)
        handle = self._char_handles.get(normalized)
        remove = self._notify_removers.pop(normalized, None)
        stop_async = getattr(self, f"_stop_notify_async_{handle}", None) if handle is not None else None
        if stop_async is not None:
            try:
                await stop_async()
            except Exception:  # noqa: BLE001
                if remove is not None:
                    try:
                        remove()
                    except Exception:  # noqa: BLE001,S110
                        pass
            finally:
                try:
                    delattr(self, f"_stop_notify_async_{handle}")
                except AttributeError:
                    pass
            return
        if remove is not None:
            try:
                remove()
            except Exception:  # noqa: BLE001,S110
                pass
        if handle is not None and self._proxy._api is not None:
            try:
                self._proxy.api.bluetooth_gatt_stop_notify(self._device.address_int, handle)
            except Exception:  # noqa: BLE001,S110
                pass
