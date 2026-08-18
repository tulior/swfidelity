#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
INPUT="${1:-$ROOT_DIR/badger.swf}"
OUTPUT="${2:-$ROOT_DIR/output/badger-4k-youtube-hdr10.mp4}"

WIDTH="${WIDTH:-3840}"
HEIGHT="${HEIGHT:-2160}"
PRESET="${PRESET:-slow}"
VIDEO_BITRATE="${VIDEO_BITRATE:-50M}"
MAXRATE="${MAXRATE:-56M}"
BUFSIZE="${BUFSIZE:-112M}"
AUDIO_BITRATE="${AUDIO_BITRATE:-384k}"
RUFFLE_GRAPHICS="${RUFFLE_GRAPHICS:-vulkan}"
FORCE="${FORCE:-0}"

# Optional archival-quality vector supersampling. The enhanced Make target uses
# 2x spatial supersampling plus Ruffle's native high-quality MSAA, then
# downsamples in linear light with a GPU shader before the HDR transform.
SUPERSAMPLE="${SUPERSAMPLE:-1}"
RUFFLE_QUALITY="${RUFFLE_QUALITY:-high}"
QUALITY_DOWNSCALER="${QUALITY_DOWNSCALER:-ewa_lanczos}"
QUALITY_ANTIRINGING="${QUALITY_ANTIRINGING:-0.8}"
QUALITY_CAS="${QUALITY_CAS:-0}"
LIBPLACEBO_DEVICE="${LIBPLACEBO_DEVICE:-0}"

# Optional authored look. The risograph mode is deliberately separate from the
# neutral quality path: it alters palette, registration, texture, and bloom.
VIDEO_STYLE="${VIDEO_STYLE:-none}"
RISO_SHADER="${RISO_SHADER:-$ROOT_DIR/shaders/luminous-risograph.glsl}"
RISO_BLOOM_SIGMA="${RISO_BLOOM_SIGMA:-11}"
RISO_BLOOM_OPACITY="${RISO_BLOOM_OPACITY:-0.10}"

# HDR grade. Reference white follows common HDR graphics practice; extra
# brightness is introduced progressively in the highlights and capped safely
# for this flat-color animation.
HDR_REFERENCE_WHITE="${HDR_REFERENCE_WHITE:-203}"
HDR_PEAK="${HDR_PEAK:-600}"
HDR_MAX_FALL="${HDR_MAX_FALL:-$HDR_PEAK}"
HDR_MASTERING_PEAK="${HDR_MASTERING_PEAK:-1000}"
HDR_HIGHLIGHT_POWER="${HDR_HIGHLIGHT_POWER:-6}"
HDR_LUT_SIZE="${HDR_LUT_SIZE:-65}"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

is_unsigned_number() {
    [[ "$1" =~ ^[0-9]+([.][0-9]+)?$ ]]
}

for command_name in ffmpeg ffprobe python3 rg; do
    command -v "$command_name" >/dev/null 2>&1 || die "missing required command: $command_name"
done

ffmpeg -hide_banner -encoders 2>/dev/null | rg 'libx265' >/dev/null \
    || die 'FFmpeg was built without the libx265 encoder'
for filter_name in aresample lut3d zscale; do
    ffmpeg -hide_banner -filters 2>/dev/null | rg " ${filter_name} " >/dev/null \
        || die "FFmpeg was built without the ${filter_name} filter"
done
ffmpeg -hide_banner -pix_fmts 2>/dev/null | rg 'yuv420p10le' >/dev/null \
    || die 'FFmpeg lacks the yuv420p10le pixel format'

for value in \
    "$HDR_REFERENCE_WHITE" "$HDR_PEAK" "$HDR_MAX_FALL" \
    "$HDR_MASTERING_PEAK" "$HDR_HIGHLIGHT_POWER"; do
    is_unsigned_number "$value" || die "invalid HDR numeric value: $value"
done
[[ "$HDR_PEAK" =~ ^[0-9]+$ ]] || die 'HDR_PEAK must be an integer number of nits'
[[ "$HDR_REFERENCE_WHITE" =~ ^[0-9]+$ ]] \
    || die 'HDR_REFERENCE_WHITE must be an integer number of nits'
