#!/usr/bin/env python3
"""Validate the HDR10 invariants of the generated YouTube upload."""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from fractions import Fraction
from typing import BinaryIO


def run_json(command: list[str]) -> dict[str, object]:
    process = subprocess.run(
        command,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    return json.loads(process.stdout)


def probe(path: pathlib.Path) -> dict[str, object]:
    return run_json(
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
        ]
    )


def first_video_frame(path: pathlib.Path) -> dict[str, object]:
    result = run_json(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-read_intervals",
            "%+#1",
            "-show_frames",
            "-of",
            "json",
            str(path),
        ]
    )
    frames = result.get("frames", [])
    return frames[0] if frames else {}


def read_swf(path: pathlib.Path) -> dict[str, object]:
    return run_json(
        [str(pathlib.Path(__file__).with_name("swf-info.py")), str(path)]
    )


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


def child_boxes(
    handle: BinaryIO, start: int, end: int
) -> list[tuple[bytes, int, int]]:
    boxes: list[tuple[bytes, int, int]] = []
    position = start
    while position + 8 <= end:
        handle.seek(position)
        header = handle.read(16)
        if len(header) < 8:
            break
        size = int.from_bytes(header[:4], "big")
        box_type = header[4:8]
        header_size = 8
        if size == 1:
            if len(header) < 16:
                break
            size = int.from_bytes(header[8:16], "big")
            header_size = 16
        elif size == 0:
            size = end - position
        if size < header_size or position + size > end:
            break
        boxes.append((box_type, position + header_size, position + size))
        position += size
    return boxes


def has_edit_list(path: pathlib.Path) -> bool:
    with path.open("rb") as handle:
        top_level = child_boxes(handle, 0, path.stat().st_size)
        for box_type, moov_start, moov_end in top_level:
            if box_type != b"moov":
                continue
            for child_type, trak_start, trak_end in child_boxes(
                handle, moov_start, moov_end
            ):
                if child_type != b"trak":
                    continue
                for trak_type, edts_start, edts_end in child_boxes(
                    handle, trak_start, trak_end
                ):
                    if trak_type != b"edts":
                        continue
                    if any(
                        edit_type == b"elst"
                        for edit_type, _, _ in child_boxes(
                            handle, edts_start, edts_end
                        )
                    ):
                        return True
    return False


