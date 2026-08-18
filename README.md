# SWFidelity

Deterministic SWF-to-4K HDR remastering with conservation audits, Ruffle
rendering, and surround audio.

This project renders the Flash timeline deterministically with Ruffle, streams
the vector frames directly into FFmpeg, reconstructs the embedded SWF audio,
and writes YouTube-ready 4K SDR or HDR10 MP4 files. It does **not** use real-time
screen capture, so a slow WSL2 renderer cannot drop or duplicate animation
frames.

The original SWF and all rendered media are intentionally excluded from this
repository. Supply a legally obtained source file as `badger.swf`, or override
`INPUT` with its local path. Source artwork, animation, music, and other media
remain under their respective rights holders' terms and are not covered by the
repository's software license. See [SOURCE_ASSETS.md](SOURCE_ASSETS.md).

## Result

The SDR command converts `badger.swf` into:

```text
output/badger-4k-youtube.mp4
```

The output is 3840x2160, progressive H.264 High Profile, 25 fps, BT.709,
4:2:0, with 48 kHz stereo AAC. The native 550x400 (11:8) stage is fitted
inside the 16:9 frame without stretching or cropping. Ruffle renders the
vectors at the final resolution rather than enlarging a 550x400 screenshot.

The HDR command creates:

```text
output/badger-4k-youtube-hdr10.mp4
```

That master is HEVC Main10 (`hvc1`), 10-bit 4:2:0, Rec.2020 non-constant
luminance, and SMPTE ST 2084 (PQ). It carries both SMPTE ST 2086 mastering
display metadata and CEA-861.3 MaxCLL/MaxFALL metadata, which YouTube requires
for PQ HDR uploads. Audio, frame rate, frame count, and duration match the SDR
master.

The surround mastering command copies that already-validated HDR video without
another video encode and creates:

```text
output/badger-4k-youtube-hdr10-surround.mp4
```

It contains two 48 kHz AAC-LC tracks in YouTube's documented `Stereo + 5.1`
combination: a default 384 kb/s-target stereo fold-down and a 512 kb/s-target
5.1 presentation. Both are mastered to
-14 LUFS integrated with a -1.5 dBTP 5.1 ceiling. Keeping the stereo fallback
alongside 5.1 follows YouTube's current `Stereo + 5.1` upload guidance and gives
ordinary stereo/mobile playback a controlled, phase-safe mix.

The maximum-quality render adds vector supersampling and a restrained GPU
shader pass, producing these intermediate and final masters:

```text
output/badger-4k-youtube-hdr10-enhanced.mp4
output/badger-4k-youtube-hdr10-enhanced-surround.mp4
```

The authored Luminous Risograph variant preserves those technical controls but
adds an intentionally stylized ink-and-fluorescence treatment:

```text
output/badger-4k-youtube-hdr10-luminous-risograph.mp4
output/badger-4k-youtube-hdr10-luminous-risograph-surround.mp4
```

## SWF conservation audit and patcher

The source tool is deliberately whitelist-only. It decompresses and recursively
indexes SWF tags, preserves untouched logical tag records byte-for-byte, and
separates read-only audit from manifest-driven mutation and verification.

Run the Badger audit without rendering video:

```bash
make audit-swf
```

The full, machine-specific report is written to the ignored path
`output/audit/badger-swf-audit.json`. A reviewed, path-free result for the
reference source is committed as
[`audit/badger-swf-audit-summary.json`](audit/badger-swf-audit-summary.json).

Create an empty manifest locked to the source hash:

```bash
make swf-patch-template
```

Every proposed change needs A/B/C classification, evidence, the source hash,
and the target tag's expected hash. Creative class-D changes, Character ID
changes, display-list depth changes, frame/timeline changes, ActionScript
changes, and in-SWF audio changes are rejected. See
[`docs/swf-conservation.md`](docs/swf-conservation.md) for the manifest schema,
supported operations, and verification guarantees.

## Run

```bash
make render
make render-hdr
make render-surround
make render-enhanced
make render-enhanced-surround
make render-risograph
make render-risograph-surround
```

Or choose the input and output explicitly:

```bash
./render.sh badger.swf output/badger-4k-youtube.mp4
./render-hdr.sh badger.swf output/badger-4k-youtube-hdr10.mp4
./render-surround.sh badger.swf output/badger-4k-youtube-hdr10.mp4 \
  output/badger-4k-youtube-hdr10-surround.mp4
```

The first run downloads the pinned Ruffle 0.5.0 reproducible source archive,
checks its SHA-256, applies the small streaming-export patch in this repo, and
builds it in a pinned Rust Docker image. Later runs reuse the local binary.

Host requirements:

- Docker
- FFmpeg and FFprobe with `libx264`, `libx265`, `aac`, `libsoxr`, `lut3d`,
  `zscale`, `libplacebo`, and `cas`
- Python 3, curl, unzip, patch, sha256sum, and ripgrep
- a working Vulkan implementation (Mesa's software Vulkan driver is enough)

On Debian, the usual packages are:

```bash
sudo apt-get update
sudo apt-get install -y docker.io ffmpeg python3 curl unzip patch coreutils ripgrep mesa-vulkan-drivers
```

## Quality controls

Defaults follow YouTube's 2160p SDR upload guidance: H.264 High Profile,
40 Mb/s target VBR (45 Mb/s ceiling), two B-frames, closed GOP, BT.709,
AAC-LC at 48 kHz/384 kb/s, and MP4 fast start. The original 25 fps timeline
and exact 904-frame length are retained.

The HDR path is a real color-and-luminance transform, not an SDR file with HDR
tags pasted onto it. A generated 65³ tetrahedral 3D LUT decodes BT.709,
converts the linear-light primaries to Rec.2020, places HDR graphics white at
203 nits, expands only the upper highlights, and encodes absolute PQ. Content
is capped at 600 nits and mastered for a 1000-nit Rec.2020 display. A scan of
this animation found the opening white flash to be the brightest full frame,
so both MaxCLL and the conservative MaxFALL are signalled as 600 nits.

The HDR encoder targets 50 Mb/s VBR (56 Mb/s ceiling), inside YouTube's
recommended 44–56 Mb/s range for standard-frame-rate 2160p HDR. YouTube will
generate an SDR fallback from the HDR upload. See YouTube's
[HDR upload requirements](https://support.google.com/youtube/answer/7126552)
and [upload encoding settings](https://support.google.com/youtube/answer/1722171).

### Enhanced vector/shader path

The enhanced target does not run an AI upscaler over the finished video. The
source is vector artwork, so it renders the vectors at 7680x4320 with Ruffle's
4x MSAA mode, then uses libplacebo's GPU shaders to downsample to 3840x2160 in
linear light with EWA Lanczos and 0.8 antiringing. A very mild 0.05
contrast-adaptive sharpen restores edge presence after reduction. This happens
before the 65³ HDR LUT and the final error-diffused 10-bit conversion.

That combination improves diagonal and sub-pixel edge coverage without the
halos, thickened outlines, invented texture, or temporal wobble caused by
aggressive sharpening and raster-oriented AI upscalers. Debanding and film
grain remain disabled because the artwork intentionally uses flat colors and
grain would consume YouTube bitrate. No frame interpolation or motion blur is
introduced. Expect this mode to take substantially longer than direct 4K.

The quality controls can be overridden deliberately:

```bash
SUPERSAMPLE=2 RUFFLE_QUALITY=high QUALITY_ANTIRINGING=0.8 \
QUALITY_CAS=0.05 ./render-hdr.sh badger.swf output/enhanced.mp4
```

`RUFFLE_QUALITY=16x16` remains available for pathological thin-line material,
but at an 8K working resolution it provides negligible improvement for this SWF
after downsampling and costs substantially more render time.

### Luminous Risograph authored look

The risograph target uses the same 7680x4320 vector render and linear-light EWA
reduction, but replaces neutral sharpening with
`shaders/luminous-risograph.glsl`. The custom libplacebo shader gives the red,
green, and blue ink plates different subpixel registration, preserves a stable
black key plate, adds restrained ink spread, and derives deterministic paper
tooth from output coordinates. Only plate registration breathes slowly; the
texture remains fixed to the canvas and cannot crawl between frames.

A separate quarter-resolution emissive branch is thresholded and blurred in
linear light, then returned to 4K and added beneath the sharp ink layer. This is
both the conventional bloom construction and a better visual fit than blurring
the full-resolution drawing. The HDR transform follows the authored look, so
white ink and saturated accents can use the 600-nit highlight range while black
outlines remain controlled.

The default look controls are deliberately narrow but overridable:

```bash
RISO_BLOOM_SIGMA=11 RISO_BLOOM_OPACITY=0.10 make render-risograph
```

## Surround audio and the Atmos limitation

`badger.swf` contains one usable 44.1 kHz mono MP3 stream at only 64 kb/s (plus
a silent low-rate stream). That is the hard source-quality ceiling. A genuine
Dolby Atmos master cannot be recovered from a mono composite: [Atmos
production](https://professional.dolby.com/gaming/gaming-getting-started/dolby-atmos-documentation/)
needs separate beds/objects or stems, 3D position metadata, and a Dolby Atmos
Renderer export such as ADM BWF before delivery encoding. Merely duplicating the
mono track into extra channels and changing a codec label would not be Atmos.

The implemented 5.1 presentation is deliberately conservative:

- the intact program is anchored in the center channel;
- quiet, differently delayed high-passed copies add front width;
- separately filtered and decorrelated ambience feeds the surrounds;
- only content below 120 Hz is sent quietly to LFE;
- the standard center/surround fold-down coefficients produce the stereo track;
- two-pass EBU R128 processing controls integrated loudness and true peaks.

For this source, that is more faithful than aggressive source separation or
invented height channels. The validator measures the encoded AAC tracks, not
just the pre-encode filter output. The reference result is approximately
-14.0 LUFS/-1.5 dBTP for 5.1 and -14.1 LUFS/-2.8 dBTP for stereo.
The MP4 uses signed composition offsets to keep every stream at time zero
without MP4 edit lists, and moves `moov` ahead of media data for fast start.

As of August 2026, YouTube's documented immersive ingest format is [Eclipsa
Audio](https://support.google.com/youtube/answer/4603579), not Dolby Atmos. Its
Eclipsa/Content Manager delivery documentation is restricted to eligible
label/distributor partners and recommends 48 kHz plus
128 kb/s per channel for compressed delivery (or 24-bit lossless PCM). If this
project later obtains real stems and an eligible delivery account, those stems
should be authored as an IAMF/Eclipsa mix rather than transcoding this synthetic
5.1 upmix and calling it Atmos.

Useful environment overrides:

```bash
PRESET=medium VIDEO_BITRATE=35M MAXRATE=45M ./render.sh badger.swf output/fast.mp4
FORCE=1 ./render.sh badger.swf output/badger-4k-youtube.mp4
RUFFLE_GRAPHICS=gl ./render.sh badger.swf output/gl-fallback.mp4
PRESET=medium FORCE=1 ./render-hdr.sh badger.swf output/badger-4k-youtube-hdr10.mp4
```

`PRESET=slow` is the quality-oriented default. `FORCE=1` permits replacing an
existing final file; partial renders are always written to a temporary file and
removed after an error.

HDR grade controls are exposed for deliberate re-grading:

```bash
HDR_REFERENCE_WHITE=203 HDR_PEAK=600 HDR_MAX_FALL=600 \
  ./render-hdr.sh badger.swf output/custom-hdr10.mp4
```

Keep `HDR_MAX_FALL` at or above the measured maximum frame-average light level
and no higher than `HDR_PEAK`. Changing those values without inspecting the
whole program can create misleading HDR metadata.

## Pipeline layout

- `render.sh` — metadata-driven render, audio mix, and encode
- `render-hdr.sh` — controlled Rec.709-to-HDR10 grade and Main10 encode
- `render-surround.sh` — two-pass stereo/5.1 mastering without re-encoding video
- `scripts/swf-info.py` — reads the SWF header without third-party packages
- `scripts/swf-conserve.py` — read-only audit and whitelist-only conservation CLI
- `scripts/swf_conserve.py` — byte-span parser, patch engine, and invariant verifier
- `docs/swf-conservation.md` — patch policy and manifest reference
- `scripts/bootstrap-ruffle.sh` — reproducible renderer build
- `scripts/make-hdr-lut.py` — generates the Rec.709-to-Rec.2020/PQ 3D LUT
- `patches/ruffle-exporter-raw.patch` — adds bounded-memory raw RGBA streaming
- `patches/ruffle-exporter-quality.patch` — exposes Ruffle's stage MSAA setting
- `shaders/luminous-risograph.glsl` — deterministic authored ink-plate shader
- `scripts/validate-video.py` — verifies frames, timing, codecs, color tags,
  audio, and MP4 fast-start placement
- `scripts/validate-hdr-video.py` — additionally verifies 10-bit HDR signaling,
  ST 2086 mastering data, and MaxCLL/MaxFALL on decoded frames
- `scripts/validate-surround-audio.py` — measures encoded layouts, bitrates,
  integrated loudness, loudness range, and true peaks
- `scripts/docker/Dockerfile.ruffle-builder` — pinned Rust/Java build image

Run validation independently with:

```bash
make validate
make validate-hdr
make validate-surround
make validate-enhanced
make validate-risograph
```

Run the source-patcher unit tests without rendering any media:

```bash
make test-patcher
```

## License and attribution

Except where noted otherwise, the original software in this repository is
dual-licensed under your choice of the [MIT License](LICENSE) or the
[Apache License 2.0](LICENSE-APACHE). Ruffle-derived patch context and all
third-party components remain under their own licenses; see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

The software licenses do not grant rights to the input SWF, embedded assets, or
generated remasters. This project is unofficial and is not endorsed by Ruffle,
the original work's creators, or its rights holders.
