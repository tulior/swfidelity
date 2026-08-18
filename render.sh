#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
INPUT="${1:-$ROOT_DIR/badger.swf}"
OUTPUT="${2:-$ROOT_DIR/output/badger-4k-youtube.mp4}"

WIDTH="${WIDTH:-3840}"
HEIGHT="${HEIGHT:-2160}"
PRESET="${PRESET:-slow}"
VIDEO_BITRATE="${VIDEO_BITRATE:-40M}"
MAXRATE="${MAXRATE:-45M}"
BUFSIZE="${BUFSIZE:-90M}"
AUDIO_BITRATE="${AUDIO_BITRATE:-384k}"
RUFFLE_GRAPHICS="${RUFFLE_GRAPHICS:-vulkan}"
FORCE="${FORCE:-0}"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

for command_name in ffmpeg ffprobe python3 rg; do
    command -v "$command_name" >/dev/null 2>&1 || die "missing required command: $command_name"
done

ffmpeg -hide_banner -encoders 2>/dev/null | rg 'libx264' >/dev/null \
    || die 'FFmpeg was built without the libx264 encoder'
ffmpeg -hide_banner -filters 2>/dev/null | rg 'aresample' >/dev/null \
    || die 'FFmpeg was built without the aresample filter'

[[ -f "$INPUT" ]] || die "input SWF does not exist: $INPUT"
INPUT="$(cd -- "$(dirname -- "$INPUT")" && pwd -P)/$(basename -- "$INPUT")"

OUTPUT_DIR="$(dirname -- "$OUTPUT")"
mkdir -p -- "$OUTPUT_DIR"
OUTPUT_DIR="$(cd -- "$OUTPUT_DIR" && pwd -P)"
OUTPUT="$OUTPUT_DIR/$(basename -- "$OUTPUT")"

if [[ -e "$OUTPUT" && "$FORCE" != 1 ]]; then
    die "output already exists: $OUTPUT (set FORCE=1 to replace it)"
fi

read -r STAGE_WIDTH STAGE_HEIGHT FPS_NUM FPS_DEN FRAME_COUNT DURATION \
    < <("$ROOT_DIR/scripts/swf-info.py" --shell "$INPUT")
FPS="$FPS_NUM/$FPS_DEN"

printf 'Source:  %s (%sx%s, %s fps, %s frames, %ss)\n' \
    "$INPUT" "$STAGE_WIDTH" "$STAGE_HEIGHT" "$FPS" "$FRAME_COUNT" "$DURATION" >&2
printf 'Output:  %s (%sx%s, H.264 + AAC)\n' "$OUTPUT" "$WIDTH" "$HEIGHT" >&2

RENDERER="$ROOT_DIR/.tools/ruffle-exporter-0.5.0"
if [[ ! -x "$RENDERER" ]] || ! "$RENDERER" --help 2>&1 | rg -- '--raw' >/dev/null; then
    "$ROOT_DIR/scripts/bootstrap-ruffle.sh"
fi
[[ -x "$RENDERER" ]] || die "renderer bootstrap did not create $RENDERER"

mapfile -t AUDIO_STREAMS < <(
    ffprobe -v error -select_streams a -show_entries stream=index \
        -of csv=p=0 "$INPUT"
)
mapfile -t AUDIO_CHANNELS < <(
    ffprobe -v error -select_streams a -show_entries stream=channels \
        -of csv=p=0 "$INPUT"
)