[[ "$HDR_MAX_FALL" =~ ^[0-9]+$ ]] || die 'HDR_MAX_FALL must be an integer number of nits'
[[ "$HDR_MASTERING_PEAK" =~ ^[0-9]+$ ]] \
    || die 'HDR_MASTERING_PEAK must be an integer number of nits'
[[ "$HDR_LUT_SIZE" =~ ^[0-9]+$ ]] || die 'HDR_LUT_SIZE must be an integer'
[[ "$SUPERSAMPLE" =~ ^[0-9]+$ ]] || die 'SUPERSAMPLE must be an integer'
((SUPERSAMPLE == 1 || SUPERSAMPLE == 2)) \
    || die 'SUPERSAMPLE must be 1 or 2'
is_unsigned_number "$QUALITY_ANTIRINGING" \
    || die "invalid QUALITY_ANTIRINGING: $QUALITY_ANTIRINGING"
is_unsigned_number "$QUALITY_CAS" || die "invalid QUALITY_CAS: $QUALITY_CAS"
is_unsigned_number "$RISO_BLOOM_SIGMA" \
    || die "invalid RISO_BLOOM_SIGMA: $RISO_BLOOM_SIGMA"
is_unsigned_number "$RISO_BLOOM_OPACITY" \
    || die "invalid RISO_BLOOM_OPACITY: $RISO_BLOOM_OPACITY"
python3 - \
    "$QUALITY_ANTIRINGING" "$QUALITY_CAS" \
    "$RISO_BLOOM_SIGMA" "$RISO_BLOOM_OPACITY" <<'PY'
import sys

antiringing, cas, bloom_sigma, bloom_opacity = (
    float(value) for value in sys.argv[1:]
)
if not 0.0 <= antiringing <= 1.0:
    raise SystemExit("error: QUALITY_ANTIRINGING must be between 0 and 1")
if not 0.0 <= cas <= 1.0:
    raise SystemExit("error: QUALITY_CAS must be between 0 and 1")
if not 0.0 < bloom_sigma <= 100.0:
    raise SystemExit("error: RISO_BLOOM_SIGMA must be greater than 0 and at most 100")
if not 0.0 <= bloom_opacity <= 1.0:
    raise SystemExit("error: RISO_BLOOM_OPACITY must be between 0 and 1")
PY
case "$VIDEO_STYLE" in
    none)
        ;;
    luminous-risograph)
        ((SUPERSAMPLE == 2)) \
            || die 'VIDEO_STYLE=luminous-risograph requires SUPERSAMPLE=2'
        [[ -f "$RISO_SHADER" ]] || die "risograph shader does not exist: $RISO_SHADER"
        ;;
    *)
        die "unsupported VIDEO_STYLE: $VIDEO_STYLE"
        ;;
esac
((HDR_REFERENCE_WHITE > 0)) || die 'HDR_REFERENCE_WHITE must be positive'
((HDR_PEAK >= HDR_REFERENCE_WHITE && HDR_PEAK <= HDR_MASTERING_PEAK)) \
    || die 'require HDR_REFERENCE_WHITE <= HDR_PEAK <= HDR_MASTERING_PEAK'
((HDR_MAX_FALL > 0 && HDR_MAX_FALL <= HDR_PEAK)) \
    || die 'require 0 < HDR_MAX_FALL <= HDR_PEAK'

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
printf 'Output:  %s (%sx%s, HEVC Main10 HDR10 + AAC)\n' \
    "$OUTPUT" "$WIDTH" "$HEIGHT" >&2
printf 'Grade:   Rec.709 -> Rec.2020/PQ, %s-nit white, %s-nit peak\n' \
    "$HDR_REFERENCE_WHITE" "$HDR_PEAK" >&2

RENDERER="$ROOT_DIR/.tools/ruffle-exporter-0.5.0"
if [[ ! -x "$RENDERER" ]] \
    || ! "$RENDERER" --help 2>&1 | rg -- '--raw' >/dev/null \
    || ! "$RENDERER" --help 2>&1 | rg -- '--quality' >/dev/null; then
    "$ROOT_DIR/scripts/bootstrap-ruffle.sh"
