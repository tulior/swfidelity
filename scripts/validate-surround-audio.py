#!/usr/bin/env python3
"""Validate codecs, layouts, loudness, and true peaks of the surround master."""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import subprocess
import sys
import tempfile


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
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ]
    )


def measure(path: pathlib.Path, audio_index: int) -> dict[str, float]:
    with tempfile.NamedTemporaryFile(prefix="surround-loudnorm-", delete=False) as file:
        stats_path = pathlib.Path(file.name)
    try:
        filter_graph = (
            "loudnorm=I=-14:LRA=7:TP=-1.5:print_format=json:"
            f"stats_file={stats_path}"
        )
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostats",
                "-i",
                str(path),
                "-map",
                f"0:a:{audio_index}",
                "-af",
                filter_graph,
                "-f",
                "null",
                "-",
            ],
            check=True,
        )
        raw = json.loads(stats_path.read_text(encoding="utf-8"))
    finally:
        stats_path.unlink(missing_ok=True)

    result = {
        "integrated": float(raw["input_i"]),
        "true_peak": float(raw["input_tp"]),
        "lra": float(raw["input_lra"]),
    }
    if not all(math.isfinite(value) for value in result.values()):
        raise ValueError(f"audio stream {audio_index} has non-finite loudness data")
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("video", type=pathlib.Path)
    parser.add_argument("--target-i", type=float, default=-14.0)
    parser.add_argument("--i-tolerance", type=float, default=0.5)
    parser.add_argument("--true-peak-ceiling", type=float, default=-1.5)
    parser.add_argument("--peak-tolerance", type=float, default=0.15)
    args = parser.parse_args()

    metadata = probe(args.video)
    streams = metadata.get("streams", [])
    audios = [stream for stream in streams if stream.get("codec_type") == "audio"]
    expected = [
        # Native AAC is content-adaptive; this largely mono program averages
        # below the requested 384 kb/s even though that rate was configured.
        ("stereo", 2, 240_000),
        ("5.1", 6, 480_000),
    ]
    errors: list[str] = []
    measurements: list[dict[str, float]] = []

    if len(audios) != len(expected):
        errors.append(f"expected {len(expected)} audio streams, found {len(audios)}")

    for index, (layout, channels, minimum_bitrate) in enumerate(expected):
        if index >= len(audios):
            continue
        audio = audios[index]
        checks = {
            f"audio {index} codec": (audio.get("codec_name"), "aac"),
            f"audio {index} profile": (audio.get("profile"), "LC"),
            f"audio {index} sample rate": (int(audio.get("sample_rate", 0)), 48000),
            f"audio {index} channels": (audio.get("channels"), channels),
            f"audio {index} layout": (audio.get("channel_layout"), layout),
        }
        for label, (actual, wanted) in checks.items():
            if actual != wanted:
                errors.append(f"{label}: expected {wanted}, got {actual}")

        bitrate = int(audio.get("bit_rate", 0))
        if bitrate < minimum_bitrate:
            errors.append(
                f"audio {index} bitrate: expected at least {minimum_bitrate}, got {bitrate}"
            )

        try:
            measured = measure(args.video, index)
        except (subprocess.CalledProcessError, ValueError, KeyError, json.JSONDecodeError) as error:
            errors.append(f"audio {index} measurement failed: {error}")
            continue
        measurements.append(measured)
        if abs(measured["integrated"] - args.target_i) > args.i_tolerance:
            errors.append(
                f"audio {index} loudness: expected {args.target_i:+.1f} ± "
                f"{args.i_tolerance:.1f} LUFS, got {measured['integrated']:+.1f}"
            )
        if measured["true_peak"] > args.true_peak_ceiling + args.peak_tolerance:
            errors.append(
                f"audio {index} true peak: ceiling {args.true_peak_ceiling:+.1f} dBTP, "
                f"got {measured['true_peak']:+.1f}"
            )

    if errors:
        print("Surround audio validation failed:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1

    descriptions = []
    for index, measured in enumerate(measurements):
        descriptions.append(
            f"{expected[index][0]} {measured['integrated']:+.1f} LUFS/"
            f"{measured['true_peak']:+.1f} dBTP/{measured['lra']:.1f} LU LRA"
        )
    print(
        "Validated audio: AAC-LC 48 kHz, " + "; ".join(descriptions),
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
