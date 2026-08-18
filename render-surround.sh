#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
INPUT="${1:-$ROOT_DIR/badger.swf}"
VIDEO="${2:-$ROOT_DIR/output/badger-4k-youtube-hdr10.mp4}"
OUTPUT="${3:-$ROOT_DIR/output/badger-4k-youtube-hdr10-surround.mp4}"

AUDIO_BITRATE_STEREO="${AUDIO_BITRATE_STEREO:-384k}"
AUDIO_BITRATE_51="${AUDIO_BITRATE_51:-512k}"
TARGET_I="${TARGET_I:--14}"
TARGET_LRA="${TARGET_LRA:-7}"
TARGET_TP="${TARGET_TP:--1.5}"
FORCE="${FORCE:-0}"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

is_number() {
    [[ "$1" =~ ^-?[0-9]+([.][0-9]+)?$ ]]
}

for command_name in ffmpeg ffprobe python3 rg; do
    command -v "$command_name" >/dev/null 2>&1 \
        || die "missing required command: $command_name"
done

ffmpeg -hide_banner -encoders 2>/dev/null | rg ' A..... aac ' >/dev/null \
    || die 'FFmpeg was built without the native AAC encoder'
for filter_name in \
    adelay aecho aformat amix aresample asplit atrim highpass join loudnorm \
    lowpass pan volume; do
    ffmpeg -hide_banner -filters 2>/dev/null | rg " ${filter_name} " >/dev/null \
        || die "FFmpeg was built without the ${filter_name} filter"
done

is_number "$TARGET_I" || die "invalid TARGET_I: $TARGET_I"
is_number "$TARGET_LRA" || die "invalid TARGET_LRA: $TARGET_LRA"
is_number "$TARGET_TP" || die "invalid TARGET_TP: $TARGET_TP"

[[ -f "$INPUT" ]] || die "input SWF does not exist: $INPUT"
[[ -f "$VIDEO" ]] || die "video master does not exist: $VIDEO"
INPUT="$(cd -- "$(dirname -- "$INPUT")" && pwd -P)/$(basename -- "$INPUT")"
VIDEO="$(cd -- "$(dirname -- "$VIDEO")" && pwd -P)/$(basename -- "$VIDEO")"

OUTPUT_DIR="$(dirname -- "$OUTPUT")"
mkdir -p -- "$OUTPUT_DIR"
OUTPUT_DIR="$(cd -- "$OUTPUT_DIR" && pwd -P)"
OUTPUT="$OUTPUT_DIR/$(basename -- "$OUTPUT")"
if [[ -e "$OUTPUT" && "$FORCE" != 1 ]]; then
    die "output already exists: $OUTPUT (set FORCE=1 to replace it)"
fi

read -r _ _ _ _ FRAME_COUNT DURATION \
    < <("$ROOT_DIR/scripts/swf-info.py" --shell "$INPUT")

