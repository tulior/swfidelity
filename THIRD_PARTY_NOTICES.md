# Third-party notices

This project orchestrates or patches third-party software but does not vendor
the corresponding binaries or source archives in Git.

## Ruffle

The renderer bootstrap downloads a pinned Ruffle 0.5.0 source archive, verifies
its SHA-256 digest, and applies the patches under `patches/` during a local
build. Ruffle is available under the MIT License or Apache License 2.0:

- Project: <https://github.com/ruffle-rs/ruffle>
- License: <https://github.com/ruffle-rs/ruffle#license>

Any Ruffle source text represented in patch context remains under Ruffle's
upstream license. The local `.tools/` binary and `.cache/` source archive are
build products and are not distributed by this repository.

## External runtime tools

The pipeline invokes FFmpeg/FFprobe, libx264, libx265, libsoxr, libplacebo,
Mesa/Vulkan, Docker, Rust, Python, curl, unzip, patch, and other host tools.
They are installed or downloaded separately and remain subject to their own
licenses. Availability of a codec or build option can also depend on how a
user's FFmpeg package was compiled.

## Source material

The original SWF, embedded media, thumbnails, and rendered remasters are not
third-party dependencies licensed for redistribution here. They are excluded
from Git; see [SOURCE_ASSETS.md](SOURCE_ASSETS.md).