fi
[[ -x "$RENDERER" ]] || die "renderer bootstrap did not create $RENDERER"

RENDER_WIDTH=$((WIDTH * SUPERSAMPLE))
RENDER_HEIGHT=$((HEIGHT * SUPERSAMPLE))
FFMPEG_DEVICE_ARGS=()
QUALITY_FILTER=''
if ((SUPERSAMPLE == 2)); then
    for filter_name in cas libplacebo setparams; do
        ffmpeg -hide_banner -filters 2>/dev/null | rg " ${filter_name} " >/dev/null \
            || die "FFmpeg was built without the ${filter_name} filter"
    done
    FFMPEG_DEVICE_ARGS=(
        -init_hw_device "vulkan=quality:${LIBPLACEBO_DEVICE}"
        -filter_hw_device quality
    )
    QUALITY_FILTER="setparams=range=full:color_primaries=bt709"
    QUALITY_FILTER+=":color_trc=bt709:colorspace=gbr"
    QUALITY_FILTER+=",libplacebo=w=${WIDTH}:h=${HEIGHT}:format=gbrp16le"
    QUALITY_FILTER+=":downscaler=${QUALITY_DOWNSCALER}"
    QUALITY_FILTER+=":antiringing=${QUALITY_ANTIRINGING}"
    QUALITY_FILTER+=":sigmoid=1:disable_linear=0:dithering=none"
    if [[ "$VIDEO_STYLE" == luminous-risograph ]]; then
        QUALITY_FILTER+=":custom_shader_path=${RISO_SHADER}"
    fi
    if [[ "$QUALITY_CAS" != 0 && "$QUALITY_CAS" != 0.0 ]]; then
        QUALITY_FILTER+=",cas=strength=${QUALITY_CAS}"
    fi
    QUALITY_FILTER+=","
fi

LUT_DIR="$ROOT_DIR/.cache/hdr"
mkdir -p -- "$LUT_DIR"
LUT="$LUT_DIR/sdr709-to-hdr10-rw${HDR_REFERENCE_WHITE}-p${HDR_PEAK}-h${HDR_HIGHLIGHT_POWER}-s${HDR_LUT_SIZE}.cube"
"$ROOT_DIR/scripts/make-hdr-lut.py" "$LUT" \
    --size "$HDR_LUT_SIZE" \
    --reference-white "$HDR_REFERENCE_WHITE" \
    --peak "$HDR_PEAK" \
    --highlight-power "$HDR_HIGHLIGHT_POWER"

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
        AUDIO_FILTER="${AUDIO_LABELS}amix=inputs=${#AUDIO_STREAMS[@]}:duration=longest:dropout_transition=0:normalize=0"
    fi
    AUDIO_FILTER+=",aresample=48000:resampler=soxr:precision=28"
    ALL_MONO=1
    for channel_count in "${AUDIO_CHANNELS[@]}"; do
        [[ "$channel_count" == 1 ]] || ALL_MONO=0
    done
    if ((ALL_MONO)); then
        AUDIO_FILTER+=",pan=stereo|c0=c0|c1=c0"
    else
        AUDIO_FILTER+=",aformat=sample_fmts=fltp:channel_layouts=stereo"
    fi
    AUDIO_FILTER+=",apad,atrim=end=${DURATION},asetpts=N/SR/TB[aout]"
fi

GOP=$(((FPS_NUM + FPS_DEN) / (2 * FPS_DEN)))
((GOP > 0)) || GOP=1
MASTERING_LUMA=$((HDR_MASTERING_PEAK * 10000))
MASTER_DISPLAY="G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(${MASTERING_LUMA},1)"
X265_PARAMS="hdr10=1:hdr10-opt=1:repeat-headers=1:open-gop=0:high-tier=1"
X265_PARAMS+=":keyint=${GOP}:min-keyint=${GOP}:scenecut=0"
X265_PARAMS+=":colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:range=limited"
X265_PARAMS+=":master-display=${MASTER_DISPLAY}:max-cll=${HDR_PEAK},${HDR_MAX_FALL}"

