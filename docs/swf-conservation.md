# Deterministic SWF conservation patcher

`scripts/swf-conserve.py` audits and applies narrowly scoped source repairs
without treating the SWF as an editable authoring project. Audit, mutation,
and verification are separate commands.

## Byte-preservation model

The parser decompresses `FWS`, `CWS`, or `ZWS`, indexes every tag's original
byte span, and recursively indexes tag lists inside `DefineSprite`. An apply
operation rebuilds only a declared tag and any enclosing sprite headers whose
length must change. Every other logical tag record is copied byte-for-byte.

For uncompressed `FWS`, those copied spans are also identical in the output
file. For compressed `CWS`/`ZWS`, recompression necessarily changes the outer
compressed byte stream, while verification still proves that untouched
decompressed tag records are identical. A manifest with no changes returns the
original file itself byte-for-byte for all three compression types.

## Commands

Run a read-only audit:

```bash
make audit-swf
# or
./scripts/swf-conserve.py audit badger.swf \
  --output output/audit/badger-swf-audit.json --include-tag-index
```

Full audit reports are generated under the ignored `output/` tree because they
can contain machine-specific source paths and a large tag index. The repository
includes `audit/badger-swf-audit-summary.json`, a compact, path-free record of
the reference read-only audit. Regenerate it deliberately after reviewing a new
full report; it is evidence, not an input to the patcher.

Create a source-locked empty manifest:

```bash
make swf-patch-template
```

Apply and independently verify a reviewed manifest:

```bash
./scripts/swf-conserve.py apply \
  badger.swf conservation/badger-patch.json conservation/badger-patched.swf

./scripts/swf-conserve.py verify \
  badger.swf conservation/badger-patched.swf \
  --manifest conservation/badger-patch.json \
  --output conservation/badger-verification.json
```

The apply command never overwrites the source, writes through an atomic
temporary file, and emits a provenance record next to the patched SWF.

## Manifest policy

Every change must include a stable ID, an A/B/C classification, a reason,
concrete evidence, the exact source SHA-256, and the expected SHA-256 of each
target tag. Class D creative changes are rejected.

Supported operations are:

| Operation | Scope |
| --- | --- |
| `set_frame_size` | Header `FrameSize` only |
| `set_background_color` | Existing `SetBackgroundColor` RGB payload |
| `set_shape_bounds` | Bounds in `DefineShape` 1–4; optional Shape4 edge bounds |
| `set_place_matrix` | Existing MATRIX field in `PlaceObject` 1–4 |
| `set_place_color_transform` | Existing CXFORM/CXFORMWITHALPHA field |
| `replace_bitmap_data` | Encoded JPEG/PNG/GIF, JPEG alpha, or lossless bitmap plane |
| `replace_whitelisted_tag_payload` | Manually authored Shape/Bitmap/Morph payload only |

Whole-sprite replacement is deliberately unavailable. A nested placement or
shape is targeted by its recursive tag path so ActionScript and frame records
cannot be hidden inside a replacement sprite payload. Morph replacement also
requires `manual_repair: true`. Structured bitmap replacement preserves source
dimensions by default, shape-bound edits must still contain the parsed
geometry, and matrix edits cannot introduce a singular transform; each has an
explicit evidence-gated override only where conservation work may require it.

A minimal header operation looks like:

```json
{
  "format": "swf-conservation-patch/v1",
  "source_sha256": "...",
  "changes": [
    {
      "id": "stage-right-edge",
      "op": "set_frame_size",
      "class": "C",
      "reason": "Verified right-edge clipping in frames 412–418.",
      "evidence": {
        "comparison": "frame-diff-412-418.json"
      },
      "expected": {
        "x_min": 0,
        "x_max": 11000,
        "y_min": 0,
        "y_max": 8000
      },
      "value": {
        "x_min": 0,
        "x_max": 11020,
        "y_min": 0,
        "y_max": 8000
      }
    }
  ]
}
```

## Non-negotiable verification

After applying a manifest, the generated SWF is parsed again. Output is
rejected unless all of these remain invariant:

- Character IDs
- display-list depths
- tag order and tag codes
- root and sprite frame boundaries/counts
- frame rate and timeline length
- ActionScript payload bytes
- SWF audio payload bytes
- every undeclared leaf-tag payload

The provenance file records before/after hashes and the result of every check.
No video render is part of the audit or patch commands.
