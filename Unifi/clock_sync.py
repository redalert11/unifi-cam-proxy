from __future__ import annotations

import argparse
import struct
import sys
import time
from typing import BinaryIO, Dict, Any

_PACKET_TRAILER_VIDEO = bytes([1, 95, 144, 0, 0, 0, 0, 0, 0, 0, 0])
_PACKET_TRAILER_OTHER = bytes([0, 43, 17, 0, 0, 0, 0, 0, 0, 0, 0])
_ONMPMA_PAYLOAD = {
    "cs": {"cur": 1500000.0, "max": 1500000.0, "min": 1500000.0},
    "m": {"cur": 1500000.0, "max": 1500000.0, "min": 1500000.0},
    "r": 0.0,
    "sp": {"cur": 1500000.0, "max": 1500000.0, "min": 1500000.0},
    "t": 75000.0,
}


def _read_exact(source: BinaryIO, num_bytes: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < num_bytes:
        chunk = source.read(num_bytes - len(chunks))
        if not chunk:
            break
        chunks.extend(chunk)
    return bytes(chunks)


def _write_packet_trailer(dest: BinaryIO, is_video_packet: bool, elapsed_s: float) -> None:
    dest.write(b"\x00")
    dest.write(_PACKET_TRAILER_VIDEO if is_video_packet else _PACKET_TRAILER_OTHER)
    dest.write(max(0, int(elapsed_s * 1000)).to_bytes(4, "big"))


def _amf0_string(value: str) -> bytes:
    raw = value.encode("utf-8")
    return b"\x02" + len(raw).to_bytes(2, "big") + raw


def _amf0_value(value: Any) -> bytes:
    if isinstance(value, bool):
        return b"\x01" + (b"\x01" if value else b"\x00")
    if isinstance(value, (int, float)):
        return b"\x00" + struct.pack(">d", float(value))
    if isinstance(value, str):
        return _amf0_string(value)
    if isinstance(value, dict):
        return _amf0_object(value)
    return _amf0_string(str(value))


def _amf0_object(fields: Dict[str, Any]) -> bytes:
    payload = bytearray(b"\x03")
    for key, value in fields.items():
        key_raw = str(key).encode("utf-8")
        payload.extend(len(key_raw).to_bytes(2, "big"))
        payload.extend(key_raw)
        payload.extend(_amf0_value(value))
    payload.extend(b"\x00\x00\x09")
    return bytes(payload)


def _create_script_tag(name: str, fields: Dict[str, Any], timestamp: int) -> bytes:
    payload = _amf0_string(name) + _amf0_object(fields)
    tag = bytearray()
    tag.append(0x12)
    tag.extend(len(payload).to_bytes(3, "big"))
    tag.extend((timestamp & 0xFFFFFF).to_bytes(3, "big"))
    tag.append((timestamp >> 24) & 0xFF)
    tag.extend((0).to_bytes(3, "big"))
    tag.extend(payload)
    tag.extend((len(payload) + 11).to_bytes(4, "big"))
    return bytes(tag)


def transform_stream(
    source: BinaryIO,
    dest: BinaryIO,
    *,
    timestamp_modifier: int = 90,
    sync_interval_s: float = 5.0,
) -> bool:
    header = _read_exact(source, 3)
    if header != b"FLV":
        return False

    dest.write(header)
    dest.write(_read_exact(source, 1))
    _read_exact(source, 1)
    dest.write(b"\x07")
    dest.write(_read_exact(source, 4))
    dest.write(_read_exact(source, 4))

    last_sync_ts = time.time()
    start_ts = time.time()

    while True:
        packet_header = _read_exact(source, 12)
        if len(packet_header) != 12:
            if packet_header:
                dest.write(packet_header)
            dest.flush()
            return True

        packet_type = packet_header[0]
        high, low = struct.unpack(">BH", packet_header[1:4])
        payload_size = (high << 16) + low

        low_high = packet_header[4:8]
        timestamp = struct.unpack(">i", bytes([low_high[3]]) + low_high[:3])[0]

        now = time.time()
        elapsed = (now - start_ts) * timestamp_modifier
        if not last_sync_ts or now - last_sync_ts >= sync_interval_s:
            last_sync_ts = now
            dest.write(
                _create_script_tag(
                    "onClockSync",
                    {
                        "streamClock": int(timestamp),
                        "streamClockBase": 0,
                        "wallClock": now * 1000.0,
                    },
                    timestamp,
                )
            )
            _write_packet_trailer(dest, False, elapsed)
            dest.write(_create_script_tag("onMpma", _ONMPMA_PAYLOAD, 0))
            _write_packet_trailer(dest, False, elapsed)

        dest.write(packet_header)
        dest.write(_read_exact(source, payload_size))
        dest.write(_read_exact(source, 3))
        _write_packet_trailer(dest, packet_type == 0x09, elapsed)
        dest.flush()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Modify Protect FLV stream")
    parser.add_argument(
        "--timestamp-modifier",
        type=int,
        default=90,
        help="Modify the timestamp correction factor (default: 90)",
    )
    parser.add_argument(
        "--sync-interval",
        type=float,
        default=5.0,
        help="Inject clock sync and onMpma tags every N seconds (default: 5.0)",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    ok = transform_stream(
        sys.stdin.buffer,
        sys.stdout.buffer,
        timestamp_modifier=args.timestamp_modifier,
        sync_interval_s=args.sync_interval,
    )
    if not ok:
        print("Not a valid FLV file", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
