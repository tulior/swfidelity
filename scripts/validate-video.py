#!/usr/bin/env python3
"""Validate the invariants of the generated YouTube upload."""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from fractions import Fraction

def probe(path: pathlib.Path) -> dict[str, object]:
    process = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-count_frames",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return json.loads(process.stdout)


def read_swf(path: pathlib.Path) -> dict[str, object]:
    process = subprocess.run(
        [str(pathlib.Path(__file__).with_name("swf-info.py")), str(path)],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return json.loads(process.stdout)


def moov_precedes_mdat(path: pathlib.Path) -> bool:
    with path.open("rb") as handle:
        position = 0
        found: dict[bytes, int] = {}
        file_size = path.stat().st_size
        while position + 8 <= file_size:
            handle.seek(position)
            header = handle.read(16)
            if len(header) < 8:
                break
            size = int.from_bytes(header[:4], "big")
            atom_type = header[4:8]
            header_size = 8
            if size == 1:
                if len(header) < 16:
                    break
                size = int.from_bytes(header[8:16], "big")
                header_size = 16
            elif size == 0:
                size = file_size - position
            if size < header_size:
                break
            if atom_type in (b"moov", b"mdat") and atom_type not in found:
                found[atom_type] = position
            position += size
        return b"moov" in found and b"mdat" in found and found[b"moov"] < found[b"mdat"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("video", type=pathlib.Path)
    parser.add_argument("--source", type=pathlib.Path, required=True)
    parser.add_argument("--width", type=int, default=3840)
    parser.add_argument("--height", type=int, default=2160)
    args = parser.parse_args()

    source = read_swf(args.source)
    metadata = probe(args.video)
    streams = metadata.get("streams", [])
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    errors: list[str] = []

    if len(videos) != 1:
        errors.append(f"expected one video stream, found {len(videos)}")
    if len(audios) != 1:
        errors.append(f"expected one audio stream, found {len(audios)}")

    if videos:
        video = videos[0]
        expected_fps = Fraction(int(source["fps_num"]), int(source["fps_den"]))
        actual_fps = Fraction(video.get("avg_frame_rate", "0/1"))
        checks = {
            "video codec": (video.get("codec_name"), "h264"),
            "profile": (video.get("profile"), "High"),
            "width": (video.get("width"), args.width),
            "height": (video.get("height"), args.height),
            "pixel format": (video.get("pix_fmt"), "yuv420p"),
            "frame rate": (actual_fps, expected_fps),
            "frame count": (
                int(video.get("nb_read_frames", -1)),
                int(source["frame_count"]),
            ),
            "field order": (video.get("field_order"), "progressive"),
            "color primaries": (video.get("color_primaries"), "bt709"),
            "color transfer": (video.get("color_transfer"), "bt709"),
            "color space": (video.get("color_space"), "bt709"),
        }
        for label, (actual, expected) in checks.items():
            if actual != expected:
                errors.append(f"{label}: expected {expected}, got {actual}")

    if audios:
        audio = audios[0]
        checks = {
            "audio codec": (audio.get("codec_name"), "aac"),
            "audio sample rate": (int(audio.get("sample_rate", 0)), 48000),
            "audio channels": (audio.get("channels"), 2),
        }
        for label, (actual, expected) in checks.items():
            if actual != expected:
                errors.append(f"{label}: expected {expected}, got {actual}")

    expected_duration = float(source["duration"])
    actual_duration = float(metadata.get("format", {}).get("duration", 0))
    frame_duration = int(source["fps_den"]) / int(source["fps_num"])
    if abs(actual_duration - expected_duration) > frame_duration + 0.001:
        errors.append(
            f"duration: expected {expected_duration:.6f}s, got {actual_duration:.6f}s"
        )

    if not moov_precedes_mdat(args.video):
        errors.append("MP4 moov atom is not before mdat (fast start missing)")

    if errors:
        print("Validation failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    size_mib = args.video.stat().st_size / (1024 * 1024)
    print(
        "Validated: "
        f"{args.width}x{args.height}, {source['fps_num']}/{source['fps_den']} fps, "
        f"{source['frame_count']} frames, H.264 High/yuv420p/BT.709, "
        f"AAC 48 kHz stereo, {actual_duration:.3f}s, {size_mib:.1f} MiB, fast start",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
