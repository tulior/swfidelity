#!/usr/bin/env python3
"""Read the small set of SWF header fields needed by the render pipeline."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import sys
import zlib


class SwfError(ValueError):
    pass


class BitReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.bit_position = 0

    def read_unsigned(self, count: int) -> int:
        if count < 0 or self.bit_position + count > len(self.data) * 8:
            raise SwfError("truncated SWF bit field")
        value = 0
        for _ in range(count):
            byte = self.data[self.bit_position // 8]
            shift = 7 - (self.bit_position % 8)
            value = (value << 1) | ((byte >> shift) & 1)
            self.bit_position += 1
        return value

    def read_signed(self, count: int) -> int:
        value = self.read_unsigned(count)
        sign_bit = 1 << (count - 1)
        return value - (1 << count) if value & sign_bit else value

    @property
    def byte_position(self) -> int:
        return (self.bit_position + 7) // 8


def display_number(twips: int) -> str:
    if twips % 20 == 0:
        return str(twips // 20)
    return f"{twips / 20:.2f}".rstrip("0").rstrip(".")


def read_swf(path: pathlib.Path) -> dict[str, object]:
    raw = path.read_bytes()
    if len(raw) < 12:
        raise SwfError("file is too short to be an SWF")

    signature = raw[:3]
    if signature not in (b"FWS", b"CWS", b"ZWS"):
        raise SwfError(f"unsupported signature {signature!r}")

    declared_length = int.from_bytes(raw[4:8], "little")
    if signature == b"FWS":
        body = raw[8:]
        if declared_length != len(raw):
            raise SwfError(
                f"header declares {declared_length} bytes, file has {len(raw)}"
            )
    elif signature == b"CWS":
        try:
            body = zlib.decompress(raw[8:])
        except zlib.error as error:
            raise SwfError(f"invalid zlib-compressed SWF: {error}") from error
        if declared_length != len(body) + 8:
            raise SwfError("decompressed length does not match the SWF header")
    else:
        raise SwfError("LZMA-compressed ZWS input is not supported by this parser")

    bits = BitReader(body)
    coordinate_bits = bits.read_unsigned(5)
    if coordinate_bits == 0:
        raise SwfError("invalid zero-width SWF frame rectangle")
    x_min = bits.read_signed(coordinate_bits)
    x_max = bits.read_signed(coordinate_bits)
    y_min = bits.read_signed(coordinate_bits)
    y_max = bits.read_signed(coordinate_bits)

    offset = bits.byte_position
    if offset + 4 > len(body):
        raise SwfError("truncated SWF frame metadata")
    frame_rate_raw = int.from_bytes(body[offset : offset + 2], "little")
    frame_count = int.from_bytes(body[offset + 2 : offset + 4], "little")
    if frame_rate_raw == 0 or frame_count == 0:
        raise SwfError("SWF has a zero frame rate or frame count")

    divisor = math.gcd(frame_rate_raw, 256)
    fps_num = frame_rate_raw // divisor
    fps_den = 256 // divisor
    duration = frame_count * fps_den / fps_num

    return {
        "path": str(path.resolve()),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "signature": signature.decode("ascii"),
        "version": raw[3],
        "declared_length": declared_length,
        "stage_width": display_number(x_max - x_min),
        "stage_height": display_number(y_max - y_min),
        "fps_num": fps_num,
        "fps_den": fps_den,
        "fps": frame_rate_raw / 256,
        "frame_count": frame_count,
        "duration": duration,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=pathlib.Path)
    parser.add_argument(
        "--shell",
        action="store_true",
        help="print width height fps_num fps_den frames duration",
    )
    args = parser.parse_args()

    try:
        info = read_swf(args.path)
    except (OSError, SwfError) as error:
        parser.error(str(error))

    if args.shell:
        print(
            info["stage_width"],
            info["stage_height"],
            info["fps_num"],
            info["fps_den"],
            info["frame_count"],
            f'{info["duration"]:.6f}',
        )
    else:
        json.dump(info, sys.stdout, indent=2)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
