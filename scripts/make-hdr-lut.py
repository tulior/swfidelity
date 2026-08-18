#!/usr/bin/env python3
"""Generate the deterministic Rec.709 SDR -> Rec.2020/PQ HDR 3D LUT.

The source RGB values are interpreted with the BT.709 opto-electronic transfer
function. Mid-tones are placed around HDR reference white while the upper end
is expanded smoothly, by luminance, to create real highlight headroom without
changing hue or sending large areas of this animation to extreme brightness.
"""

from __future__ import annotations

import argparse
import math
import pathlib
import tempfile


# Linear-light Rec.709 RGB -> linear-light Rec.2020 RGB, both D65.
REC709_TO_REC2020 = (
    (0.6274039, 0.3292830, 0.0433131),
    (0.0690973, 0.9195404, 0.0113623),
    (0.0163914, 0.0880133, 0.8955953),
)
REC709_LUMA = (0.2126, 0.7152, 0.0722)


def bt709_eotf(value: float) -> float:
    """Decode a BT.709 signal value to scene-linear light."""
    if value < 0.081:
        return value / 4.5
    return ((value + 0.099) / 1.099) ** (1.0 / 0.45)


def pq_oetf(nits: float) -> float:
    """Encode absolute luminance in cd/m² with SMPTE ST 2084 (PQ)."""
    m1 = 2610.0 / 16384.0
    m2 = 2523.0 / 32.0
    c1 = 3424.0 / 4096.0
    c2 = 2413.0 / 128.0
    c3 = 2392.0 / 128.0
    normalized = max(0.0, min(nits / 10000.0, 1.0))
    powered = normalized**m1
    return ((c1 + c2 * powered) / (1.0 + c3 * powered)) ** m2


def transform(
    red: float,
    green: float,
    blue: float,
    *,
    reference_white: float,
    peak: float,
    highlight_power: float,
) -> tuple[float, float, float]:
    linear_709 = tuple(bt709_eotf(value) for value in (red, green, blue))
    luminance = sum(weight * value for weight, value in zip(REC709_LUMA, linear_709))
    if luminance <= 1e-12:
        return (0.0, 0.0, 0.0)

    # Keep shadows/mid-tones on the reference-white slope, then introduce the
    # additional HDR brightness progressively near the top of the range.
    target_luminance = (
        reference_white * luminance
        + (peak - reference_white) * luminance**highlight_power
    )
    scale_nits = target_luminance / luminance

    linear_2020 = tuple(
        sum(matrix_value * channel for matrix_value, channel in zip(row, linear_709))
        for row in REC709_TO_REC2020
    )
    return tuple(pq_oetf(max(0.0, channel * scale_nits)) for channel in linear_2020)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=pathlib.Path)
    parser.add_argument("--size", type=int, default=65)
    parser.add_argument("--reference-white", type=float, default=203.0)
    parser.add_argument("--peak", type=float, default=600.0)
    parser.add_argument("--highlight-power", type=float, default=6.0)
    args = parser.parse_args()

    if args.size < 2:
        parser.error("--size must be at least 2")
    if not 0 < args.reference_white <= args.peak <= 10000:
        parser.error("require 0 < --reference-white <= --peak <= 10000")
    if not math.isfinite(args.highlight_power) or args.highlight_power < 1:
        parser.error("--highlight-power must be finite and at least 1")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="ascii",
        dir=args.output.parent,
        prefix=f".{args.output.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temporary = pathlib.Path(handle.name)
        handle.write('TITLE "Rec.709 SDR to Rec.2020 PQ HDR"\n')
        handle.write(f"# reference_white_nits={args.reference_white:g}\n")
        handle.write(f"# content_peak_nits={args.peak:g}\n")
        handle.write(f"# highlight_power={args.highlight_power:g}\n")
        handle.write(f"LUT_3D_SIZE {args.size}\n")
        handle.write("DOMAIN_MIN 0.0 0.0 0.0\n")
        handle.write("DOMAIN_MAX 1.0 1.0 1.0\n")

        divisor = args.size - 1
        # Adobe/Iridas .cube order: red changes fastest, then green, then blue.
        for blue_index in range(args.size):
            blue = blue_index / divisor
            for green_index in range(args.size):
                green = green_index / divisor
                for red_index in range(args.size):
                    red = red_index / divisor
                    converted = transform(
                        red,
                        green,
                        blue,
                        reference_white=args.reference_white,
                        peak=args.peak,
                        highlight_power=args.highlight_power,
                    )
                    handle.write("{:.9f} {:.9f} {:.9f}\n".format(*converted))

    temporary.replace(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