mapfile -t AUDIO_STREAMS < <(
    ffprobe -v error -select_streams a -show_entries stream=index \
        -of csv=p=0 "$INPUT"
)
((${#AUDIO_STREAMS[@]} > 0)) || die 'the SWF has no embedded audio streams'

# Reconstruct the SWF program mix first. The source file for this project has a
# silent low-rate stream plus the actual mono program stream, so normalize=0 is
# deliberate: a silent stream must not turn the program down.
AUDIO_LABELS=''
for ((audio_index = 0; audio_index < ${#AUDIO_STREAMS[@]}; audio_index++)); do
    AUDIO_LABELS+="[1:a:${audio_index}]"
done
if ((${#AUDIO_STREAMS[@]} == 1)); then
    SOURCE_MIX="${AUDIO_LABELS}anull"
else
    SOURCE_MIX="${AUDIO_LABELS}amix=inputs=${#AUDIO_STREAMS[@]}:duration=longest:dropout_transition=0:normalize=0"
fi

# This is a conservative mono-to-5.1 presentation, not a claim that discrete
# stems or Dolby Atmos objects exist. Center carries the intact program. Quiet,
# differently delayed front copies add width; filtered and decorrelated copies
# feed the surrounds; only bass below 120 Hz reaches LFE. The coefficients were
# chosen so the standard stereo fold-down remains phase-safe and unclipped.
UPMIX_FILTER="${SOURCE_MIX}"
UPMIX_FILTER+=",aresample=48000:resampler=soxr:precision=28"
UPMIX_FILTER+=",aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=mono"
UPMIX_FILTER+=",highpass=f=25:p=2,apad,atrim=end=${DURATION},asetpts=N/SR/TB"
UPMIX_FILTER+=",asplit=6[fl0][fr0][fc0][lfe0][bl0][br0];"
UPMIX_FILTER+="[fl0]highpass=f=80:p=2,adelay=7,volume=0.25[fl];"
UPMIX_FILTER+="[fr0]highpass=f=80:p=2,adelay=11,volume=0.25[fr];"
UPMIX_FILTER+="[fc0]volume=1.0[fc];"
UPMIX_FILTER+="[lfe0]lowpass=f=120:p=2,volume=0.20[lfe];"
UPMIX_FILTER+="[bl0]highpass=f=180:p=2,lowpass=f=10000:p=2"
UPMIX_FILTER+=",aecho=0.8:0.65:23|47:0.18|0.08,volume=0.14[bl];"
UPMIX_FILTER+="[br0]highpass=f=180:p=2,lowpass=f=10000:p=2"
UPMIX_FILTER+=",aecho=0.8:0.65:31|61:0.18|0.08,volume=0.14[br];"
UPMIX_FILTER+="[fl][fr][fc][lfe][bl][br]"
UPMIX_FILTER+="join=inputs=6:channel_layout=5.1"
UPMIX_FILTER+=":map=0.0-FL|1.0-FR|2.0-FC|3.0-LFE|4.0-BL|5.0-BR"
UPMIX_FILTER+=",atrim=end=${DURATION},asetpts=N/SR/TB"

OUTPUT_BASENAME="$(basename -- "${OUTPUT%.*}")"
STATS_FILE="$OUTPUT_DIR/.${OUTPUT_BASENAME}.loudnorm.$$.json"
PARTIAL="$OUTPUT_DIR/.${OUTPUT_BASENAME}.partial.$$.mp4"
cleanup() {
    rm -f -- "$STATS_FILE" "$PARTIAL"
}
trap cleanup EXIT INT TERM

printf 'Source:  %s (%s embedded audio stream(s))\n' \
    "$INPUT" "${#AUDIO_STREAMS[@]}" >&2
printf 'Video:   %s (video bitstream will be copied)\n' "$VIDEO" >&2
printf 'Output:  %s (AAC-LC stereo + 5.1)\n' "$OUTPUT" >&2
printf 'Master:  two-pass EBU R128, %s LUFS, %s dBTP ceiling\n' \
    "$TARGET_I" "$TARGET_TP" >&2

STATS_FILTER_PATH="${STATS_FILE//\\/\\\\}"
STATS_FILTER_PATH="${STATS_FILTER_PATH//:/\\:}"
ANALYSIS_FILTER="${UPMIX_FILTER}"
ANALYSIS_FILTER+=",loudnorm=I=${TARGET_I}:LRA=${TARGET_LRA}:TP=${TARGET_TP}"
ANALYSIS_FILTER+=":print_format=json:stats_file='${STATS_FILTER_PATH}'[analysis]"

printf 'Pass 1:  measuring the complete 5.1 presentation\n' >&2
ffmpeg -hide_banner -loglevel error -nostats \
    -i "$VIDEO" -i "$INPUT" \
    -filter_complex "$ANALYSIS_FILTER" -map '[analysis]' -f null -

read -r MEASURED_I MEASURED_TP MEASURED_LRA MEASURED_THRESH OFFSET \
    < <(python3 - "$STATS_FILE" <<'PY'
import json
import math
import pathlib
import sys

stats = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
keys = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")
values = [float(stats[key]) for key in keys]
if not all(math.isfinite(value) for value in values):
    raise SystemExit("loudness analysis did not produce finite measurements")
print(*(stats[key] for key in keys))
PY
)

printf 'Measured: %s LUFS, %s dBTP, %s LU LRA\n' \
    "$MEASURED_I" "$MEASURED_TP" "$MEASURED_LRA" >&2

MASTER_FILTER="${UPMIX_FILTER}"
MASTER_FILTER+=",loudnorm=I=${TARGET_I}:LRA=${TARGET_LRA}:TP=${TARGET_TP}"
MASTER_FILTER+=":measured_I=${MEASURED_I}:measured_TP=${MEASURED_TP}"
MASTER_FILTER+=":measured_LRA=${MEASURED_LRA}:measured_thresh=${MEASURED_THRESH}"
MASTER_FILTER+=":offset=${OFFSET}:linear=true:print_format=summary"
MASTER_FILTER+=",aresample=48000:resampler=soxr:precision=28"
MASTER_FILTER+=",atrim=end=${DURATION},asetpts=N/SR/TB,asplit=2[surround][fold];"
MASTER_FILTER+="[fold]pan=stereo"
MASTER_FILTER+="|FL=FL+0.70710678*FC+0.70710678*BL"
MASTER_FILTER+="|FR=FR+0.70710678*FC+0.70710678*BR[stereo]"

printf 'Pass 2:  mastering and encoding 384 kb/s stereo + 512 kb/s 5.1 targets\n' >&2
ffmpeg -hide_banner -stats_period 5 -y \
    -i "$VIDEO" -i "$INPUT" \
    -filter_complex "$MASTER_FILTER" \
    -map 0:v:0 -map '[stereo]' -map '[surround]' \
    -map_metadata 0 -map_chapters 0 \
    -c:v copy -tag:v hvc1 \
    -c:a aac -profile:a aac_low \
    -b:a:0 "$AUDIO_BITRATE_STEREO" -b:a:1 "$AUDIO_BITRATE_51" \
    -ar:a:0 48000 -ar:a:1 48000 \
    -metadata:s:a:0 language=und \
    -metadata:s:a:0 title='Stereo fold-down' \
    -metadata:s:a:0 handler_name='Stereo fold-down' \
    -metadata:s:a:1 language=und \
    -metadata:s:a:1 title='5.1 immersive upmix' \
    -metadata:s:a:1 handler_name='5.1 immersive upmix' \
    -disposition:a:0 default -disposition:a:1 0 \
    -frames:v "$FRAME_COUNT" -t "$DURATION" \
    -movflags +faststart+negative_cts_offsets \
    -use_editlist 0 -avoid_negative_ts disabled \
    -max_muxing_queue_size 2048 \
    "$PARTIAL"

printf 'Check:   HDR/video invariants, layouts, loudness, peaks, and full decode\n' >&2
"$ROOT_DIR/scripts/validate-hdr-video.py" "$PARTIAL" --source "$INPUT" \
    --audio-layouts stereo,5.1 --forbid-edit-lists
"$ROOT_DIR/scripts/validate-surround-audio.py" "$PARTIAL" \
    --target-i "$TARGET_I" --true-peak-ceiling "$TARGET_TP"
ffmpeg -hide_banner -loglevel error -i "$PARTIAL" \
    -map 0:v:0 -map 0:a -f null -

mv -f -- "$PARTIAL" "$OUTPUT"
rm -f -- "$STATS_FILE"
trap - EXIT INT TERM

printf 'Done:    %s\n' "$OUTPUT" >&2
sha256sum -- "$OUTPUT"
