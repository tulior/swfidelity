#!/usr/bin/env bash
set -Eeuo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
VERSION='0.5.0'
ARCHIVE_URL="https://github.com/ruffle-rs/ruffle/releases/download/v${VERSION}/ruffle-${VERSION}-reproducible-source.zip"
ARCHIVE_SHA256='41e20bab9a08134a9f586fe6d159d5bdd257e92e4b23bfa898223302a625587c'
CACHE_DIR="$ROOT_DIR/.cache/ruffle-$VERSION"
ARCHIVE="$CACHE_DIR/ruffle-source.zip"
SOURCE_DIR="$CACHE_DIR/source"
OUTPUT="$ROOT_DIR/.tools/ruffle-exporter-$VERSION"
IMAGE="swf-ruffle-builder:$VERSION"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

for command_name in docker curl unzip patch sha256sum install rg; do
    command -v "$command_name" >/dev/null 2>&1 || die "missing required command: $command_name"
done

if [[ -x "$OUTPUT" ]] \
    && "$OUTPUT" --help 2>&1 | rg -- '--raw' >/dev/null \
    && "$OUTPUT" --help 2>&1 | rg -- '--quality' >/dev/null; then
    printf 'Ruffle exporter %s is already built.\n' "$VERSION" >&2
    exit 0
fi

mkdir -p -- "$CACHE_DIR" "$ROOT_DIR/.tools" "$CACHE_DIR/cargo-home"

if [[ ! -f "$ARCHIVE" ]]; then
    printf 'Downloading Ruffle %s source...\n' "$VERSION" >&2
    curl -fL --retry 3 --output "$ARCHIVE" "$ARCHIVE_URL"
fi

printf '%s  %s\n' "$ARCHIVE_SHA256" "$ARCHIVE" | sha256sum --check --status \
    || die "Ruffle archive checksum failed; remove $ARCHIVE and retry"

if [[ ! -f "$SOURCE_DIR/.swf-pipeline-patched" ]]; then
    [[ ! -e "$SOURCE_DIR" ]] \
        || die "unrecognized source cache at $SOURCE_DIR; move it aside and retry"
    mkdir -p -- "$SOURCE_DIR"
    unzip -q "$ARCHIVE" -d "$SOURCE_DIR"
    patch --directory "$SOURCE_DIR" --strip 1 --forward \
        < "$ROOT_DIR/patches/ruffle-exporter-raw.patch"
    : > "$SOURCE_DIR/.swf-pipeline-patched"
fi

if [[ ! -f "$SOURCE_DIR/.swf-quality-patched" ]]; then
    patch --directory "$SOURCE_DIR" --strip 1 --forward \
        < "$ROOT_DIR/patches/ruffle-exporter-quality.patch"
    : > "$SOURCE_DIR/.swf-quality-patched"
fi

printf 'Building the pinned Rust/Java builder image...\n' >&2
docker build --quiet --tag "$IMAGE" \
    --file "$ROOT_DIR/scripts/docker/Dockerfile.ruffle-builder" \
    "$ROOT_DIR/scripts/docker" >/dev/null

printf 'Building Ruffle exporter %s (the first build takes a few minutes)...\n' "$VERSION" >&2
docker run --rm \
    --user "$(id -u):$(id -g)" \
    --env HOME=/tmp \
    --env CARGO_HOME=/cargo-home \
    --volume "$SOURCE_DIR:/src" \
    --volume "$CACHE_DIR/cargo-home:/cargo-home" \
    --workdir /src \
    "$IMAGE" \
    cargo build --locked --release --package exporter

install -m 0755 "$SOURCE_DIR/target/release/exporter" "$OUTPUT"
"$OUTPUT" --help 2>&1 | rg -- '--raw' >/dev/null \
    || die 'built exporter does not contain the raw streaming patch'
"$OUTPUT" --help 2>&1 | rg -- '--quality' >/dev/null \
    || die 'built exporter does not contain the quality-selection patch'

printf 'Installed %s\n' "$OUTPUT" >&2