HDR_FILTER="format=gbrpf32le"
HDR_FILTER+=",lut3d=file='${LUT}':interp=tetrahedral"
HDR_FILTER+=",setparams=range=full:color_primaries=bt2020:color_trc=smpte2084:colorspace=gbr"
HDR_FILTER+=",zscale=matrixin=gbr:rangein=full:primariesin=bt2020:transferin=smpte2084"
HDR_FILTER+=":matrix=bt2020nc:range=limited:primaries=bt2020:transfer=smpte2084"
HDR_FILTER+=":chromal=left:dither=error_diffusion"
HDR_FILTER+=",format=yuv420p10le"
HDR_FILTER+=",setparams=field_mode=prog:range=limited:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"

if [[ "$VIDEO_STYLE" == luminous-risograph ]]; then
    for filter_name in blend curves gblur; do
        ffmpeg -hide_banner -filters 2>/dev/null | rg " ${filter_name} " >/dev/null \
            || die "FFmpeg was built without the ${filter_name} filter"
    done

    SDR_TO_LINEAR="zscale=matrixin=gbr:rangein=full:primariesin=bt709:transferin=bt709"
    SDR_TO_LINEAR+=":matrix=gbr:range=full:primaries=bt709:transfer=linear:npl=100"
    LINEAR_TO_SDR="zscale=matrixin=gbr:rangein=full:primariesin=bt709:transferin=linear"
    LINEAR_TO_SDR+=":matrix=gbr:range=full:primaries=bt709:transfer=bt709:npl=100"
    BLOOM_WIDTH=$(((WIDTH + 3) / 4))
    BLOOM_HEIGHT=$(((HEIGHT + 3) / 4))
    BLOOM_SIGMA_LOWRES="$({ python3 - "$RISO_BLOOM_SIGMA" <<'PY'
import sys

print(f"{float(sys.argv[1]) / 4.0:.6g}")
PY
    } 2>/dev/null)"
    EMIT_TO_LINEAR="zscale=w=${BLOOM_WIDTH}:h=${BLOOM_HEIGHT}:filter=bilinear"
    EMIT_TO_LINEAR+=":matrixin=gbr:rangein=full:primariesin=bt709:transferin=bt709"
    EMIT_TO_LINEAR+=":matrix=gbr:range=full:primaries=bt709:transfer=linear:npl=100"
    HALO_TO_FULL="zscale=w=${WIDTH}:h=${HEIGHT}:filter=bilinear"
    HALO_TO_FULL+=":matrixin=gbr:rangein=full:primariesin=bt709:transferin=linear"
    HALO_TO_FULL+=":matrix=gbr:range=full:primaries=bt709:transfer=linear:npl=100"

    VIDEO_GRAPH="[0:v:0]${QUALITY_FILTER}format=gbrpf32le,split=2[riso_base][riso_emit];"
    VIDEO_GRAPH+="[riso_base]${SDR_TO_LINEAR}[riso_base_linear];"
    VIDEO_GRAPH+="[riso_emit]${EMIT_TO_LINEAR}"
    VIDEO_GRAPH+=",curves=master='0/0 0.22/0 0.50/0.16 1/1'"
    VIDEO_GRAPH+=",gblur=sigma=${BLOOM_SIGMA_LOWRES}:steps=2"
    VIDEO_GRAPH+=",${HALO_TO_FULL}[riso_halo];"
    VIDEO_GRAPH+="[riso_base_linear][riso_halo]"
    VIDEO_GRAPH+="blend=all_mode=addition:all_opacity=${RISO_BLOOM_OPACITY}"
    VIDEO_GRAPH+=",${LINEAR_TO_SDR},${HDR_FILTER}[vout]"
else
    VIDEO_GRAPH="[0:v:0]${QUALITY_FILTER}${HDR_FILTER}[vout]"
fi
FILTER_COMPLEX="${AUDIO_FILTER};${VIDEO_GRAPH}"

PARTIAL="$OUTPUT_DIR/.$(basename -- "${OUTPUT%.*}").partial.$$.mp4"
cleanup() {
    if [[ -f "$PARTIAL" ]]; then
        rm -f -- "$PARTIAL"
    fi
}
trap cleanup EXIT INT TERM