AUDIO_ARGS=()
if ((${#AUDIO_STREAMS[@]} == 0)); then
    printf 'Audio:   no embedded stream; generating silence\n' >&2
    AUDIO_ARGS=(-f lavfi -i 'anullsrc=r=48000:cl=stereo')
    AUDIO_FILTER="[1:a:0]atrim=end=${DURATION},asetpts=N/SR/TB[aout]"
else
    printf 'Audio:   mixing %s embedded stream(s), then resampling to 48 kHz stereo\n' \
        "${#AUDIO_STREAMS[@]}" >&2
    AUDIO_ARGS=(-i "$INPUT")
    AUDIO_LABELS=''
    for ((audio_index = 0; audio_index < ${#AUDIO_STREAMS[@]}; audio_index++)); do
        AUDIO_LABELS+="[1:a:${audio_index}]"
    done

    if ((${#AUDIO_STREAMS[@]} == 1)); then
        AUDIO_FILTER="${AUDIO_LABELS}anull"
    else
        # SWF audio streams are additive. normalize=0 retains Flash's mix level;
        # in badger.swf the first stream is silence and the second is the program.
        AUDIO_FILTER="${AUDIO_LABELS}amix=inputs=${#AUDIO_STREAMS[@]}:duration=longest:dropout_transition=0:normalize=0"
    fi
    AUDIO_FILTER+=",aresample=48000:resampler=soxr:precision=28"
    ALL_MONO=1
    for channel_count in "${AUDIO_CHANNELS[@]}"; do
        [[ "$channel_count" == 1 ]] || ALL_MONO=0
    done
    if ((ALL_MONO)); then
        # Flash sends a mono program equally to both speakers. FFmpeg's generic
        # upmix applies a -3 dB matrix, so duplicate explicitly to retain level.
        AUDIO_FILTER+=",pan=stereo|c0=c0|c1=c0"
    else
        AUDIO_FILTER+=",aformat=sample_fmts=fltp:channel_layouts=stereo"
    fi
    AUDIO_FILTER+=",apad,atrim=end=${DURATION},asetpts=N/SR/TB[aout]"
fi

GOP=$(((FPS_NUM + FPS_DEN) / (2 * FPS_DEN)))
((GOP > 0)) || GOP=1

PARTIAL="$OUTPUT_DIR/.$(basename -- "${OUTPUT%.*}").partial.$$.mp4"
cleanup() {
    if [[ -f "$PARTIAL" ]]; then
        rm -f -- "$PARTIAL"
    fi
}
trap cleanup EXIT INT TERM

printf 'Render:  deterministic RGBA stream -> x264 (%s preset, %s target)\n' \
    "$PRESET" "$VIDEO_BITRATE" >&2

"$RENDERER" "$INPUT" --raw --frames all --silent \
    --width "$WIDTH" --height "$HEIGHT" --graphics "$RUFFLE_GRAPHICS" \
| ffmpeg -hide_banner -stats_period 5 -y \
    -f rawvideo -pixel_format rgba -video_size "${WIDTH}x${HEIGHT}" \
    -framerate "$FPS" -i pipe:0 \
    "${AUDIO_ARGS[@]}" \
    -filter_complex "$AUDIO_FILTER" \
    -map 0:v:0 -map '[aout]' \
    -frames:v "$FRAME_COUNT" -fps_mode cfr \
    -vf "scale=${WIDTH}:${HEIGHT}:out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=field_mode=prog:range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709" \
    -c:v libx264 -preset "$PRESET" -profile:v high -level:v 5.1 \
    -b:v "$VIDEO_BITRATE" -maxrate "$MAXRATE" -bufsize "$BUFSIZE" \
    -g "$GOP" -keyint_min "$GOP" -sc_threshold 0 -bf 2 \
    -x264-params 'open-gop=0:force-cfr=1' \
    -color_primaries bt709 -color_trc bt709 -colorspace bt709 -color_range tv \
    -c:a aac -b:a "$AUDIO_BITRATE" -ar 48000 -ac 2 \
    -t "$DURATION" -movflags +faststart \
    "$PARTIAL"

"$ROOT_DIR/scripts/validate-video.py" "$PARTIAL" --source "$INPUT" \
    --width "$WIDTH" --height "$HEIGHT"

mv -f -- "$PARTIAL" "$OUTPUT"
trap - EXIT INT TERM

PREVIEW="${OUTPUT%.*}-preview.jpg"
ffmpeg -hide_banner -loglevel error -y -ss 4 -i "$OUTPUT" -frames:v 1 \
    -q:v 2 "$PREVIEW"

printf 'Done:    %s\n' "$OUTPUT" >&2
printf 'Preview: %s\n' "$PREVIEW" >&2
