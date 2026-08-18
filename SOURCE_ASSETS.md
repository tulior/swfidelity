# Source assets and generated media

This repository contains technical tooling, patches, tests, and documentation.
It intentionally does **not** distribute the original Flash movie, embedded
audio, original artwork, rendered video, thumbnails, or other generated media.

## Supplying an input

Obtain the input SWF through a source you are legally entitled to use, then
either place it locally at `badger.swf` or provide its path explicitly:

```bash
make audit-swf INPUT=/path/to/input.swf
make render-risograph INPUT=/path/to/input.swf
```

All `*.swf` files are ignored by Git. Rendered media and the `output/` tree are
also ignored. These files remain local unless a user deliberately manages them
outside this repository.

## Rights boundary

The repository's MIT/Apache-2.0 software license applies only to original
software and documentation supplied under those terms. It does not apply to:

- an input SWF or any artwork, animation, characters, music, or audio it embeds;
- thumbnails or other source-derived artwork;
- rendered, remastered, patched, or transcoded output; or
- third-party tools and libraries used by the pipeline.

Rights in those materials remain with their respective creators and rights
holders. Users are responsible for obtaining any permission needed to possess,
modify, publish, or redistribute source-derived media.

This is an unofficial technical project. It is not an official restoration,
release, endorsement, or affiliation with the creators, rights holders, Adobe,
YouTube, or the Ruffle project.