def rational(value: object) -> Fraction:
    return Fraction(str(value))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("video", type=pathlib.Path)
    parser.add_argument("--source", type=pathlib.Path, required=True)
    parser.add_argument("--width", type=int, default=3840)
    parser.add_argument("--height", type=int, default=2160)
    parser.add_argument("--peak", type=int, default=600)
    parser.add_argument("--max-fall", type=int, default=600)
    parser.add_argument("--mastering-peak", type=int, default=1000)
    parser.add_argument(
        "--audio-layouts",
        default="stereo",
        help="comma-separated expected layouts in stream order (default: stereo)",
    )
    parser.add_argument(
        "--forbid-edit-lists",
        action="store_true",
        help="fail if any MP4 track contains an edit list",
    )
    args = parser.parse_args()

    expected_audio_layouts = [
        layout.strip() for layout in args.audio_layouts.split(",") if layout.strip()
    ]
    layout_channels = {"mono": 1, "stereo": 2, "5.1": 6}
    unsupported_layouts = [
        layout for layout in expected_audio_layouts if layout not in layout_channels
    ]
    if unsupported_layouts:
        parser.error(f"unsupported audio layout(s): {', '.join(unsupported_layouts)}")

    source = read_swf(args.source)
    metadata = probe(args.video)
    frame = first_video_frame(args.video)
    streams = metadata.get("streams", [])
    videos = [stream for stream in streams if stream.get("codec_type") == "video"]
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    errors: list[str] = []

    if len(videos) != 1:
        errors.append(f"expected one video stream, found {len(videos)}")
    if len(audios) != len(expected_audio_layouts):
        errors.append(
            f"expected {len(expected_audio_layouts)} audio stream(s), found {len(audios)}"
        )

    if videos:
        video = videos[0]
        expected_fps = Fraction(int(source["fps_num"]), int(source["fps_den"]))
        actual_fps = Fraction(video.get("avg_frame_rate", "0/1"))
        checks = {
            "video codec": (video.get("codec_name"), "hevc"),
            "profile": (video.get("profile"), "Main 10"),
            "MP4 codec tag": (video.get("codec_tag_string"), "hvc1"),
            "width": (video.get("width"), args.width),
            "height": (video.get("height"), args.height),
            "pixel format": (video.get("pix_fmt"), "yuv420p10le"),
            "frame rate": (actual_fps, expected_fps),
            "frame count": (
                int(video.get("nb_read_frames", -1)),
                int(source["frame_count"]),
            ),
            "field order": (video.get("field_order"), "progressive"),
            "color range": (video.get("color_range"), "tv"),
            "color primaries": (video.get("color_primaries"), "bt2020"),
            "color transfer": (video.get("color_transfer"), "smpte2084"),
            "color space": (video.get("color_space"), "bt2020nc"),
        }
        for label, (actual, expected) in checks.items():
            if actual != expected:
                errors.append(f"{label}: expected {expected}, got {actual}")

    for audio_index, expected_layout in enumerate(expected_audio_layouts):
        if audio_index >= len(audios):
            break
        audio = audios[audio_index]
        checks = {
            f"audio {audio_index} codec": (audio.get("codec_name"), "aac"),
            f"audio {audio_index} profile": (audio.get("profile"), "LC"),
            f"audio {audio_index} sample rate": (
                int(audio.get("sample_rate", 0)),
                48000,
            ),
            f"audio {audio_index} channels": (
                audio.get("channels"),
                layout_channels[expected_layout],
            ),
            f"audio {audio_index} layout": (
                audio.get("channel_layout"),
                expected_layout,
            ),
        }
        for label, (actual, expected) in checks.items():
            if actual != expected:
                errors.append(f"{label}: expected {expected}, got {actual}")

    side_data = frame.get("side_data_list", []) if frame else []
    mastering = next(
        (
            item
            for item in side_data
            if item.get("side_data_type") == "Mastering display metadata"
        ),
        None,
    )
    content_light = next(
        (
            item
            for item in side_data
            if item.get("side_data_type") == "Content light level metadata"
        ),
        None,
    )
    if mastering is None:
        errors.append("missing SMPTE ST 2086 mastering-display metadata")
    else:
        expected_mastering = {
            "red_x": Fraction(35400, 50000),
            "red_y": Fraction(14600, 50000),
            "green_x": Fraction(8500, 50000),
            "green_y": Fraction(39850, 50000),
            "blue_x": Fraction(6550, 50000),
            "blue_y": Fraction(2300, 50000),
            "white_point_x": Fraction(15635, 50000),
            "white_point_y": Fraction(16450, 50000),
            "min_luminance": Fraction(1, 10000),
            "max_luminance": Fraction(args.mastering_peak, 1),
        }
        for label, expected in expected_mastering.items():
            try:
                actual = rational(mastering.get(label, "-1"))
            except (ValueError, ZeroDivisionError):
                errors.append(f"mastering {label}: invalid value {mastering.get(label)!r}")
                continue
            if actual != expected:
                errors.append(f"mastering {label}: expected {expected}, got {actual}")

    if content_light is None:
        errors.append("missing CEA-861.3 content-light metadata")
    else:
        checks = {
            "MaxCLL": (content_light.get("max_content"), args.peak),
            "MaxFALL": (content_light.get("max_average"), args.max_fall),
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
    if args.forbid_edit_lists and has_edit_list(args.video):
        errors.append("MP4 contains an edit list")

    if errors:
        print("HDR validation failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    size_mib = args.video.stat().st_size / (1024 * 1024)
    print(
        "Validated HDR10: "
        f"{args.width}x{args.height}, {source['fps_num']}/{source['fps_den']} fps, "
        f"{source['frame_count']} frames, HEVC Main10/yuv420p10le/Rec.2020/PQ, "
        f"ST 2086 + MaxCLL {args.peak}/MaxFALL {args.max_fall}, "
        f"AAC 48 kHz {'+'.join(expected_audio_layouts)}, "
        f"{actual_duration:.3f}s, {size_mib:.1f} MiB, fast start"
        f"{', no edit lists' if args.forbid_edit_lists else ''}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
