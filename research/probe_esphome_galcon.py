"""Probe a Galcon controller through an ESPHome Bluetooth proxy.

This diagnostic connects to an ESPHome Native API proxy, scans for a
GL6100 advertisement, connects through the proxy, dumps the discovered
GATT layout, then performs a harmless status read.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_galcon import CHAR_POLL, CHAR_STATUS, NAME_HINT, SERVICE_UUID, STATUS_POLL, hexdump, ts
from esphome_ble import EsphomeBleProxy


def _print_services(services: object) -> None:
    for service in getattr(services, "services", []):
        print(f"service {service.uuid} (handle={service.handle})")
        for char in service.characteristics:
            props = getattr(char, "properties", None)
            print(f"  char {char.uuid} handle={char.handle} properties={props}")


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="10.55.0.81", help="ESPHome proxy host/IP")
    parser.add_argument("--port", type=int, default=6053, help="ESPHome Native API port")
    parser.add_argument("--noise-psk", help="ESPHome API encryption key")
    parser.add_argument("--password", help="ESPHome legacy API password")
    parser.add_argument("--scan-time", type=float, default=30.0, help="Scan timeout in seconds")
    parser.add_argument("--mac", help="Optional controller MAC to match exactly")
    parser.add_argument("--name-hint", default=NAME_HINT, help="Advertisement name hint")
    args = parser.parse_args(argv)

    def log(message: str) -> None:
        print(f"[{ts()}] {message}", flush=True)

    proxy = EsphomeBleProxy(
        host=args.host,
        port=args.port,
        noise_psk=args.noise_psk,
        password=args.password,
        name_hint=args.name_hint,
        log=log,
    )
    client = None
    try:
        await proxy.start()
        device = await proxy.find_device(args.scan_time, mac=args.mac)
        if device is None:
            print(
                f"[{ts()}] No Galcon device found via {args.host}:{args.port}. "
                "Wake the controller near the proxy and retry."
            )
            return 2

        print(f"[{ts()}] Selected device: {device.name or '(unknown)'}")
        print(f"  address:      {device.address}")
        print(f"  address_type: {device.address_type}")
        print(f"  rssi:         {device.rssi} dBm")
        print(f"  address_int:  {device.address_int}")

        client = proxy.create_client(
            device,
            timeout=max(args.scan_time, 30.0),
            disconnected_callback=lambda _client: log("BLE disconnected by proxy/controller"),
        )
        await client.connect()
        services = await proxy.api.bluetooth_gatt_get_services(device.address_int)
        print(f"[{ts()}] GATT services:")
        _print_services(services)
        print(f"[{ts()}] Expected Galcon service UUID: {SERVICE_UUID}")

        await client.write_gatt_char(CHAR_POLL, STATUS_POLL, response=True)
        print(f"[{ts()}] Wrote status poll to {CHAR_POLL}: {hexdump(STATUS_POLL)}")
        status = await client.read_gatt_char(CHAR_STATUS)
        print(f"[{ts()}] Read {CHAR_STATUS}: {hexdump(status)}")
        return 0
    except KeyboardInterrupt:
        print(f"[{ts()}] Interrupted.")
        return 130
    finally:
        if client is not None:
            try:
                await client.disconnect()
            except Exception as exc:  # noqa: BLE001
                print(f"[{ts()}] Disconnect failed: {exc}")
        await proxy.stop()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
