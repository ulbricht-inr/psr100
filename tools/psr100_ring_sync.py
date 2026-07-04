#!/usr/bin/env python3
"""
Experimental PSR100 smart ring BLE sync helper.

Install on Raspberry Pi OS:
  python3 -m venv .venv
  . .venv/bin/activate
  pip install bleak

Examples:
  python tools/psr100_ring_sync.py --discover --address aa:bb:cc:dd:ee:ff
  python tools/psr100_ring_sync.py --sync --duration 20 --address aa:bb:cc:dd:ee:ff
  python tools/psr100_ring_sync.py --sync --write-script captured_full --session-token CHANGE_ME --address aa:bb:cc:dd:ee:ff

Notes:
  This is based on sniffed traffic from the ring:
    write ATT handle: 0x0020
    notify ATT handle: 0x0022
    notify CCCD:       0x0023
  BLE handles can change after firmware updates or different discovery order.
  The script resolves the current characteristic objects by handle at runtime.
  Do not publish logs containing your real ring MAC, session token, or health data.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import json
import logging
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.characteristic import BleakGATTCharacteristic


RING_ADDRESS = "aa:bb:cc:dd:ee:ff"

# ATT handles observed in nRF sniffer captures.
WRITE_HANDLE = 0x0020
NOTIFY_HANDLE = 0x0022

# A very small request sequence observed during app sync. It enables notify via
# start_notify first, then asks for common blocks. Some commands may be ignored
# if the device expects session counters; the script still records notifications.
CAPTURED_MINIMAL_WRITES = [
    "ba210005482200050200400000",
    "ba21000524fe00060100140000",
    "ba210005965e00070100120000",
    "ba210007d84c000e02003400024f7c",
    "ba210015f74a000f0200220010581b00005e01000088130000e0010000",
    "ba210005036100110400600000",
    "ba21000585a700120400400000",
]

CAPTURED_FULL_TAIL_WRITES = [
    "ba210005482200050200400000",
    "ba21000524fe00060100140000",
    "ba210005965e00070100120000",
    "ba21000d3a92000802002000081a07011530060014",
    "ba2100059118000902002d0000",
    "ba210009f98e000a02002700040400ff01",
    "ba210007551c000b02000100020000",
    "ba2100067c90000c020004000100",
    "ba21000d3fa4000d02002300080126be6e581b0000",
    "ba210007d84c000e02003400024f7c",
    "ba210015f74a000f0200220010581b00005e01000088130000e0010000",
    "ba210005c848001002002e0000",
    "ba210005036100110400600000",
    "ba21000585a700120400400000",
]


@dataclass
class ParsedValue:
    frame_time: str
    raw_hex: str
    steps: int | None = None
    kcal: int | None = None
    distance_raw: int | None = None
    battery: int | None = None


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="milliseconds")


def h(data: bytes) -> str:
    return data.hex()


def crc16_ccitt_false(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def make_ba_frame(kind: int, seq: int, payload: bytes) -> str:
    crc = crc16_ccitt_false(payload)
    header = bytes(
        [
            0xBA,
            kind,
            (len(payload) >> 8) & 0xFF,
            len(payload) & 0xFF,
            (crc >> 8) & 0xFF,
            crc & 0xFF,
            (seq >> 8) & 0xFF,
            seq & 0xFF,
        ]
    )
    return (header + payload).hex()


def build_captured_full_writes(session_token: str) -> list[str]:
    token = session_token.strip().encode("ascii")
    if not token or token == b"CHANGE_ME":
        raise ValueError("--session-token is required for --write-script captured_full")
    token_open_payload = bytes.fromhex("83000100") + bytes([len(token) + 1]) + token + b"\x01"
    token_close_payload = bytes.fromhex("04004400") + bytes([len(token) + 1]) + token + b"\x00"
    return [
        make_ba_frame(0x20, 0x0003, token_open_payload),
        make_ba_frame(0x21, 0x0004, token_close_payload),
        *CAPTURED_FULL_TAIL_WRITES,
    ]


def chunks(data: bytes, size: int) -> Iterable[bytes]:
    for offset in range(0, len(data), size):
        yield data[offset : offset + size]


def u32be(data: bytes, offset: int) -> int | None:
    if offset + 4 > len(data):
        return None
    return int.from_bytes(data[offset : offset + 4], "big")


def u32le(data: bytes, offset: int) -> int | None:
    if offset + 4 > len(data):
        return None
    return int.from_bytes(data[offset : offset + 4], "little")


def parse_known_values(data: bytes) -> ParsedValue:
    """
    Extract only fields we have strong evidence for.

    Daily activity block example:
      ... 1b000000 7f000002 0e000002 70000003 1c000003
          7f000000 39000000 ca020000

    In captures:
      03 7f = 895 steps
      39 00 00 00 = 57 kcal
      ca 02 00 00 = 714 raw distance, displayed as 0.71 km
    """
    parsed = ParsedValue(frame_time=now_iso(), raw_hex=h(data))

    # Strong activity aggregate signature from frame 945.
    marker = bytes.fromhex("1b000000")
    pos = data.find(marker)
    if pos >= 0 and pos + 40 <= len(data):
        # The activity aggregate is near the end of the block. Treat this as a
        # hypothesis and keep raw_hex for later validation.
        tail = data[pos:]
        # Observed sequence has steps at bytes 28..31 as 00 00 03 7f.
        for i in range(0, max(0, len(tail) - 12)):
            candidate = u32be(tail, i)
            if candidate is not None and 1 <= candidate <= 100000:
                # Prefer exact known-looking step field followed by kcal.
                if i + 12 <= len(tail):
                    kcal = u32le(tail, i + 4)
                    dist = u32le(tail, i + 8)
                    if 0 <= kcal <= 5000 and 0 <= dist <= 100000:
                        # Avoid picking early small counters like 27 or 127.
                        if candidate >= 100:
                            parsed.steps = candidate
                            parsed.kcal = kcal
                            parsed.distance_raw = dist
        return parsed

    # Status block with likely battery: ba31 0007 22bf .... 0400 4100 02 6400
    if data.startswith(bytes.fromhex("ba31000722bf")) and data.endswith(bytes.fromhex("026400")):
        parsed.battery = data[-2]

    return parsed


def get_char_by_handle(
    client: BleakClient, handle: int
) -> BleakGATTCharacteristic | None:
    for service in client.services:
        for char in service.characteristics:
            if char.handle == handle:
                return char
    return None


def ring_advertisement_score(dev: BLEDevice, adv, address: str) -> int:
    normalized = address.lower()
    score = 0
    if dev.address.lower() == normalized:
        score += 10
    if (dev.name or "").strip().lower() == "psr 100":
        score += 20
    service_uuids = {item.lower() for item in getattr(adv, "service_uuids", [])}
    if "0000baa0-0000-1000-8000-00805f9b34fb" in service_uuids:
        score += 100
    mfg = getattr(adv, "manufacturer_data", {}) or {}
    payload = mfg.get(0x0056)
    if payload and payload[:6].hex() == normalized.replace(":", ""):
        score += 50
    return score


async def scan_for_ring(timeout: float, address: str, require_baa0: bool = False) -> BLEDevice | str:
    logging.info("Scanning for %s for %.1fs", address, timeout)
    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    candidates = []
    for dev, adv in devices.values():
        score = ring_advertisement_score(dev, adv, address)
        if score <= 0:
            continue
        service_uuids = {item.lower() for item in getattr(adv, "service_uuids", [])}
        has_baa0 = "0000baa0-0000-1000-8000-00805f9b34fb" in service_uuids
        if require_baa0 and not has_baa0:
            continue
        candidates.append((score, has_baa0, dev, adv))
    if candidates:
        score, has_baa0, dev, adv = sorted(candidates, key=lambda item: item[0], reverse=True)[0]
        logging.info(
            "Found ring: %s RSSI=%s name=%r services=%s score=%s baa0=%s",
            dev.address,
            adv.rssi,
            dev.name,
            getattr(adv, "service_uuids", []),
            score,
            has_baa0,
        )
        return dev
    if require_baa0:
        raise RuntimeError("Ring did not advertise service 0000baa0 during scan window")
    logging.warning("Ring not found during scan; trying configured address anyway")
    return address


async def connect_client(target: BLEDevice | str, timeout: float, retries: int) -> BleakClient:
    last_exc: BaseException | None = None
    for attempt in range(1, retries + 1):
        try:
            logging.info("Connecting attempt %d/%d", attempt, retries)
            client = BleakClient(target, timeout=timeout)
            await client.connect()
            logging.info("Connected: %s", client.is_connected)
            return client
        except BaseException as exc:
            last_exc = exc
            logging.warning("Connect attempt %d failed: %r", attempt, exc)
            await asyncio.sleep(min(2.0 * attempt, 8.0))
    assert last_exc is not None
    raise last_exc


async def connect_with_rescan(
    address: str, scan_timeout: float, connect_timeout: float, retries: int, require_baa0: bool
) -> BleakClient:
    last_exc: BaseException | None = None
    for attempt in range(1, retries + 1):
        try:
            target = await scan_for_ring(scan_timeout, address, require_baa0=require_baa0)
            logging.info("Connecting attempt %d/%d", attempt, retries)
            client = BleakClient(target, timeout=connect_timeout)
            await client.connect()
            logging.info("Connected: %s", client.is_connected)
            return client
        except BaseException as exc:
            last_exc = exc
            logging.warning("Connect attempt %d failed: %r", attempt, exc)
            await asyncio.sleep(min(2.0 * attempt, 8.0))
    assert last_exc is not None
    raise last_exc


async def discover(args: argparse.Namespace) -> None:
    client = await connect_with_rescan(
        args.address,
        args.scan_timeout,
        args.connect_timeout,
        args.connect_retries,
        args.require_baa0,
    )
    try:
        print("Services/characteristics:")
        for service in client.services:
            print(f"- service {service.uuid} handle={service.handle}: {service.description}")
            for char in service.characteristics:
                props = ",".join(char.properties)
                marker = ""
                if char.handle == WRITE_HANDLE:
                    marker = "  <= observed WRITE handle"
                if char.handle == NOTIFY_HANDLE:
                    marker = "  <= observed NOTIFY handle"
                print(f"  - char {char.uuid} handle=0x{char.handle:04x} props={props}{marker}")
                for desc in char.descriptors:
                    print(f"    - desc {desc.uuid} handle=0x{desc.handle:04x}")
    finally:
        await client.disconnect()


async def sync_ring(args: argparse.Namespace) -> None:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    jsonl_path = out_dir / f"psr100-{stamp}.jsonl"
    csv_path = out_dir / f"psr100-{stamp}.csv"

    stop_event = asyncio.Event()

    def stop() -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop)
        except NotImplementedError:
            pass

    parsed_rows: list[ParsedValue] = []

    client = await connect_with_rescan(
        args.address,
        args.scan_timeout,
        args.connect_timeout,
        args.connect_retries,
        args.require_baa0,
    )
    try:
        write_char = get_char_by_handle(client, args.write_handle)
        notify_char = get_char_by_handle(client, args.notify_handle)
        if write_char is None and args.write_script != "none":
            raise RuntimeError(f"Write handle 0x{args.write_handle:04x} not found")
        if notify_char is None:
            raise RuntimeError(f"Notify handle 0x{args.notify_handle:04x} not found")

        if write_char is not None:
            logging.info("Write char:  %s handle=0x%04x props=%s", write_char.uuid, write_char.handle, write_char.properties)
        else:
            logging.info("Write char:  handle 0x%04x not present; skipping writes", args.write_handle)
        logging.info("Notify char: %s handle=0x%04x props=%s", notify_char.uuid, notify_char.handle, notify_char.properties)

        with jsonl_path.open("w", encoding="utf-8") as jsonl:

            def on_notify(sender: BleakGATTCharacteristic, data: bytearray) -> None:
                raw = bytes(data)
                event = {
                    "time": now_iso(),
                    "sender": str(sender),
                    "handle": getattr(sender, "handle", None),
                    "hex": h(raw),
                    "len": len(raw),
                }
                print(f"NOTIFY handle=0x{event['handle']:04x} len={len(raw):03d} {event['hex']}")
                jsonl.write(json.dumps(event, separators=(",", ":")) + "\n")
                jsonl.flush()
                parsed = parse_known_values(raw)
                if parsed.steps is not None or parsed.battery is not None:
                    parsed_rows.append(parsed)
                    logging.info(
                        "Parsed candidate steps=%s kcal=%s distance_raw=%s battery=%s",
                        parsed.steps,
                        parsed.kcal,
                        parsed.distance_raw,
                        parsed.battery,
                    )

            await client.start_notify(notify_char, on_notify)
            logging.info("Notifications enabled")

            if args.write_script != "none":
                if write_char is None:
                    raise RuntimeError(f"Write handle 0x{args.write_handle:04x} not found")
                if args.write_script == "captured_minimal":
                    writes = CAPTURED_MINIMAL_WRITES
                elif args.write_script == "captured_full":
                    writes = build_captured_full_writes(args.session_token)
                else:
                    writes = [args.write_script]

                for item in writes:
                    payload = bytes.fromhex(item.replace(" ", ""))
                    logging.info("WRITE handle=0x%04x %s", write_char.handle, payload.hex())
                    await client.write_gatt_char(write_char, payload, response=False)
                    await asyncio.sleep(args.write_delay)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=args.duration)
            except TimeoutError:
                pass

            await client.stop_notify(notify_char)
    finally:
        await client.disconnect()

    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["frame_time", "steps", "kcal", "distance_raw", "battery", "raw_hex"])
        writer.writeheader()
        for row in parsed_rows:
            writer.writerow(row.__dict__)

    logging.info("Wrote raw notifications: %s", jsonl_path)
    logging.info("Wrote parsed candidates: %s", csv_path)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Experimental PSR100 BLE sync helper")
    parser.add_argument("--address", default=RING_ADDRESS, help="Ring BLE address")
    parser.add_argument("--scan-timeout", type=float, default=10.0)
    parser.add_argument("--write-handle", type=lambda s: int(s, 0), default=WRITE_HANDLE)
    parser.add_argument("--notify-handle", type=lambda s: int(s, 0), default=NOTIFY_HANDLE)
    parser.add_argument("--connect-timeout", type=float, default=45.0)
    parser.add_argument("--connect-retries", type=int, default=3)
    parser.add_argument("--require-baa0", action="store_true", help="Only connect when the ring advertises service 0000baa0")
    parser.add_argument("--verbose", action="store_true")

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--discover", action="store_true", help="Connect and print GATT services")
    mode.add_argument("--sync", action="store_true", help="Subscribe to notifications and optionally write sync commands")

    parser.add_argument("--duration", type=float, default=30.0, help="Notification listen duration")
    parser.add_argument("--write-script", default="captured_minimal", help="none, captured_minimal, captured_full, or one hex payload")
    parser.add_argument("--session-token", default="CHANGE_ME", help="App/session token needed by captured_full")
    parser.add_argument("--write-delay", type=float, default=0.05)
    parser.add_argument("--out-dir", default="ring_logs")
    return parser


async def async_main() -> None:
    parser = build_arg_parser()
    args = parser.parse_args()
    setup_logging(args.verbose)
    if args.discover:
        await discover(args)
    elif args.sync:
        await sync_ring(args)


def main() -> None:
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logging.exception("Failed: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