printf 'Render:  deterministic RGBA -> %s³ HDR grade -> x265 (%s, %s target)\n' \
    "$HDR_LUT_SIZE" "$PRESET" "$VIDEO_BITRATE" >&2
if ((SUPERSAMPLE == 2)); then
    printf 'Quality: %sx supersampling, Ruffle MSAA %s at %sx%s -> %s + antiringing %s + CAS %s\n' \
        "$SUPERSAMPLE" "$RUFFLE_QUALITY" "$RENDER_WIDTH" "$RENDER_HEIGHT" \
        "$QUALITY_DOWNSCALER" "$QUALITY_ANTIRINGING" "$QUALITY_CAS" >&2
else
    printf 'Quality: direct %sx%s vector render, Ruffle MSAA mode %s\n' \
        "$WIDTH" "$HEIGHT" "$RUFFLE_QUALITY" >&2
fi
if [[ "$VIDEO_STYLE" == luminous-risograph ]]; then
    printf 'Style:   luminous risograph shader, fixed paper tooth, breathing plates, linear bloom %s/%s (quarter-res halo)\n' \
        "$RISO_BLOOM_SIGMA" "$RISO_BLOOM_OPACITY" >&2
fi

"$RENDERER" "$INPUT" --raw --frames all --silent \
    --width "$RENDER_WIDTH" --height "$RENDER_HEIGHT" \
    --graphics "$RUFFLE_GRAPHICS" --quality "$RUFFLE_QUALITY" \
| ffmpeg -hide_banner -stats_period 5 -y \
    "${FFMPEG_DEVICE_ARGS[@]}" \
    -f rawvideo -pixel_format rgba -video_size "${RENDER_WIDTH}x${RENDER_HEIGHT}" \
    -framerate "$FPS" -i pipe:0 \
    "${AUDIO_ARGS[@]}" \
    -filter_complex "$FILTER_COMPLEX" \
    -map '[vout]' -map '[aout]' \
    -frames:v "$FRAME_COUNT" -fps_mode cfr \
    -c:v libx265 -preset "$PRESET" -profile:v main10 -level:v 5.1 \
    -pix_fmt yuv420p10le -tag:v hvc1 \
    -b:v "$VIDEO_BITRATE" -maxrate "$MAXRATE" -bufsize "$BUFSIZE" \
    -g "$GOP" -keyint_min "$GOP" -bf 4 \
    -x265-params "$X265_PARAMS" \
    -color_primaries bt2020 -color_trc smpte2084 \
    -colorspace bt2020nc -color_range tv \
    -c:a aac -b:a "$AUDIO_BITRATE" -ar 48000 -ac 2 \
    -t "$DURATION" -movflags +faststart \
    "$PARTIAL"

"$ROOT_DIR/scripts/validate-hdr-video.py" "$PARTIAL" --source "$INPUT" \
    --width "$WIDTH" --height "$HEIGHT" --peak "$HDR_PEAK" \
    --max-fall "$HDR_MAX_FALL" --mastering-peak "$HDR_MASTERING_PEAK"

mv -f -- "$PARTIAL" "$OUTPUT"
trap - EXIT INT TERM

PREVIEW="${OUTPUT%.*}-sdr-preview.jpg"
if ffmpeg -hide_banner -filters 2>/dev/null | rg ' libplacebo ' >/dev/null; then
    if ffmpeg -hide_banner -loglevel warning -y \
        -init_hw_device vulkan=hdrpreview:0 -filter_hw_device hdrpreview \
        -ss 4 -i "$OUTPUT" -frames:v 1 \
        -vf 'libplacebo=format=yuv420p:colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=limited:tonemapping=bt.2446a:peak_detect=0:gamut_mode=perceptual:dithering=blue' \
        -q:v 2 -update 1 "$PREVIEW"; then
        printf 'Preview: %s (HDR tone-mapped to SDR)\n' "$PREVIEW" >&2
    else
        printf 'Warning: HDR output is valid, but SDR preview generation failed\n' >&2
    fi
fi

printf 'Done:    %s\n' "$OUTPUT" >&2
