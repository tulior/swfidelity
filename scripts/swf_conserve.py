#!/usr/bin/env python3
"""Deterministic, whitelist-only SWF conservation tooling.

The module deliberately separates inspection from mutation.  It indexes the
decompressed SWF as original byte spans, recursively indexes DefineSprite tag
lists, and only rebuilds records named by an explicit patch manifest.  Every
other tag is copied byte-for-byte in the logical (decompressed) SWF stream.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import lzma
import math
import pathlib
import struct
import zlib
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any


AUDIT_FORMAT = "swf-conservation-audit/v1"
PATCH_FORMAT = "swf-conservation-patch/v1"
PROVENANCE_FORMAT = "swf-conservation-provenance/v1"
VERIFY_FORMAT = "swf-conservation-verification/v1"
PATCHER_VERSION = "1.0.0"


TAG_NAMES: dict[int, str] = {
    0: "End",
    1: "ShowFrame",
    2: "DefineShape",
    4: "PlaceObject",
    5: "RemoveObject",
    6: "DefineBits",
    7: "DefineButton",
    8: "JpegTables",
    9: "SetBackgroundColor",
    10: "DefineFont",
    11: "DefineText",
    12: "DoAction",
    13: "DefineFontInfo",
    14: "DefineSound",
    15: "StartSound",
    17: "DefineButtonSound",
    18: "SoundStreamHead",
    19: "SoundStreamBlock",
    20: "DefineBitsLossless",
    21: "DefineBitsJpeg2",
    22: "DefineShape2",
    23: "DefineButtonCxform",
    24: "Protect",
    26: "PlaceObject2",
    28: "RemoveObject2",
    32: "DefineShape3",
    33: "DefineText2",
    34: "DefineButton2",
    35: "DefineBitsJpeg3",
    36: "DefineBitsLossless2",
    37: "DefineEditText",
    39: "DefineSprite",
    40: "NameCharacter",
    41: "ProductInfo",
    43: "FrameLabel",
    45: "SoundStreamHead2",
    46: "DefineMorphShape",
    48: "DefineFont2",
    56: "ExportAssets",
    57: "ImportAssets",
    58: "EnableDebugger",
    59: "DoInitAction",
    60: "DefineVideoStream",
    61: "VideoFrame",
    62: "DefineFontInfo2",
    63: "DebugId",
    64: "EnableDebugger2",
    65: "ScriptLimits",
    66: "SetTabIndex",
    69: "FileAttributes",
    70: "PlaceObject3",
    71: "ImportAssets2",
    72: "DoAbc",
    73: "DefineFontAlignZones",
    74: "CsmTextSettings",
    75: "DefineFont3",
    76: "SymbolClass",
    77: "Metadata",
    78: "DefineScalingGrid",
    82: "DoAbc2",
    83: "DefineShape4",
    84: "DefineMorphShape2",
    86: "DefineSceneAndFrameLabelData",
    87: "DefineBinaryData",
    88: "DefineFontName",
    89: "StartSound2",
    90: "DefineBitsJpeg4",
    91: "DefineFont4",
    93: "EnableTelemetry",
    94: "PlaceObject4",
}

SHAPE_VERSIONS = {2: 1, 22: 2, 32: 3, 83: 4}
PLACE_VERSIONS = {4: 1, 26: 2, 70: 3, 94: 4}
MORPH_VERSIONS = {46: 1, 84: 2}
BITMAP_CODES = {6, 20, 21, 35, 36, 90}
ACTION_CODES = {12, 59, 72, 82}
AUDIO_CODES = {14, 15, 17, 18, 19, 45, 89}
TIMELINE_CODES = {0, 1, 4, 5, 12, 15, 17, 18, 19, 26, 28, 43, 45, 59, 70, 89, 94}

# Tags whose payload begins with a CharacterId.  DoInitAction also begins with
# a sprite ID, but it is a script reference rather than a definition.
CHARACTER_DEFINITION_CODES = {
    2,
    6,
    7,
    10,
    11,
    14,
    20,
    21,
    22,
    32,
    33,
    34,
    35,
    36,
    37,
    39,
    46,
    48,
    60,
    75,
    83,
    84,
    87,
    90,
    91,
}

# Direct payload replacement is intentionally narrower than the audit parser.
# DefineSprite is excluded so a manifest cannot smuggle timeline/script edits
# through a whole-sprite replacement.
RAW_REPLACEMENT_CODES = set(SHAPE_VERSIONS) | BITMAP_CODES | set(MORPH_VERSIONS)


class SwfConserveError(ValueError):
    """Raised for malformed input or a rejected conservation operation."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tag_name(code: int) -> str:
    return TAG_NAMES.get(code, f"Unknown({code})")


def _signed_bit_count(value: int) -> int:
    if value >= 0:
        return max(1, value.bit_length() + 1)
    return max(1, (~value).bit_length() + 1)


def _fixed16_string(raw: int) -> str:
    return f"{raw / 65536.0:.8f}".rstrip("0").rstrip(".")


def _twip_pixels(value: int | float) -> int | float:
    pixels = value / 20.0
    if float(pixels).is_integer():
        return int(pixels)
    return round(pixels, 4)


class BitReader:
    def __init__(self, data: bytes, bit_position: int = 0) -> None:
        self.data = data
        self.bit_position = bit_position

    def read_unsigned(self, count: int) -> int:
        if count < 0 or self.bit_position + count > len(self.data) * 8:
            raise SwfConserveError("truncated SWF bit field")
        value = 0
        for _ in range(count):
            byte = self.data[self.bit_position // 8]
            shift = 7 - (self.bit_position % 8)
            value = (value << 1) | ((byte >> shift) & 1)
            self.bit_position += 1
        return value

    def read_signed(self, count: int) -> int:
        if count == 0:
            return 0
        value = self.read_unsigned(count)
        sign = 1 << (count - 1)
        return value - (1 << count) if value & sign else value

    def align(self) -> None:
        self.bit_position = (self.bit_position + 7) & ~7

    @property
    def byte_position(self) -> int:
        return (self.bit_position + 7) // 8


class BitWriter:
    def __init__(self) -> None:
        self.output = bytearray()
        self.current = 0
        self.used = 0

    def write_unsigned(self, count: int, value: int) -> None:
        if count < 0 or value < 0 or (count and value >= (1 << count)):
            raise SwfConserveError(f"value {value} does not fit in {count} unsigned bits")
        for shift in range(count - 1, -1, -1):
            self.current = (self.current << 1) | ((value >> shift) & 1)
            self.used += 1
            if self.used == 8:
                self.output.append(self.current)
                self.current = 0
                self.used = 0

    def write_signed(self, count: int, value: int) -> None:
        if count <= 0:
            if value != 0:
                raise SwfConserveError("nonzero value cannot use a zero-width signed field")
            return
        minimum = -(1 << (count - 1))
        maximum = (1 << (count - 1)) - 1
        if not minimum <= value <= maximum:
            raise SwfConserveError(f"value {value} does not fit in {count} signed bits")
        self.write_unsigned(count, value & ((1 << count) - 1))

    def finish(self) -> bytes:
        if self.used:
            self.output.append(self.current << (8 - self.used))
            self.current = 0
            self.used = 0
        return bytes(self.output)


@dataclasses.dataclass(frozen=True)
class Rect:
    x_min: int
    x_max: int
    y_min: int
    y_max: int

    def validate(self, label: str = "rectangle") -> None:
        if self.x_min > self.x_max or self.y_min > self.y_max:
            raise SwfConserveError(f"{label} has inverted coordinates: {self}")
        for value in dataclasses.astuple(self):
            if not -(1 << 30) <= value < (1 << 30):
                raise SwfConserveError(f"{label} coordinate is outside SWF limits: {value}")

    def to_json(self) -> dict[str, Any]:
        return {
            "twips": {
                "x_min": self.x_min,
                "x_max": self.x_max,
                "y_min": self.y_min,
                "y_max": self.y_max,
            },
            "pixels": {
                "x_min": _twip_pixels(self.x_min),
                "x_max": _twip_pixels(self.x_max),
                "y_min": _twip_pixels(self.y_min),
                "y_max": _twip_pixels(self.y_max),
                "width": _twip_pixels(self.x_max - self.x_min),
                "height": _twip_pixels(self.y_max - self.y_min),
            },
        }

    @classmethod
    def from_json(cls, value: Mapping[str, Any], label: str = "rectangle") -> Rect:
        source: Mapping[str, Any]
        if "twips" in value and isinstance(value["twips"], Mapping):
            source = value["twips"]
        else:
            source = value
        try:
            rect = cls(*(int(source[key]) for key in ("x_min", "x_max", "y_min", "y_max")))
        except (KeyError, TypeError, ValueError) as error:
            raise SwfConserveError(f"invalid {label}") from error
        rect.validate(label)
        return rect


@dataclasses.dataclass(frozen=True)
class Matrix:
    scale_x: int = 65536
    scale_y: int = 65536
    rotate_skew_0: int = 0
    rotate_skew_1: int = 0
    translate_x: int = 0
    translate_y: int = 0

    def determinant(self) -> float:
        return (
            self.scale_x * self.scale_y - self.rotate_skew_0 * self.rotate_skew_1
        ) / (65536.0 * 65536.0)

    def to_json(self) -> dict[str, Any]:
        return {
            "fixed16_raw": {
                "scale_x": self.scale_x,
                "scale_y": self.scale_y,
                "rotate_skew_0": self.rotate_skew_0,
                "rotate_skew_1": self.rotate_skew_1,
            },
            "values": {
                "scale_x": float(_fixed16_string(self.scale_x)),
                "scale_y": float(_fixed16_string(self.scale_y)),
                "rotate_skew_0": float(_fixed16_string(self.rotate_skew_0)),
                "rotate_skew_1": float(_fixed16_string(self.rotate_skew_1)),
                "translate_x_twips": self.translate_x,
                "translate_y_twips": self.translate_y,
                "translate_x_pixels": _twip_pixels(self.translate_x),
                "translate_y_pixels": _twip_pixels(self.translate_y),
                "determinant": round(self.determinant(), 10),
            },
        }

    @classmethod
    def from_json(cls, value: Mapping[str, Any]) -> Matrix:
        raw = value.get("fixed16_raw")
        values = value.get("values", value)
        if raw is not None:
            if not isinstance(raw, Mapping):
                raise SwfConserveError("matrix.fixed16_raw must be an object")
            source = raw
            try:
                scale_x = int(source["scale_x"])
                scale_y = int(source["scale_y"])
                skew_0 = int(source["rotate_skew_0"])
                skew_1 = int(source["rotate_skew_1"])
            except (KeyError, TypeError, ValueError) as error:
                raise SwfConserveError("invalid fixed16 matrix values") from error
        else:
            if not isinstance(values, Mapping):
                raise SwfConserveError("matrix values must be an object")
            try:
                scale_x = round(float(values.get("scale_x", 1.0)) * 65536)
                scale_y = round(float(values.get("scale_y", 1.0)) * 65536)
                skew_0 = round(float(values.get("rotate_skew_0", 0.0)) * 65536)
                skew_1 = round(float(values.get("rotate_skew_1", 0.0)) * 65536)
            except (TypeError, ValueError) as error:
                raise SwfConserveError("invalid decimal matrix values") from error
        try:
            tx = int(values.get("translate_x_twips", 0))
            ty = int(values.get("translate_y_twips", 0))
        except (TypeError, ValueError) as error:
            raise SwfConserveError("invalid matrix translation") from error
        return cls(scale_x, scale_y, skew_0, skew_1, tx, ty)


@dataclasses.dataclass(frozen=True)
class ColorTransform:
    red_mult: int = 256
    green_mult: int = 256
    blue_mult: int = 256
    alpha_mult: int = 256
    red_add: int = 0
    green_add: int = 0
    blue_add: int = 0
    alpha_add: int = 0
    has_alpha: bool = True

    def to_json(self) -> dict[str, Any]:
        result = {
            "multiply_fixed8_raw": {
                "red": self.red_mult,
                "green": self.green_mult,
                "blue": self.blue_mult,
            },
            "add": {
                "red": self.red_add,
                "green": self.green_add,
                "blue": self.blue_add,
            },
        }
        if self.has_alpha:
            result["multiply_fixed8_raw"]["alpha"] = self.alpha_mult
            result["add"]["alpha"] = self.alpha_add
        return result

    @classmethod
    def from_json(cls, value: Mapping[str, Any], has_alpha: bool) -> ColorTransform:
        multiply = value.get("multiply_fixed8_raw", {})
        add = value.get("add", {})
        if not isinstance(multiply, Mapping) or not isinstance(add, Mapping):
            raise SwfConserveError("color transform fields must be objects")
        try:
            return cls(
                int(multiply.get("red", 256)),
                int(multiply.get("green", 256)),
                int(multiply.get("blue", 256)),
                int(multiply.get("alpha", 256)),
                int(add.get("red", 0)),
                int(add.get("green", 0)),
                int(add.get("blue", 0)),
                int(add.get("alpha", 0)),
                has_alpha,
            )
        except (TypeError, ValueError) as error:
            raise SwfConserveError("invalid color transform values") from error


class ByteReader:
    def __init__(self, data: bytes, position: int = 0) -> None:
        self.data = data
        self.position = position

    @property
    def remaining(self) -> int:
        return len(self.data) - self.position

    def read(self, count: int) -> bytes:
        if count < 0 or self.position + count > len(self.data):
            raise SwfConserveError("truncated SWF tag payload")
        value = self.data[self.position : self.position + count]
        self.position += count
        return value

    def u8(self) -> int:
        return self.read(1)[0]

    def u16(self) -> int:
        return int.from_bytes(self.read(2), "little")

    def u32(self) -> int:
        return int.from_bytes(self.read(4), "little")

    def i16(self) -> int:
        return int.from_bytes(self.read(2), "little", signed=True)

    def f32(self) -> float:
        return struct.unpack("<f", self.read(4))[0]

    def c_string(self) -> str:
        end = self.data.find(b"\0", self.position)
        if end < 0:
            raise SwfConserveError("unterminated SWF string")
        raw = self.data[self.position:end]
        self.position = end + 1
        return raw.decode("utf-8", errors="backslashreplace")

    def rect(self) -> tuple[Rect, int, int]:
        start = self.position
        value, end = decode_rect(self.data, start)
        self.position = end
        return value, start, end

    def matrix(self) -> tuple[Matrix, int, int]:
        start = self.position
        value, end = decode_matrix(self.data, start)
        self.position = end
        return value, start, end

    def color_transform(self, has_alpha: bool) -> tuple[ColorTransform, int, int]:
        start = self.position
        value, end = decode_color_transform(self.data, start, has_alpha)
        self.position = end
        return value, start, end


def decode_rect(data: bytes, offset: int = 0) -> tuple[Rect, int]:
    bits = BitReader(data, offset * 8)
    count = bits.read_unsigned(5)
    if count == 0:
        raise SwfConserveError("invalid zero-width SWF rectangle")
    rect = Rect(
        bits.read_signed(count),
        bits.read_signed(count),
        bits.read_signed(count),
        bits.read_signed(count),
    )
    rect.validate()
    bits.align()
    return rect, bits.byte_position


def encode_rect(rect: Rect) -> bytes:
    rect.validate()
    count = max(_signed_bit_count(value) for value in dataclasses.astuple(rect))
    if count > 31:
        raise SwfConserveError("SWF RECT needs more than 31 coordinate bits")
    bits = BitWriter()
    bits.write_unsigned(5, count)
    for value in dataclasses.astuple(rect):
        bits.write_signed(count, value)
    return bits.finish()


def decode_matrix(data: bytes, offset: int = 0) -> tuple[Matrix, int]:
    bits = BitReader(data, offset * 8)
    scale_x = scale_y = 65536
    skew_0 = skew_1 = 0
    if bits.read_unsigned(1):
        count = bits.read_unsigned(5)
        scale_x = bits.read_signed(count)
        scale_y = bits.read_signed(count)
    if bits.read_unsigned(1):
        count = bits.read_unsigned(5)
        skew_0 = bits.read_signed(count)
        skew_1 = bits.read_signed(count)
    count = bits.read_unsigned(5)
    tx = bits.read_signed(count)
    ty = bits.read_signed(count)
    bits.align()
    return Matrix(scale_x, scale_y, skew_0, skew_1, tx, ty), bits.byte_position


def encode_matrix(matrix: Matrix) -> bytes:
    bits = BitWriter()
    has_scale = matrix.scale_x != 65536 or matrix.scale_y != 65536
    bits.write_unsigned(1, int(has_scale))
    if has_scale:
        count = max(_signed_bit_count(matrix.scale_x), _signed_bit_count(matrix.scale_y))
        if count > 31:
            raise SwfConserveError("matrix scale needs more than 31 bits")
        bits.write_unsigned(5, count)
        bits.write_signed(count, matrix.scale_x)
        bits.write_signed(count, matrix.scale_y)
    has_skew = matrix.rotate_skew_0 != 0 or matrix.rotate_skew_1 != 0
    bits.write_unsigned(1, int(has_skew))
    if has_skew:
        count = max(
            _signed_bit_count(matrix.rotate_skew_0),
            _signed_bit_count(matrix.rotate_skew_1),
        )
        if count > 31:
            raise SwfConserveError("matrix skew needs more than 31 bits")
        bits.write_unsigned(5, count)
        bits.write_signed(count, matrix.rotate_skew_0)
        bits.write_signed(count, matrix.rotate_skew_1)
    count = max(_signed_bit_count(matrix.translate_x), _signed_bit_count(matrix.translate_y))
    if count > 31:
        raise SwfConserveError("matrix translation needs more than 31 bits")
    bits.write_unsigned(5, count)
    bits.write_signed(count, matrix.translate_x)
    bits.write_signed(count, matrix.translate_y)
    return bits.finish()


def decode_color_transform(
    data: bytes, offset: int, has_alpha: bool
) -> tuple[ColorTransform, int]:
    bits = BitReader(data, offset * 8)
    has_add = bool(bits.read_unsigned(1))
    has_mult = bool(bits.read_unsigned(1))
    count = bits.read_unsigned(4)
    mult = [256, 256, 256, 256]
    add = [0, 0, 0, 0]
    channels = 4 if has_alpha else 3
    if has_mult:
        for index in range(channels):
            mult[index] = bits.read_signed(count)
    if has_add:
        for index in range(channels):
            add[index] = bits.read_signed(count)
    bits.align()
    return ColorTransform(*mult, *add, has_alpha), bits.byte_position


def encode_color_transform(value: ColorTransform) -> bytes:
    channels = 4 if value.has_alpha else 3
    mult = [value.red_mult, value.green_mult, value.blue_mult, value.alpha_mult][:channels]
    add = [value.red_add, value.green_add, value.blue_add, value.alpha_add][:channels]
    has_mult = any(component != 256 for component in mult)
    has_add = any(component != 0 for component in add)
    used = (mult if has_mult else []) + (add if has_add else [])
    count = max((_signed_bit_count(component) for component in used), default=0)
    if count > 15:
        raise SwfConserveError("color transform needs more than 15 bits")
    bits = BitWriter()
    bits.write_unsigned(1, int(has_add))
    bits.write_unsigned(1, int(has_mult))
    bits.write_unsigned(4, count)
    if has_mult:
        for component in mult:
            bits.write_signed(count, component)
    if has_add:
        for component in add:
            bits.write_signed(count, component)
    return bits.finish()


@dataclasses.dataclass
class TagNode:
    code: int
    path: str
    index: int
    header_start: int
    payload_start: int
    payload_end: int
    header_size: int
    raw_header: bytes
    payload: bytes
    children: list[TagNode] = dataclasses.field(default_factory=list)
    sprite_id: int | None = None
    sprite_frame_count: int | None = None
    sprite_trailing: bytes = b""

    @property
    def name(self) -> str:
        return tag_name(self.code)

    @property
    def raw(self) -> bytes:
        return self.raw_header + self.payload

    @property
    def character_id(self) -> int | None:
        if self.code in CHARACTER_DEFINITION_CODES and len(self.payload) >= 2:
            return int.from_bytes(self.payload[:2], "little")
        return None

    def descendants(self) -> Iterator[TagNode]:
        for child in self.children:
            yield child
            yield from child.descendants()

    def to_index_json(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "path": self.path,
            "code": self.code,
            "name": self.name,
            "body_offset": self.header_start,
            "uncompressed_file_offset": self.header_start + 8,
            "header_bytes": self.header_size,
            "payload_bytes": len(self.payload),
            "payload_sha256": sha256_bytes(self.payload),
        }
        if self.character_id is not None:
            result["character_id"] = self.character_id
        if self.sprite_id is not None:
            result["sprite"] = {
                "character_id": self.sprite_id,
                "declared_frames": self.sprite_frame_count,
                "nested_tags": len(self.children),
                "trailing_bytes": len(self.sprite_trailing),
            }
        return result


@dataclasses.dataclass
class SwfDocument:
    source_path: pathlib.Path
    raw: bytes
    signature: str
    version: int
    declared_length: int
    body: bytes
    frame_size: Rect
    frame_rate_raw: int
    frame_count: int
    tag_start: int
    tags: list[TagNode]
    root_trailing: bytes
    parse_notes: list[str]

    @property
    def source_sha256(self) -> str:
        return sha256_bytes(self.raw)

    @property
    def fps(self) -> float:
        return self.frame_rate_raw / 256.0

    @classmethod
    def read(cls, path: pathlib.Path) -> SwfDocument:
        raw = path.read_bytes()
        return cls.from_bytes(raw, path.resolve())

    @classmethod
    def from_bytes(cls, raw: bytes, source_path: pathlib.Path) -> SwfDocument:
        if len(raw) < 12:
            raise SwfConserveError("file is too short to be an SWF")
        signature_bytes = raw[:3]
        if signature_bytes not in (b"FWS", b"CWS", b"ZWS"):
            raise SwfConserveError(f"unsupported SWF signature {signature_bytes!r}")
        signature = signature_bytes.decode("ascii")
        version = raw[3]
        if version == 0:
            raise SwfConserveError("invalid SWF version 0")
        declared_length = int.from_bytes(raw[4:8], "little")
        if declared_length < 8:
            raise SwfConserveError("invalid declared SWF length")
        body = _decompress_body(raw, signature, declared_length)
        if len(body) + 8 != declared_length:
            raise SwfConserveError(
                f"SWF declares {declared_length} uncompressed bytes, decoded {len(body) + 8}"
            )
        frame_size, position = decode_rect(body)
        if position + 4 > len(body):
            raise SwfConserveError("truncated SWF frame metadata")
        frame_rate_raw = int.from_bytes(body[position : position + 2], "little")
        frame_count = int.from_bytes(body[position + 2 : position + 4], "little")
        tag_start = position + 4
        notes: list[str] = []
        tags, end_position, ended = _parse_tag_list(body, tag_start, len(body), "root", notes)
        if not ended:
            notes.append("root tag list has no End tag")
        root_trailing = body[end_position:]
        if root_trailing:
            notes.append(f"root tag list has {len(root_trailing)} byte(s) after End")
        return cls(
            source_path,
            raw,
            signature,
            version,
            declared_length,
            body,
            frame_size,
            frame_rate_raw,
            frame_count,
            tag_start,
            tags,
            root_trailing,
            notes,
        )

    def all_tags(self) -> Iterator[TagNode]:
        for node in self.tags:
            yield node
            yield from node.descendants()

    def tag_by_path(self, path: str) -> TagNode:
        for node in self.all_tags():
            if node.path == path:
                return node
        raise SwfConserveError(f"tag path does not exist: {path}")

    def tags_by_character_id(self, character_id: int) -> list[TagNode]:
        return [node for node in self.all_tags() if node.character_id == character_id]

    def serialize(
        self,
        replacements: Mapping[str, bytes],
        frame_size: Rect | None = None,
    ) -> bytes:
        unknown = set(replacements) - {node.path for node in self.all_tags()}
        if unknown:
            raise SwfConserveError(f"replacement paths do not exist: {sorted(unknown)}")
        encoded_tags = bytearray()
        any_tag_changed = False
        for node in self.tags:
            encoded, changed = _encode_node(node, replacements)
            encoded_tags.extend(encoded)
            any_tag_changed |= changed
        output_frame = frame_size or self.frame_size
        frame_changed = output_frame != self.frame_size
        if not any_tag_changed and not frame_changed:
            return self.raw
        prefix = bytearray(encode_rect(output_frame))
        prefix.extend(self.frame_rate_raw.to_bytes(2, "little"))
        prefix.extend(self.frame_count.to_bytes(2, "little"))
        body = bytes(prefix) + bytes(encoded_tags) + self.root_trailing
        return _compress_swf(self.signature, self.version, body)


def _decompress_body(raw: bytes, signature: str, declared_length: int) -> bytes:
    if signature == "FWS":
        if len(raw) != declared_length:
            raise SwfConserveError(
                f"FWS declares {declared_length} bytes but file has {len(raw)}"
            )
        return raw[8:]
    if signature == "CWS":
        try:
            return zlib.decompress(raw[8:])
        except zlib.error as error:
            raise SwfConserveError(f"invalid CWS zlib stream: {error}") from error
    if len(raw) < 17:
        raise SwfConserveError("truncated ZWS header")
    compressed_length = int.from_bytes(raw[8:12], "little")
    properties = raw[12:17]
    compressed = raw[17:]
    if compressed_length != len(compressed):
        raise SwfConserveError(
            f"ZWS declares {compressed_length} compressed bytes, file has {len(compressed)}"
        )
    prop = properties[0]
    lc = prop % 9
    remainder = prop // 9
    lp = remainder % 5
    pb = remainder // 5
    if pb > 4:
        raise SwfConserveError("invalid ZWS LZMA properties")
    dictionary_size = int.from_bytes(properties[1:5], "little")
    filters = [
        {
            "id": lzma.FILTER_LZMA1,
            "dict_size": max(dictionary_size, 4096),
            "lc": lc,
            "lp": lp,
            "pb": pb,
        }
    ]
    try:
        return lzma.decompress(compressed, format=lzma.FORMAT_RAW, filters=filters)
    except lzma.LZMAError as error:
        raise SwfConserveError(f"invalid ZWS LZMA stream: {error}") from error


def _compress_swf(signature: str, version: int, body: bytes) -> bytes:
    header = signature.encode("ascii") + bytes([version]) + (len(body) + 8).to_bytes(4, "little")
    if signature == "FWS":
        return header + body
    if signature == "CWS":
        return header + zlib.compress(body, level=9)
    # FORMAT_ALONE is exactly the five property bytes, an eight-byte length,
    # and the raw LZMA1 stream. SWF removes the length field and prefixes the
    # raw compressed-stream length instead.
    alone = lzma.compress(body, format=lzma.FORMAT_ALONE)
    compressed = alone[13:]
    return header + len(compressed).to_bytes(4, "little") + alone[:5] + compressed


def _parse_tag_list(
    body: bytes,
    start: int,
    end: int,
    path_prefix: str,
    notes: list[str],
) -> tuple[list[TagNode], int, bool]:
    nodes: list[TagNode] = []
    position = start
    ended = False
    index = 0
    while position < end:
        header_start = position
        if position + 2 > end:
            raise SwfConserveError(f"truncated tag header at body offset {position}")
        compact = int.from_bytes(body[position : position + 2], "little")
        position += 2
        code = compact >> 6
        length = compact & 0x3F
        header_size = 2
        if length == 0x3F:
            if position + 4 > end:
                raise SwfConserveError(f"truncated extended tag header at body offset {header_start}")
            length = int.from_bytes(body[position : position + 4], "little")
            position += 4
            header_size = 6
        payload_start = position
        payload_end = payload_start + length
        if payload_end > end:
            raise SwfConserveError(
                f"{tag_name(code)} at body offset {header_start} exceeds its containing tag list"
            )
        path = f"{path_prefix}/{index}"
        node = TagNode(
            code,
            path,
            index,
            header_start,
            payload_start,
            payload_end,
            header_size,
            body[header_start:payload_start],
            body[payload_start:payload_end],
        )
        if code == 39:
            if length < 4:
                raise SwfConserveError(f"truncated DefineSprite at {path}")
            node.sprite_id = int.from_bytes(node.payload[:2], "little")
            node.sprite_frame_count = int.from_bytes(node.payload[2:4], "little")
            children, child_end, child_ended = _parse_tag_list(
                body,
                payload_start + 4,
                payload_end,
                f"{path}/sprite",
                notes,
            )
            node.children = children
            node.sprite_trailing = body[child_end:payload_end]
            if not child_ended:
                notes.append(f"{path} DefineSprite has no nested End tag")
            if node.sprite_trailing:
                notes.append(
                    f"{path} DefineSprite has {len(node.sprite_trailing)} byte(s) after nested End"
                )
        nodes.append(node)
        position = payload_end
        index += 1
        if code == 0:
            ended = True
            break
    return nodes, position, ended


def _encode_tag_header(code: int, length: int, preserve_extended: bool) -> bytes:
    if not 0 <= code < 1024 or not 0 <= length <= 0xFFFFFFFF:
        raise SwfConserveError("tag code or length is outside SWF limits")
    use_extended = preserve_extended or length >= 0x3F
    compact = (code << 6) | (0x3F if use_extended else length)
    result = compact.to_bytes(2, "little")
    return result + (length.to_bytes(4, "little") if use_extended else b"")


def _encode_node(node: TagNode, replacements: Mapping[str, bytes]) -> tuple[bytes, bool]:
    direct = replacements.get(node.path)
    child_bytes = bytearray()
    child_changed = False
    for child in node.children:
        encoded, changed = _encode_node(child, replacements)
        child_bytes.extend(encoded)
        child_changed |= changed
    if direct is not None and child_changed:
        raise SwfConserveError(f"cannot replace {node.path} and one of its nested tags together")
    if direct is not None:
        payload = direct
        changed = payload != node.payload
    elif child_changed:
        if node.code != 39:
            raise AssertionError("only DefineSprite may have nested tags")
        payload = node.payload[:4] + bytes(child_bytes) + node.sprite_trailing
        changed = True
    else:
        return node.raw, False
    if not changed:
        return node.raw, False
    header = _encode_tag_header(node.code, len(payload), node.header_size == 6)
    return header + payload, True


def iter_leaf_tags(nodes: Iterable[TagNode]) -> Iterator[TagNode]:
    for node in nodes:
        if node.children:
            yield from iter_leaf_tags(node.children)
        else:
            yield node


def _read_color(reader: ByteReader, with_alpha: bool) -> dict[str, int]:
    color = {"red": reader.u8(), "green": reader.u8(), "blue": reader.u8()}
    color["alpha"] = reader.u8() if with_alpha else 255
    return color


def _read_fill_style(
    reader: ByteReader, shape_version: int, swf_version: int
) -> dict[str, Any]:
    style_type = reader.u8()
    with_alpha = shape_version >= 3
    if style_type == 0x00:
        return {"type": "solid", "color": _read_color(reader, with_alpha)}
    if style_type in (0x10, 0x12, 0x13):
        matrix, start, end = reader.matrix()
        flags = reader.u8()
        count = flags & 0x0F
        records = []
        for _ in range(count):
            records.append(
                {
                    "ratio": reader.u8(),
                    "color": _read_color(reader, with_alpha),
                }
            )
        result: dict[str, Any] = {
            "type": {0x10: "linear_gradient", 0x12: "radial_gradient", 0x13: "focal_gradient"}[
                style_type
            ],
            "matrix": matrix.to_json(),
            "matrix_span": {"start": start, "end": end},
            "spread_mode": (flags >> 6) & 0x03,
            "interpolation_mode": (flags >> 4) & 0x03,
            "records": records,
        }
        if style_type == 0x13:
            result["focal_point_fixed8_raw"] = reader.i16()
        return result
    if 0x40 <= style_type <= 0x43:
        bitmap_id = reader.u16()
        matrix, start, end = reader.matrix()
        return {
            "type": "bitmap",
            "bitmap_id": bitmap_id,
            "matrix": matrix.to_json(),
            "matrix_span": {"start": start, "end": end},
            "smoothed": swf_version < 8 or (style_type & 0x02) == 0,
            "repeating": (style_type & 0x01) == 0,
            "style_code": style_type,
        }
    raise SwfConserveError(f"invalid fill-style type 0x{style_type:02x}")


def _read_line_style(
    reader: ByteReader, shape_version: int, swf_version: int
) -> dict[str, Any]:
    width = reader.u16()
    if shape_version < 4:
        return {
            "width_twips": width,
            "width_pixels": _twip_pixels(width),
            "color": _read_color(reader, shape_version >= 3),
        }
    flags = reader.u16()
    result: dict[str, Any] = {
        "width_twips": width,
        "width_pixels": _twip_pixels(width),
        "flags_raw": flags,
        "pixel_hinting": bool(flags & (1 << 0)),
        "no_vertical_scale": bool(flags & (1 << 1)),
        "no_horizontal_scale": bool(flags & (1 << 2)),
        "has_fill": bool(flags & (1 << 3)),
        "join_style": (flags >> 4) & 0x03,
        "start_cap_style": (flags >> 6) & 0x03,
        "end_cap_style": (flags >> 8) & 0x03,
        "no_close": bool(flags & (1 << 10)),
    }
    if result["join_style"] == 2:
        result["miter_limit_fixed8_raw"] = reader.i16()
    if result["has_fill"]:
        result["fill"] = _read_fill_style(reader, shape_version, swf_version)
    else:
        result["color"] = _read_color(reader, True)
    return result


def _read_shape_styles(
    reader: ByteReader, shape_version: int, swf_version: int
) -> tuple[dict[str, Any], int, int]:
    fill_count = reader.u8()
    if fill_count == 0xFF and shape_version >= 2:
        fill_count = reader.u16()
    fills = [_read_fill_style(reader, shape_version, swf_version) for _ in range(fill_count)]
    line_count = reader.u8()
    if line_count == 0xFF and shape_version >= 2:
        line_count = reader.u16()
    lines = [_read_line_style(reader, shape_version, swf_version) for _ in range(line_count)]
    widths = reader.u8()
    return {"fills": fills, "lines": lines}, widths >> 4, widths & 0x0F


def _quadratic_extrema(p0: float, control: float, p1: float) -> list[float]:
    values = [p0, p1]
    denominator = p0 - 2.0 * control + p1
    if denominator:
        t = (p0 - control) / denominator
        if 0.0 < t < 1.0:
            values.append((1.0 - t) ** 2 * p0 + 2.0 * (1.0 - t) * t * control + t**2 * p1)
    return values


def _parse_shape(node: TagNode, swf_version: int) -> dict[str, Any]:
    shape_version = SHAPE_VERSIONS[node.code]
    reader = ByteReader(node.payload)
    character_id = reader.u16()
    bounds, bounds_start, bounds_end = reader.rect()
    edge_bounds = bounds
    edge_bounds_span: dict[str, int] | None = None
    shape_flags = 0
    if shape_version >= 4:
        edge_bounds, edge_start, edge_end = reader.rect()
        edge_bounds_span = {"start": edge_start, "end": edge_end}
        shape_flags = reader.u8()
    styles, num_fill_bits, num_line_bits = _read_shape_styles(reader, shape_version, swf_version)
    total_fill_styles = len(styles["fills"])
    total_line_styles = len(styles["lines"])
    bits = BitReader(node.payload, reader.position * 8)
    x = y = 0
    geometry_x: list[float] = []
    geometry_y: list[float] = []
    records = Counter()
    zero_length_edges = 0
    invalid_style_indices: list[dict[str, Any]] = []
    new_style_blocks: list[dict[str, Any]] = []
    record_index = 0
    while True:
        is_edge = bits.read_unsigned(1)
        if is_edge:
            is_straight = bits.read_unsigned(1)
            count = bits.read_unsigned(4) + 2
            start_x, start_y = x, y
            if is_straight:
                general = bool(bits.read_unsigned(1))
                vertical = False if general else bool(bits.read_unsigned(1))
                dx = bits.read_signed(count) if general or not vertical else 0
                dy = bits.read_signed(count) if general or vertical else 0
                x += dx
                y += dy
                geometry_x.extend((start_x, x))
                geometry_y.extend((start_y, y))
                records["straight_edges"] += 1
                if dx == 0 and dy == 0:
                    zero_length_edges += 1
            else:
                control_dx = bits.read_signed(count)
                control_dy = bits.read_signed(count)
                anchor_dx = bits.read_signed(count)
                anchor_dy = bits.read_signed(count)
                control_x = x + control_dx
                control_y = y + control_dy
                x = control_x + anchor_dx
                y = control_y + anchor_dy
                geometry_x.extend(_quadratic_extrema(start_x, control_x, x))
                geometry_y.extend(_quadratic_extrema(start_y, control_y, y))
                records["curved_edges"] += 1
                if control_dx == control_dy == anchor_dx == anchor_dy == 0:
                    zero_length_edges += 1
        else:
            flags = bits.read_unsigned(5)
            if flags == 0:
                records["end_shape"] += 1
                break
            records["style_changes"] += 1
            if flags & 0x01:
                count = bits.read_unsigned(5)
                x = bits.read_signed(count)
                y = bits.read_signed(count)
                records["move_to"] += 1
            selections: list[tuple[str, int, int]] = []
            if flags & 0x02:
                selections.append(("fill_style_0", bits.read_unsigned(num_fill_bits), total_fill_styles))
            if flags & 0x04:
                selections.append(("fill_style_1", bits.read_unsigned(num_fill_bits), total_fill_styles))
            if flags & 0x08:
                selections.append(("line_style", bits.read_unsigned(num_line_bits), total_line_styles))
            for kind, selected, available in selections:
                if selected > available:
                    invalid_style_indices.append(
                        {
                            "record": record_index,
                            "kind": kind,
                            "selected": selected,
                            "available": available,
                        }
                    )
            if flags & 0x10:
                bits.align()
                style_reader = ByteReader(node.payload, bits.byte_position)
                new_styles, num_fill_bits, num_line_bits = _read_shape_styles(
                    style_reader, shape_version, swf_version
                )
                total_fill_styles += len(new_styles["fills"])
                total_line_styles += len(new_styles["lines"])
                new_style_blocks.append(new_styles)
                bits.bit_position = style_reader.position * 8
                records["new_style_blocks"] += 1
        record_index += 1
        if record_index > 10_000_000:
            raise SwfConserveError("shape record limit exceeded")
    bits.align()
    consumed = bits.byte_position
    if geometry_x:
        geometry = {
            "twips": {
                "x_min": round(min(geometry_x), 6),
                "x_max": round(max(geometry_x), 6),
                "y_min": round(min(geometry_y), 6),
                "y_max": round(max(geometry_y), 6),
            },
            "pixels": {
                "x_min": _twip_pixels(min(geometry_x)),
                "x_max": _twip_pixels(max(geometry_x)),
                "y_min": _twip_pixels(min(geometry_y)),
                "y_max": _twip_pixels(max(geometry_y)),
            },
        }
        excess = {
            "left": max(0.0, bounds.x_min - min(geometry_x)),
            "right": max(0.0, max(geometry_x) - bounds.x_max),
            "top": max(0.0, bounds.y_min - min(geometry_y)),
            "bottom": max(0.0, max(geometry_y) - bounds.y_max),
        }
        strict_inside = not any(value > 1e-6 for value in excess.values())
        # Shape bounds are integer twips while quadratic extrema are
        # fractional. Historical Flash exporters commonly round those bounds
        # by a twip. Treat <=2 twips as exporter quantization, but retain the
        # exact excess in the report for a conservator to inspect.
        inside = not any(value > 2.0 for value in excess.values())
        excess = {key: round(value, 6) for key, value in excess.items()}
    else:
        geometry = None
        excess = {"left": 0.0, "right": 0.0, "top": 0.0, "bottom": 0.0}
        strict_inside = inside = True
    bitmap_references = []
    matrix_issues = []
    all_style_sets = [styles, *new_style_blocks]
    for style_set_index, style_set in enumerate(all_style_sets):
        candidates = list(style_set["fills"])
        candidates.extend(line.get("fill") for line in style_set["lines"] if line.get("fill"))
        for fill_index, fill in enumerate(candidates):
            if fill["type"] == "bitmap":
                bitmap_references.append(fill["bitmap_id"])
            if "matrix" in fill and abs(fill["matrix"]["values"]["determinant"]) < 1e-12:
                matrix_issues.append(
                    {"style_set": style_set_index, "fill": fill_index, "problem": "singular_matrix"}
                )
    return {
        "path": node.path,
        "tag": node.name,
        "version": shape_version,
        "character_id": character_id,
        "payload_bytes": len(node.payload),
        "payload_sha256": sha256_bytes(node.payload),
        "shape_bounds": bounds.to_json(),
        "shape_bounds_span": {"start": bounds_start, "end": bounds_end},
        "edge_bounds": edge_bounds.to_json(),
        "edge_bounds_span": edge_bounds_span,
        "shape_flags_raw": shape_flags,
        "initial_fill_styles": len(styles["fills"]),
        "initial_line_styles": len(styles["lines"]),
        "total_fill_styles": total_fill_styles,
        "total_line_styles": total_line_styles,
        "style_sets": all_style_sets,
        "records": dict(records),
        "record_count": record_index + 1,
        "zero_length_edges": zero_length_edges,
        "invalid_style_indices": invalid_style_indices,
        "geometry_bounds": geometry,
        "geometry_strictly_inside_declared_bounds": strict_inside,
        "geometry_inside_declared_bounds": inside,
        "bounds_quantization_tolerance_twips": 2,
        "geometry_excess_twips": excess,
        "bitmap_references": sorted(set(bitmap_references)),
        "matrix_issues": matrix_issues,
        "parsed_bytes": consumed,
        "unparsed_bytes": len(node.payload) - consumed,
    }


def _read_filter(reader: ByteReader) -> dict[str, Any]:
    filter_id = reader.u8()
    names = {
        0: "drop_shadow",
        1: "blur",
        2: "glow",
        3: "bevel",
        4: "gradient_glow",
        5: "convolution",
        6: "color_matrix",
        7: "gradient_bevel",
    }
    if filter_id not in names:
        raise SwfConserveError(f"invalid filter id {filter_id}")
    start = reader.position - 1
    if filter_id == 0:
        reader.read(4 + 4 + 4 + 4 + 4 + 2 + 1)
    elif filter_id == 1:
        reader.read(4 + 4 + 1)
    elif filter_id == 2:
        reader.read(4 + 4 + 4 + 2 + 1)
    elif filter_id == 3:
        reader.read(4 + 4 + 4 + 4 + 4 + 4 + 2 + 1)
    elif filter_id in (4, 7):
        count = reader.u8()
        reader.read(count * 4 + count + 4 + 4 + 4 + 4 + 2 + 1)
    elif filter_id == 5:
        columns = reader.u8()
        rows = reader.u8()
        reader.read(4 + 4 + columns * rows * 4 + 4 + 1)
    else:
        reader.read(20 * 4)
    return {"type": names[filter_id], "bytes": reader.position - start}


def _parse_place(node: TagNode) -> dict[str, Any]:
    version = PLACE_VERSIONS[node.code]
    reader = ByteReader(node.payload)
    matrix: Matrix | None = None
    matrix_span: dict[str, int] | None = None
    color_transform: ColorTransform | None = None
    color_transform_span: dict[str, int] | None = None
    filters: list[dict[str, Any]] = []
    flags = 0
    if version == 1:
        character_id = reader.u16()
        depth = reader.u16()
        action = "place"
        matrix, start, end = reader.matrix()
        matrix_span = {"start": start, "end": end}
        if reader.remaining:
            color_transform, start, end = reader.color_transform(False)
            color_transform_span = {"start": start, "end": end}
        ratio = name = clip_depth = class_name = None
        has_clip_actions = False
    else:
        flags = reader.u16() if version >= 3 else reader.u8()
        depth = reader.u16()
        has_character = bool(flags & (1 << 1))
        move = bool(flags & (1 << 0))
        has_image = version >= 3 and bool(flags & (1 << 12))
        has_class = version >= 3 and (bool(flags & (1 << 11)) or (has_image and not has_character))
        class_name = reader.c_string() if has_class else None
        character_id = reader.u16() if has_character else None
        action = "replace" if move and has_character else "modify" if move else "place"
        if flags & (1 << 2):
            matrix, start, end = reader.matrix()
            matrix_span = {"start": start, "end": end}
        if flags & (1 << 3):
            color_transform, start, end = reader.color_transform(True)
            color_transform_span = {"start": start, "end": end}
        ratio = reader.u16() if flags & (1 << 4) else None
        name = reader.c_string() if flags & (1 << 5) else None
        clip_depth = reader.u16() if flags & (1 << 6) else None
        if version >= 3 and flags & (1 << 8):
            filters = [_read_filter(reader) for _ in range(reader.u8())]
        if version >= 3 and flags & (1 << 9):
            reader.u8()  # BlendMode
        if version >= 3 and flags & (1 << 10) and reader.remaining:
            reader.u8()  # BitmapCache
        if version >= 3 and flags & (1 << 13):
            reader.u8()  # Visible
        if version >= 3 and flags & (1 << 14):
            reader.read(4)  # OpaqueBackground RGBA
        has_clip_actions = bool(flags & (1 << 7))
        # ClipActions is the final structured field in PlaceObject2/3.  It is
        # intentionally fingerprinted, not decoded or rewritten.
        if has_clip_actions:
            reader.position = len(reader.data)
        if version >= 4 and reader.remaining:
            reader.position = len(reader.data)  # trailing AMF data
    determinant = matrix.determinant() if matrix else None
    return {
        "path": node.path,
        "tag": node.name,
        "version": version,
        "payload_sha256": sha256_bytes(node.payload),
        "flags_raw": flags,
        "action": action,
        "character_id": character_id,
        "depth": depth,
        "matrix": matrix.to_json() if matrix else None,
        "matrix_span": matrix_span,
        "color_transform": color_transform.to_json() if color_transform else None,
        "color_transform_span": color_transform_span,
        "ratio": ratio,
        "name": name,
        "clip_depth": clip_depth,
        "class_name": class_name,
        "filters": filters,
        "has_clip_actions": has_clip_actions,
        "singular_matrix": determinant is not None and abs(determinant) < 1e-12,
        "unparsed_bytes": reader.remaining,
    }


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    # Old DefineBits payloads sometimes carry an FF D9 FF D8 prefix. Search
    # for the actual SOI rather than rewriting the historical bytes.
    start = data.find(b"\xff\xd8")
    if start < 0:
        return None
    position = start + 2
    sof_markers = set(range(0xC0, 0xC4)) | set(range(0xC5, 0xC8)) | set(range(0xC9, 0xCC)) | set(
        range(0xCD, 0xD0)
    )
    while position + 3 < len(data):
        if data[position] != 0xFF:
            position += 1
            continue
        while position < len(data) and data[position] == 0xFF:
            position += 1
        if position >= len(data):
            return None
        marker = data[position]
        position += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if position + 2 > len(data):
            return None
        length = int.from_bytes(data[position : position + 2], "big")
        if length < 2 or position + length > len(data):
            return None
        if marker in sof_markers and length >= 7:
            height = int.from_bytes(data[position + 3 : position + 5], "big")
            width = int.from_bytes(data[position + 5 : position + 7], "big")
            return width, height
        position += length
    return None


def _image_dimensions(data: bytes) -> tuple[str, int, int] | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
        return "png", int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return "gif", int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    dimensions = _jpeg_dimensions(data)
    if dimensions:
        return "jpeg", dimensions[0], dimensions[1]
    return None


def _parse_bitmap(node: TagNode) -> dict[str, Any]:
    reader = ByteReader(node.payload)
    character_id = reader.u16()
    result: dict[str, Any] = {
        "path": node.path,
        "tag": node.name,
        "character_id": character_id,
        "payload_bytes": len(node.payload),
        "payload_sha256": sha256_bytes(node.payload),
    }
    if node.code in (6, 21):
        data = reader.read(reader.remaining)
        image = _image_dimensions(data)
        result.update(
            {
                "kind": "jpeg_tables_dependent" if node.code == 6 else "self_contained_image",
                "image_bytes": len(data),
                "image_sha256": sha256_bytes(data),
                "image": (
                    {"format": image[0], "width": image[1], "height": image[2]} if image else None
                ),
            }
        )
        return result
    if node.code in (35, 90):
        image_length = reader.u32()
        deblocking = reader.i16() if node.code == 90 else 0
        image_data = reader.read(image_length)
        alpha_data = reader.read(reader.remaining)
        image = _image_dimensions(image_data)
        alpha_decoded = None
        alpha_error = None
        try:
            alpha_decoded = zlib.decompress(alpha_data)
        except zlib.error as error:
            alpha_error = str(error)
        result.update(
            {
                "kind": "jpeg_with_alpha",
                "deblocking_fixed8_raw": deblocking,
                "image_bytes": len(image_data),
                "image_sha256": sha256_bytes(image_data),
                "image": (
                    {"format": image[0], "width": image[1], "height": image[2]} if image else None
                ),
                "alpha_compressed_bytes": len(alpha_data),
                "alpha_sha256": sha256_bytes(alpha_data),
                "alpha_decoded_bytes": len(alpha_decoded) if alpha_decoded is not None else None,
                "alpha_decoded_sha256": (
                    sha256_bytes(alpha_decoded) if alpha_decoded is not None else None
                ),
                "alpha_error": alpha_error,
            }
        )
        return result
    lossless_version = 1 if node.code == 20 else 2
    bitmap_format = reader.u8()
    width = reader.u16()
    height = reader.u16()
    color_table_size = reader.u8() + 1 if bitmap_format == 3 else None
    compressed = reader.read(reader.remaining)
    decoded = None
    decode_error = None
    try:
        decoded = zlib.decompress(compressed)
    except zlib.error as error:
        decode_error = str(error)
    if bitmap_format == 3 and color_table_size is not None:
        entry_bytes = 4 if lossless_version == 2 else 3
        expected = color_table_size * entry_bytes + ((width + 3) & ~3) * height
    elif bitmap_format == 4 and lossless_version == 1:
        expected = ((width * 2 + 3) & ~3) * height
    elif bitmap_format == 5:
        expected = width * height * 4
    else:
        expected = None
    result.update(
        {
            "kind": "lossless",
            "lossless_version": lossless_version,
            "bitmap_format": bitmap_format,
            "width": width,
            "height": height,
            "color_table_entries": color_table_size,
            "compressed_bytes": len(compressed),
            "compressed_sha256": sha256_bytes(compressed),
            "decoded_bytes": len(decoded) if decoded is not None else None,
            "decoded_sha256": sha256_bytes(decoded) if decoded is not None else None,
            "expected_decoded_bytes": expected,
            "decoded_size_matches": decoded is not None and expected == len(decoded),
            "decode_error": decode_error,
        }
    )
    return result


def _parse_morph(node: TagNode) -> dict[str, Any]:
    version = MORPH_VERSIONS[node.code]
    reader = ByteReader(node.payload)
    character_id = reader.u16()
    start_bounds, _, _ = reader.rect()
    end_bounds, _, _ = reader.rect()
    start_edge_bounds = end_edge_bounds = None
    flags = None
    if version >= 2:
        start_edge_bounds, _, _ = reader.rect()
        end_edge_bounds, _, _ = reader.rect()
        flags = reader.u8()
    offset_position = reader.position
    end_edges_offset = reader.u32()
    morph_data_start = reader.position
    end_edges_position = morph_data_start + end_edges_offset
    return {
        "path": node.path,
        "tag": node.name,
        "version": version,
        "character_id": character_id,
        "payload_sha256": sha256_bytes(node.payload),
        "start_bounds": start_bounds.to_json(),
        "end_bounds": end_bounds.to_json(),
        "start_edge_bounds": start_edge_bounds.to_json() if start_edge_bounds else None,
        "end_edge_bounds": end_edge_bounds.to_json() if end_edge_bounds else None,
        "flags_raw": flags,
        "offset_field": offset_position,
        "end_edges_offset": end_edges_offset,
        "end_edges_position": end_edges_position,
        "offset_inside_payload": morph_data_start <= end_edges_position <= len(node.payload),
        "policy": "inspect_and_manual_repair_only",
    }


def _parse_define_sound(node: TagNode) -> dict[str, Any]:
    reader = ByteReader(node.payload)
    character_id = reader.u16()
    flags = reader.u8()
    sample_count = reader.u32()
    compression = flags >> 4
    sample_rate = (5512, 11025, 22050, 44100)[(flags >> 2) & 0x03]
    codec_names = {
        0: "uncompressed_native_endian",
        1: "adpcm",
        2: "mp3",
        3: "uncompressed_little_endian",
        4: "nellymoser_16khz",
        5: "nellymoser_8khz",
        6: "nellymoser",
        10: "aac",
        11: "speex",
    }
    return {
        "path": node.path,
        "character_id": character_id,
        "codec": codec_names.get(compression, f"unknown_{compression}"),
        "sample_rate": sample_rate,
        "sample_size_bits": 16 if flags & 0x02 else 8,
        "channels": 2 if flags & 0x01 else 1,
        "declared_samples": sample_count,
        "encoded_bytes": reader.remaining,
        "payload_sha256": sha256_bytes(node.payload),
    }


def _aggregate_tag_hash(nodes: Iterable[TagNode]) -> str:
    digest = hashlib.sha256()
    for node in sorted(nodes, key=lambda item: item.path):
        digest.update(node.path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(node.code.to_bytes(2, "little"))
        digest.update(len(node.payload).to_bytes(8, "little"))
        digest.update(node.payload)
    return digest.hexdigest()


def _timeline_info(name: str, nodes: Sequence[TagNode], declared_frames: int) -> dict[str, Any]:
    direct_show_frames = sum(node.code == 1 for node in nodes)
    end_positions = [index for index, node in enumerate(nodes) if node.code == 0]
    digest = hashlib.sha256()
    for node in nodes:
        digest.update(node.code.to_bytes(2, "little"))
        digest.update(len(node.payload).to_bytes(8, "little"))
    return {
        "path": name,
        "declared_frames": declared_frames,
        "show_frame_tags": direct_show_frames,
        "frame_count_matches": declared_frames == direct_show_frames,
        "direct_tags": len(nodes),
        "end_tag_count": len(end_positions),
        "end_tag_is_last": end_positions == [len(nodes) - 1],
        "tag_sequence_sha256": digest.hexdigest(),
    }


def _definition_table(document: SwfDocument) -> tuple[dict[int, list[TagNode]], list[dict[str, Any]]]:
    definitions: dict[int, list[TagNode]] = defaultdict(list)
    for node in document.all_tags():
        character_id = node.character_id
        if character_id is not None:
            definitions[character_id].append(node)
    table = []
    for character_id in sorted(definitions):
        nodes = definitions[character_id]
        table.append(
            {
                "character_id": character_id,
                "definitions": [
                    {"path": node.path, "tag": node.name, "payload_sha256": sha256_bytes(node.payload)}
                    for node in nodes
                ],
            }
        )
    return definitions, table


def _symbol_base_bounds(document: SwfDocument, parsed_shapes: Sequence[dict[str, Any]]) -> dict[int, Rect]:
    result: dict[int, Rect] = {}
    for shape in parsed_shapes:
        twips = shape["shape_bounds"]["twips"]
        result[shape["character_id"]] = Rect(
            int(twips["x_min"]), int(twips["x_max"]), int(twips["y_min"]), int(twips["y_max"])
        )
    for node in document.all_tags():
        if node.code in (11, 33, 37) and len(node.payload) >= 3:
            try:
                reader = ByteReader(node.payload)
                character_id = reader.u16()
                bounds, _, _ = reader.rect()
                result[character_id] = bounds
            except SwfConserveError:
                pass
    return result


def _transform_rect(rect: Rect, matrix: Matrix) -> tuple[float, float, float, float]:
    points = []
    for x in (rect.x_min, rect.x_max):
        for y in (rect.y_min, rect.y_max):
            out_x = (
                matrix.scale_x * x + matrix.rotate_skew_1 * y
            ) / 65536.0 + matrix.translate_x
            out_y = (
                matrix.rotate_skew_0 * x + matrix.scale_y * y
            ) / 65536.0 + matrix.translate_y
            points.append((out_x, out_y))
    return (
        min(point[0] for point in points),
        max(point[0] for point in points),
        min(point[1] for point in points),
        max(point[1] for point in points),
    )


def _union_float_bounds(
    first: tuple[float, float, float, float] | None,
    second: tuple[float, float, float, float] | None,
) -> tuple[float, float, float, float] | None:
    if first is None:
        return second
    if second is None:
        return first
    return (
        min(first[0], second[0]),
        max(first[1], second[1]),
        min(first[2], second[2]),
        max(first[3], second[3]),
    )


def _float_bounds_json(bounds: tuple[float, float, float, float] | None) -> dict[str, Any] | None:
    if bounds is None:
        return None
    x_min, x_max, y_min, y_max = bounds
    return {
        "twips": {
            "x_min": round(x_min, 6),
            "x_max": round(x_max, 6),
            "y_min": round(y_min, 6),
            "y_max": round(y_max, 6),
        },
        "pixels": {
            "x_min": _twip_pixels(x_min),
            "x_max": _twip_pixels(x_max),
            "y_min": _twip_pixels(y_min),
            "y_max": _twip_pixels(y_max),
            "width": _twip_pixels(x_max - x_min),
            "height": _twip_pixels(y_max - y_min),
        },
    }


def _simulate_timeline_bounds(
    nodes: Sequence[TagNode], symbol_bounds: Mapping[int, Rect]
) -> tuple[
    tuple[float, float, float, float] | None,
    list[tuple[float, float, float, float] | None],
    list[dict[str, Any]],
]:
    display: dict[int, tuple[int, Matrix]] = {}
    union = None
    frames = []
    issues: list[dict[str, Any]] = []
    for node in nodes:
        if node.code in PLACE_VERSIONS:
            try:
                placement = _parse_place(node)
            except SwfConserveError as error:
                issues.append({"path": node.path, "problem": "unparsed_placement", "detail": str(error)})
                continue
            depth = placement["depth"]
            matrix = (
                Matrix.from_json(placement["matrix"])
                if placement["matrix"] is not None
                else None
            )
            if placement["action"] == "place":
                character_id = placement["character_id"]
                if character_id is not None:
                    display[depth] = (character_id, matrix or Matrix())
            elif placement["action"] == "replace":
                character_id = placement["character_id"]
                if character_id is not None:
                    old_matrix = display.get(depth, (0, Matrix()))[1]
                    display[depth] = (character_id, matrix or old_matrix)
            else:
                if depth not in display:
                    issues.append({"path": node.path, "problem": "modify_missing_depth", "depth": depth})
                else:
                    character_id, old_matrix = display[depth]
                    display[depth] = (character_id, matrix or old_matrix)
        elif node.code == 5 and len(node.payload) >= 4:
            depth = int.from_bytes(node.payload[2:4], "little")
            if depth not in display:
                issues.append({"path": node.path, "problem": "remove_missing_depth", "depth": depth})
            display.pop(depth, None)
        elif node.code == 28 and len(node.payload) >= 2:
            depth = int.from_bytes(node.payload[:2], "little")
            if depth not in display:
                issues.append({"path": node.path, "problem": "remove_missing_depth", "depth": depth})
            display.pop(depth, None)
        elif node.code == 1:
            frame_bounds = None
            for character_id, matrix in display.values():
                local = symbol_bounds.get(character_id)
                if local is not None:
                    frame_bounds = _union_float_bounds(frame_bounds, _transform_rect(local, matrix))
            frames.append(frame_bounds)
            union = _union_float_bounds(union, frame_bounds)
    return union, frames, issues


def _resolve_symbol_bounds(
    document: SwfDocument, parsed_shapes: Sequence[dict[str, Any]]
) -> tuple[dict[int, Rect], dict[int, dict[str, Any]]]:
    bounds = _symbol_base_bounds(document, parsed_shapes)
    sprites = {node.sprite_id: node for node in document.all_tags() if node.code == 39}
    details: dict[int, dict[str, Any]] = {}
    for _ in range(len(sprites) + 1):
        changed = False
        for character_id, node in sprites.items():
            union, frames, issues = _simulate_timeline_bounds(node.children, bounds)
            details[character_id] = {
                "path": node.path,
                "declared_frames": node.sprite_frame_count,
                "calculated_frames": len(frames),
                "content_union": _float_bounds_json(union),
                "display_list_issues": issues,
            }
            if union is not None:
                candidate = Rect(
                    math.floor(union[0]),
                    math.ceil(union[1]),
                    math.floor(union[2]),
                    math.ceil(union[3]),
                )
                if bounds.get(character_id) != candidate:
                    bounds[character_id] = candidate
                    changed = True
        if not changed:
            break
    return bounds, details


def _stage_coverage(
    document: SwfDocument, symbol_bounds: Mapping[int, Rect]
) -> dict[str, Any]:
    union, frames, issues = _simulate_timeline_bounds(document.tags, symbol_bounds)
    outside_frames = 0
    maximum_excess = {"left": 0.0, "right": 0.0, "top": 0.0, "bottom": 0.0}
    for frame in frames:
        if frame is None:
            continue
        excess = {
            "left": max(0.0, document.frame_size.x_min - frame[0]),
            "right": max(0.0, frame[1] - document.frame_size.x_max),
            "top": max(0.0, document.frame_size.y_min - frame[2]),
            "bottom": max(0.0, frame[3] - document.frame_size.y_max),
        }
        if any(excess.values()):
            outside_frames += 1
        for side, value in excess.items():
            maximum_excess[side] = max(maximum_excess[side], value)
    return {
        "method": "conservative_display_list_bounds; animated sprite frame unions are over-approximated",
        "stage": document.frame_size.to_json(),
        "content_union": _float_bounds_json(union),
        "frames_evaluated": len(frames),
        "frames_with_content_outside_stage": outside_frames,
        "maximum_excess_twips": {key: round(value, 6) for key, value in maximum_excess.items()},
        "maximum_excess_pixels": {
            key: _twip_pixels(value) for key, value in maximum_excess.items()
        },
        "display_list_issues": issues,
        "interpretation": (
            "Off-stage content is common in animation and is a review signal, not proof that FrameSize is wrong."
        ),
    }


def audit_document(document: SwfDocument, include_tag_index: bool = False) -> dict[str, Any]:
    all_tags = list(document.all_tags())
    findings: list[dict[str, Any]] = []

    def finding(
        severity: str,
        code: str,
        message: str,
        *,
        path: str | None = None,
        evidence: Any = None,
        patch_class: str | None = None,
        actionable: bool | None = None,
    ) -> None:
        if actionable is None:
            actionable = severity in ("error", "warning") and patch_class in ("A", "B", "C")
        item: dict[str, Any] = {
            "severity": severity,
            "code": code,
            "message": message,
            "actionable": actionable,
        }
        if path is not None:
            item["path"] = path
        if evidence is not None:
            item["evidence"] = evidence
        if patch_class is not None:
            item["patch_class"] = patch_class
        findings.append(item)

    for note in document.parse_notes:
        finding("warning", "tag_list_structure", note, actionable=False)
    if document.frame_rate_raw == 0:
        finding("error", "zero_frame_rate", "The SWF declares a zero frame rate.", patch_class="A")
    if document.frame_count == 0:
        finding("error", "zero_frame_count", "The SWF declares zero root frames.", patch_class="A")

    root_timeline = _timeline_info("root", document.tags, document.frame_count)
    timelines = [root_timeline]
    for node in all_tags:
        if node.code == 39:
            timelines.append(
                _timeline_info(node.path, node.children, node.sprite_frame_count or 0)
            )
    for timeline in timelines:
        if not timeline["frame_count_matches"]:
            finding(
                "error",
                "timeline_frame_count_mismatch",
                "Declared frame count does not match direct ShowFrame tags.",
                path=timeline["path"],
                evidence={
                    "declared": timeline["declared_frames"],
                    "show_frame_tags": timeline["show_frame_tags"],
                },
                patch_class="A",
                actionable=True,
            )
        if not timeline["end_tag_is_last"]:
            finding(
                "error",
                "timeline_end_tag",
                "Timeline does not have exactly one final End tag.",
                path=timeline["path"],
                patch_class="A",
            )

    definitions, definition_table = _definition_table(document)
    for character_id, nodes in definitions.items():
        if len(nodes) > 1:
            finding(
                "error",
                "duplicate_character_id",
                f"Character ID {character_id} is defined more than once.",
                evidence=[node.path for node in nodes],
                patch_class="A",
            )

    shapes = []
    for node in all_tags:
        if node.code not in SHAPE_VERSIONS:
            continue
        try:
            shape = _parse_shape(node, document.version)
            shapes.append(shape)
        except SwfConserveError as error:
            finding(
                "error",
                "shape_parse_error",
                str(error),
                path=node.path,
                patch_class="A",
            )
            continue
        if not shape["geometry_inside_declared_bounds"]:
            finding(
                "warning",
                "shape_geometry_exceeds_bounds",
                f"Shape {shape['character_id']} geometry exceeds declared bounds by more than two twips.",
                path=node.path,
                evidence=shape["geometry_excess_twips"],
                patch_class="A",
                actionable=True,
            )
        if shape["invalid_style_indices"]:
            finding(
                "error",
                "shape_style_index",
                f"Shape {shape['character_id']} selects a nonexistent style.",
                path=node.path,
                evidence=shape["invalid_style_indices"],
                patch_class="A",
            )
        if shape["zero_length_edges"]:
            finding(
                "review",
                "zero_length_shape_edges",
                f"Shape {shape['character_id']} has zero-length edge records; preserve unless proven redundant.",
                path=node.path,
                evidence={"count": shape["zero_length_edges"]},
                patch_class="C",
                actionable=False,
            )
        if shape["matrix_issues"]:
            finding(
                "warning",
                "shape_fill_matrix",
                f"Shape {shape['character_id']} contains a singular fill matrix.",
                path=node.path,
                evidence=shape["matrix_issues"],
                patch_class="A",
            )

    placements = []
    placement_parse_errors = 0
    for node in all_tags:
        if node.code not in PLACE_VERSIONS:
            continue
        try:
            placement = _parse_place(node)
            placements.append(placement)
        except SwfConserveError as error:
            placement_parse_errors += 1
            finding(
                "error",
                "placement_parse_error",
                str(error),
                path=node.path,
                patch_class="A",
            )
            continue
        if placement["singular_matrix"]:
            finding(
                "warning",
                "singular_placement_matrix",
                "Placement transform is singular.",
                path=node.path,
                patch_class="C",
                actionable=True,
            )

    referenced_character_ids = sorted(
        {
            placement["character_id"]
            for placement in placements
            if placement["character_id"] is not None
        }
        | {bitmap_id for shape in shapes for bitmap_id in shape["bitmap_references"]}
    )
    unresolved = [character_id for character_id in referenced_character_ids if character_id not in definitions]
    if unresolved:
        finding(
            "error",
            "unresolved_character_reference",
            "One or more placements or bitmap fills reference undefined Character IDs.",
            evidence=unresolved,
            patch_class="A",
        )

    bitmaps = []
    for node in all_tags:
        if node.code not in BITMAP_CODES:
            continue
        try:
            bitmap = _parse_bitmap(node)
            bitmaps.append(bitmap)
        except SwfConserveError as error:
            finding("error", "bitmap_parse_error", str(error), path=node.path, patch_class="A")
            continue
        if bitmap.get("decode_error") or bitmap.get("alpha_error"):
            finding(
                "error",
                "bitmap_compression_error",
                f"Bitmap {bitmap['character_id']} has an invalid compressed payload.",
                path=node.path,
                evidence=bitmap.get("decode_error") or bitmap.get("alpha_error"),
                patch_class="B",
            )
        if bitmap.get("decoded_size_matches") is False:
            finding(
                "warning",
                "bitmap_decoded_size",
                f"Bitmap {bitmap['character_id']} decoded size does not match its declared geometry.",
                path=node.path,
                patch_class="A",
            )

    morphs = []
    for node in all_tags:
        if node.code not in MORPH_VERSIONS:
            continue
        try:
            morph = _parse_morph(node)
            morphs.append(morph)
        except SwfConserveError as error:
            finding("error", "morph_parse_error", str(error), path=node.path, patch_class="A")
            continue
        if not morph["offset_inside_payload"]:
            finding(
                "error",
                "morph_edge_offset",
                f"Morph shape {morph['character_id']} has an invalid end-edge offset.",
                path=node.path,
                patch_class="A",
            )

    background_tags = []
    for node in all_tags:
        if node.code == 9:
            if len(node.payload) != 3:
                finding(
                    "error",
                    "background_color_length",
                    "SetBackgroundColor payload is not exactly three bytes.",
                    path=node.path,
                    patch_class="A",
                )
            else:
                background_tags.append(
                    {
                        "path": node.path,
                        "rgb": list(node.payload),
                        "hex": f"#{node.payload.hex()}",
                        "payload_sha256": sha256_bytes(node.payload),
                    }
                )

    action_nodes = [node for node in all_tags if node.code in ACTION_CODES]
    action_entries = [
        {
            "path": node.path,
            "tag": node.name,
            "bytes": len(node.payload),
            "payload_sha256": sha256_bytes(node.payload),
        }
        for node in action_nodes
    ]
    audio_nodes = [node for node in all_tags if node.code in AUDIO_CODES]
    define_sounds = []
    for node in audio_nodes:
        if node.code == 14:
            try:
                define_sounds.append(_parse_define_sound(node))
            except SwfConserveError as error:
                finding("error", "sound_parse_error", str(error), path=node.path)

    symbol_bounds, sprite_bounds = _resolve_symbol_bounds(document, shapes)
    stage_coverage = _stage_coverage(document, symbol_bounds)
    if stage_coverage["frames_with_content_outside_stage"]:
        finding(
            "review",
            "content_outside_stage",
            "Conservative display-list bounds extend outside FrameSize on some frames; review visually before changing the stage.",
            evidence={
                "frames": stage_coverage["frames_with_content_outside_stage"],
                "maximum_excess_pixels": stage_coverage["maximum_excess_pixels"],
            },
            patch_class="C",
            actionable=False,
        )

    matrix_placements = [placement for placement in placements if placement["matrix"]]
    fractional_translation = 0
    near_pixel_translation = 0
    non_unit_scale = 0
    nonzero_skew = 0
    unique_matrices: set[tuple[int, ...]] = set()
    for placement in matrix_placements:
        matrix = Matrix.from_json(placement["matrix"])
        unique_matrices.add(dataclasses.astuple(matrix))
        if matrix.translate_x % 20 or matrix.translate_y % 20:
            fractional_translation += 1
        x_distance = min(matrix.translate_x % 20, (-matrix.translate_x) % 20)
        y_distance = min(matrix.translate_y % 20, (-matrix.translate_y) % 20)
        if (x_distance or y_distance) and x_distance <= 1 and y_distance <= 1:
            near_pixel_translation += 1
        if matrix.scale_x != 65536 or matrix.scale_y != 65536:
            non_unit_scale += 1
        if matrix.rotate_skew_0 or matrix.rotate_skew_1:
            nonzero_skew += 1

    recursive_counts = Counter(node.name for node in all_tags)
    root_counts = Counter(node.name for node in document.tags)
    unknown_codes = sorted({node.code for node in all_tags if node.code not in TAG_NAMES})
    severity_counts = Counter(item["severity"] for item in findings)
    actionable = [item for item in findings if item["actionable"]]
    report: dict[str, Any] = {
        "format": AUDIT_FORMAT,
        "patcher_version": PATCHER_VERSION,
        "mode": "read_only",
        "source": {
            "path": str(document.source_path),
            "sha256": document.source_sha256,
            "file_bytes": len(document.raw),
        },
        "header": {
            "signature": document.signature,
            "compression": {"FWS": "none", "CWS": "zlib", "ZWS": "lzma"}[
                document.signature
            ],
            "version": document.version,
            "declared_file_length": document.declared_length,
            "decoded_file_length": len(document.body) + 8,
            "length_matches": document.declared_length == len(document.body) + 8,
            "frame_size": document.frame_size.to_json(),
            "frame_rate_raw_fixed8": document.frame_rate_raw,
            "frame_rate": document.fps,
            "frame_count": document.frame_count,
            "duration_seconds": (
                round(document.frame_count / document.fps, 9) if document.fps else None
            ),
        },
        "structure": {
            "root_tags": len(document.tags),
            "recursive_tags": len(all_tags),
            "maximum_sprite_depth": max((node.path.count("/sprite/") for node in all_tags), default=0),
            "root_tag_inventory": dict(sorted(root_counts.items())),
            "recursive_tag_inventory": dict(sorted(recursive_counts.items())),
            "unknown_tag_codes": unknown_codes,
            "timelines": timelines,
            "character_definitions": definition_table,
            "referenced_character_ids": referenced_character_ids,
            "unresolved_character_ids": unresolved,
        },
        "whitelist_audit": {
            "frame_size": {
                "value": document.frame_size.to_json(),
                "stage_coverage": stage_coverage,
                "policy": "patch_only_after_visual_evidence_of_unintended_clipping",
            },
            "shapes": {
                "count": len(shapes),
                "items": shapes,
            },
            "placements": {
                "count": len(placements),
                "parse_errors": placement_parse_errors,
                "transform_summary": {
                    "placements_with_matrix": len(matrix_placements),
                    "unique_matrices": len(unique_matrices),
                    "fractional_twip_translations": fractional_translation,
                    "within_one_twip_of_pixel_grid": near_pixel_translation,
                    "non_unit_scale": non_unit_scale,
                    "nonzero_skew": nonzero_skew,
                    "singular": sum(placement["singular_matrix"] for placement in placements),
                    "interpretation": "Fractional placement is reported, not treated as a defect.",
                },
                "items": placements,
            },
            "sprites": {
                "count": sum(node.code == 39 for node in all_tags),
                "bounds": {str(key): value for key, value in sorted(sprite_bounds.items())},
            },
            "bitmaps": {"count": len(bitmaps), "items": bitmaps},
            "morph_shapes": {"count": len(morphs), "items": morphs},
            "background_colors": background_tags,
        },
        "protected_content": {
            "actionscript": {
                "policy": "byte_identical",
                "count": len(action_nodes),
                "aggregate_sha256": _aggregate_tag_hash(action_nodes),
                "items": action_entries,
            },
            "audio": {
                "policy": "extract_and_analyze_only; never patched in SWF",
                "count": len(audio_nodes),
                "aggregate_sha256": _aggregate_tag_hash(audio_nodes),
                "inventory": dict(sorted(Counter(node.name for node in audio_nodes).items())),
                "define_sounds": define_sounds,
            },
        },
        "invariant_fingerprints": invariant_fingerprints(document),
        "findings": findings,
        "summary": {
            "severity_counts": dict(sorted(severity_counts.items())),
            "actionable_findings": len(actionable),
            "patch_recommended": bool(actionable),
            "proposed_changes": [],
            "conclusion": (
                "No source patch is justified by the structural audit."
                if not actionable
                else "Review actionable findings and visual evidence before authoring a patch manifest."
            ),
        },
    }
    if include_tag_index:
        report["tag_index"] = [node.to_index_json() for node in all_tags]
    return report


def invariant_fingerprints(document: SwfDocument) -> dict[str, Any]:
    all_tags = list(document.all_tags())
    action_nodes = [node for node in all_tags if node.code in ACTION_CODES]
    audio_nodes = [node for node in all_tags if node.code in AUDIO_CODES]
    tag_layout = hashlib.sha256()
    depths = hashlib.sha256()
    character_definitions = hashlib.sha256()
    for node in all_tags:
        tag_layout.update(node.path.encode("utf-8"))
        tag_layout.update(b"\0")
        tag_layout.update(node.code.to_bytes(2, "little"))
        if node.character_id is not None:
            character_definitions.update(node.path.encode("utf-8"))
            character_definitions.update(node.code.to_bytes(2, "little"))
            character_definitions.update(node.character_id.to_bytes(2, "little"))
        if node.code in PLACE_VERSIONS:
            try:
                placement = _parse_place(node)
            except SwfConserveError:
                continue
            depths.update(node.path.encode("utf-8"))
            depths.update(placement["depth"].to_bytes(2, "little"))
        elif node.code == 5 and len(node.payload) >= 4:
            depths.update(node.path.encode("utf-8"))
            depths.update(node.payload[2:4])
        elif node.code == 28 and len(node.payload) >= 2:
            depths.update(node.path.encode("utf-8"))
            depths.update(node.payload[:2])
    timeline_counts = {
        "root": {
            "declared": document.frame_count,
            "show_frames": sum(node.code == 1 for node in document.tags),
        }
    }
    for node in all_tags:
        if node.code == 39:
            timeline_counts[node.path] = {
                "declared": node.sprite_frame_count,
                "show_frames": sum(child.code == 1 for child in node.children),
            }
    return {
        "tag_order_and_codes_sha256": tag_layout.hexdigest(),
        "character_ids_sha256": character_definitions.hexdigest(),
        "display_list_depths_sha256": depths.hexdigest(),
        "actionscript_payloads_sha256": _aggregate_tag_hash(action_nodes),
        "audio_payloads_sha256": _aggregate_tag_hash(audio_nodes),
        "timeline_counts": timeline_counts,
    }


def _canonical_json_sha256(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return sha256_bytes(encoded)


def _resolve_tag(
    document: SwfDocument,
    change: Mapping[str, Any],
    allowed_codes: set[int],
    label: str,
) -> TagNode:
    path = change.get("path")
    if path is not None:
        if not isinstance(path, str):
            raise SwfConserveError(f"{label} path must be a string")
        node = document.tag_by_path(path)
    elif "character_id" in change:
        try:
            character_id = int(change["character_id"])
        except (TypeError, ValueError) as error:
            raise SwfConserveError(f"{label} character_id must be an integer") from error
        candidates = [
            node
            for node in document.tags_by_character_id(character_id)
            if node.code in allowed_codes
        ]
        if len(candidates) != 1:
            raise SwfConserveError(
                f"{label} character_id {character_id} resolves to {len(candidates)} allowed tags; use path"
            )
        node = candidates[0]
    else:
        candidates = [node for node in document.all_tags() if node.code in allowed_codes]
        if len(candidates) != 1:
            raise SwfConserveError(f"{label} must specify path or a unique character_id")
        node = candidates[0]
    if node.code not in allowed_codes:
        raise SwfConserveError(f"{label} targets disallowed tag {node.name} at {node.path}")
    expected_hash = change.get("expected_payload_sha256")
    if not isinstance(expected_hash, str) or len(expected_hash) != 64:
        raise SwfConserveError(f"{label} requires expected_payload_sha256")
    actual_hash = sha256_bytes(node.payload)
    if actual_hash != expected_hash.lower():
        raise SwfConserveError(
            f"{label} expected payload {expected_hash}, found {actual_hash} at {node.path}"
        )
    return node


def _require_change_metadata(change: Mapping[str, Any], index: int) -> tuple[str, str]:
    identifier = change.get("id")
    if not isinstance(identifier, str) or not identifier.strip():
        raise SwfConserveError(f"change {index} requires a nonempty id")
    patch_class = change.get("class")
    if patch_class not in ("A", "B", "C"):
        if patch_class == "D":
            raise SwfConserveError(f"change {identifier} is creative class D and is prohibited")
        raise SwfConserveError(f"change {identifier} class must be A, B, or C")
    reason = change.get("reason")
    evidence = change.get("evidence")
    if not isinstance(reason, str) or not reason.strip():
        raise SwfConserveError(f"change {identifier} requires a nonempty reason")
    if evidence in (None, "", [], {}):
        raise SwfConserveError(f"change {identifier} requires concrete evidence")
    return identifier, patch_class


def _replace_spans(payload: bytes, spans: Sequence[tuple[int, int, bytes]]) -> bytes:
    result = payload
    previous_start = len(payload) + 1
    for start, end, replacement in sorted(spans, reverse=True):
        if not 0 <= start <= end <= len(payload) or end > previous_start:
            raise SwfConserveError("overlapping or invalid payload replacement span")
        result = result[:start] + replacement + result[end:]
        previous_start = start
    return result


def _read_asset(
    manifest_dir: pathlib.Path,
    relative_path: Any,
    expected_sha256: Any,
    label: str,
) -> tuple[pathlib.Path, bytes]:
    if not isinstance(relative_path, str) or not relative_path:
        raise SwfConserveError(f"{label} requires a file path")
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        raise SwfConserveError(f"{label} requires a SHA-256")
    path = (manifest_dir / relative_path).resolve()
    try:
        data = path.read_bytes()
    except OSError as error:
        raise SwfConserveError(f"cannot read {label} {path}: {error}") from error
    actual = sha256_bytes(data)
    if actual != expected_sha256.lower():
        raise SwfConserveError(f"{label} expected SHA-256 {expected_sha256}, found {actual}")
    return path, data


def _patch_bitmap_payload(
    node: TagNode,
    change: Mapping[str, Any],
    manifest_dir: pathlib.Path,
) -> tuple[bytes, dict[str, Any]]:
    parsed = _parse_bitmap(node)
    if node.code in (6, 21):
        asset_path, image_data = _read_asset(
            manifest_dir,
            change.get("image_file"),
            change.get("image_sha256"),
            "bitmap image",
        )
        replacement_image = _image_dimensions(image_data)
        original_image = parsed.get("image")
        if (
            original_image
            and replacement_image
            and (original_image["width"], original_image["height"])
            != (replacement_image[1], replacement_image[2])
            and change.get("allow_dimension_change") is not True
        ):
            raise SwfConserveError(
                "replacement bitmap dimensions differ; set allow_dimension_change=true only with evidence"
            )
        new_payload = node.payload[:2] + image_data
        return new_payload, {
            "asset": str(asset_path),
            "before_image_sha256": parsed["image_sha256"],
            "after_image_sha256": sha256_bytes(image_data),
        }
    if node.code in (35, 90):
        reader = ByteReader(node.payload)
        prefix_id = reader.read(2)
        image_length = reader.u32()
        deblocking_bytes = reader.read(2) if node.code == 90 else b""
        old_image = reader.read(image_length)
        old_alpha = reader.read(reader.remaining)
        asset_path, image_data = _read_asset(
            manifest_dir,
            change.get("image_file"),
            change.get("image_sha256"),
            "bitmap image",
        )
        replacement_image = _image_dimensions(image_data)
        original_image = parsed.get("image")
        if (
            original_image
            and replacement_image
            and (original_image["width"], original_image["height"])
            != (replacement_image[1], replacement_image[2])
            and change.get("allow_dimension_change") is not True
        ):
            raise SwfConserveError(
                "replacement bitmap dimensions differ; set allow_dimension_change=true only with evidence"
            )
        alpha_path = None
        if "alpha_file" in change:
            alpha_path, alpha_raw = _read_asset(
                manifest_dir,
                change.get("alpha_file"),
                change.get("alpha_sha256"),
                "bitmap alpha plane",
            )
            if replacement_image and len(alpha_raw) != replacement_image[1] * replacement_image[2]:
                raise SwfConserveError(
                    "bitmap alpha plane length does not equal replacement width times height"
                )
            alpha_data = zlib.compress(alpha_raw, level=9)
        else:
            alpha_data = old_alpha
            if original_image and replacement_image and (
                original_image["width"], original_image["height"]
            ) != (replacement_image[1], replacement_image[2]):
                raise SwfConserveError(
                    "dimension-changing JPEG alpha replacement must provide a matching alpha_file"
                )
        new_payload = (
            prefix_id
            + len(image_data).to_bytes(4, "little")
            + deblocking_bytes
            + image_data
            + alpha_data
        )
        return new_payload, {
            "asset": str(asset_path),
            "alpha_asset": str(alpha_path) if alpha_path else None,
            "before_image_sha256": sha256_bytes(old_image),
            "after_image_sha256": sha256_bytes(image_data),
            "before_alpha_compressed_sha256": sha256_bytes(old_alpha),
            "after_alpha_compressed_sha256": sha256_bytes(alpha_data),
        }
    # DefineBitsLossless / DefineBitsLossless2: the asset is the exact
    # decompressed SWF bitmap plane (palette plus padded rows where applicable).
    reader = ByteReader(node.payload)
    reader.read(2)
    bitmap_format = reader.u8()
    reader.u16()
    reader.u16()
    if bitmap_format == 3:
        reader.u8()
    prefix = node.payload[: reader.position]
    old_compressed = node.payload[reader.position :]
    asset_path, pixels = _read_asset(
        manifest_dir,
        change.get("pixels_file"),
        change.get("pixels_sha256"),
        "lossless bitmap plane",
    )
    expected_size = parsed.get("expected_decoded_bytes")
    if expected_size is None or len(pixels) != expected_size:
        raise SwfConserveError(
            f"lossless bitmap plane is {len(pixels)} bytes; expected {expected_size}"
        )
    compressed = zlib.compress(pixels, level=9)
    return prefix + compressed, {
        "asset": str(asset_path),
        "before_decoded_sha256": parsed.get("decoded_sha256"),
        "after_decoded_sha256": sha256_bytes(pixels),
        "before_compressed_sha256": sha256_bytes(old_compressed),
        "after_compressed_sha256": sha256_bytes(compressed),
    }


def _validate_replacement_payload(node: TagNode, payload: bytes, swf_version: int) -> None:
    if len(payload) < 2:
        raise SwfConserveError("replacement payload is too short for a Character ID")
    old_id = node.character_id
    new_id = int.from_bytes(payload[:2], "little")
    if old_id != new_id:
        raise SwfConserveError(
            f"replacement changes Character ID {old_id} to {new_id}, which is prohibited"
        )
    synthetic = dataclasses.replace(node, payload=payload, payload_end=node.payload_start + len(payload))
    if node.code in SHAPE_VERSIONS:
        parsed = _parse_shape(synthetic, swf_version)
        if parsed["unparsed_bytes"]:
            raise SwfConserveError("replacement shape payload has trailing unparsed bytes")
    elif node.code in BITMAP_CODES:
        _parse_bitmap(synthetic)
    elif node.code in MORPH_VERSIONS:
        parsed = _parse_morph(synthetic)
        if not parsed["offset_inside_payload"]:
            raise SwfConserveError("replacement morph payload has an invalid end-edge offset")


def apply_patch_manifest(
    document: SwfDocument,
    manifest: Mapping[str, Any],
    manifest_dir: pathlib.Path,
    output_path: pathlib.Path,
) -> tuple[bytes, dict[str, Any]]:
    if manifest.get("format") != PATCH_FORMAT:
        raise SwfConserveError(f"manifest format must be {PATCH_FORMAT}")
    source_sha256 = manifest.get("source_sha256")
    if source_sha256 != document.source_sha256:
        raise SwfConserveError(
            f"manifest source_sha256 is {source_sha256!r}; input is {document.source_sha256}"
        )
    changes = manifest.get("changes")
    if not isinstance(changes, list):
        raise SwfConserveError("manifest changes must be an array")
    replacements: dict[str, bytes] = {}
    frame_size: Rect | None = None
    records: list[dict[str, Any]] = []
    identifiers: set[str] = set()
    changed_paths: set[str] = set()
    frame_size_changed = False
    for index, raw_change in enumerate(changes):
        if not isinstance(raw_change, Mapping):
            raise SwfConserveError(f"change {index} must be an object")
        change = raw_change
        identifier, patch_class = _require_change_metadata(change, index)
        if identifier in identifiers:
            raise SwfConserveError(f"duplicate change id {identifier}")
        identifiers.add(identifier)
        operation = change.get("op")
        base_record: dict[str, Any] = {
            "id": identifier,
            "op": operation,
            "class": patch_class,
            "reason": change["reason"],
            "evidence": change["evidence"],
        }
        if operation == "set_frame_size":
            if frame_size is not None:
                raise SwfConserveError("manifest may contain only one set_frame_size operation")
            expected = Rect.from_json(change.get("expected", {}), "expected FrameSize")
            if expected != document.frame_size:
                raise SwfConserveError(
                    f"set_frame_size expected {expected}, source has {document.frame_size}"
                )
            frame_size = Rect.from_json(change.get("value", {}), "new FrameSize")
            if frame_size == document.frame_size:
                raise SwfConserveError("set_frame_size is a no-op")
            frame_size_changed = True
            base_record.update(
                {"target": "header.FrameSize", "before": expected.to_json(), "after": frame_size.to_json()}
            )
            records.append(base_record)
            continue
        if operation == "set_background_color":
            node = _resolve_tag(document, change, {9}, identifier)
            expected = change.get("expected_rgb")
            value = change.get("rgb")
            if not (
                isinstance(expected, list)
                and isinstance(value, list)
                and len(expected) == len(value) == 3
            ):
                raise SwfConserveError(f"{identifier} RGB values must be three-element arrays")
            try:
                expected_bytes = bytes(int(component) for component in expected)
                new_payload = bytes(int(component) for component in value)
            except (TypeError, ValueError, OverflowError) as error:
                raise SwfConserveError(f"{identifier} RGB components must be bytes") from error
            if node.payload != expected_bytes:
                raise SwfConserveError(f"{identifier} expected RGB does not match {node.path}")
            extra = {}
        elif operation == "set_shape_bounds":
            node = _resolve_tag(document, change, set(SHAPE_VERSIONS), identifier)
            parsed = _parse_shape(node, document.version)
            expected = Rect.from_json(change.get("expected", {}), "expected shape bounds")
            actual_twips = parsed["shape_bounds"]["twips"]
            actual = Rect(
                actual_twips["x_min"],
                actual_twips["x_max"],
                actual_twips["y_min"],
                actual_twips["y_max"],
            )
            if expected != actual:
                raise SwfConserveError(f"{identifier} expected shape bounds do not match {node.path}")
            value = Rect.from_json(change.get("value", {}), "new shape bounds")
            spans = [
                (
                    parsed["shape_bounds_span"]["start"],
                    parsed["shape_bounds_span"]["end"],
                    encode_rect(value),
                )
            ]
            edge_record = None
            if "edge_bounds" in change:
                if parsed["edge_bounds_span"] is None:
                    raise SwfConserveError(f"{identifier} cannot set edge bounds on pre-v4 shape")
                edge_value = Rect.from_json(change["edge_bounds"], "new edge bounds")
                edge_record = edge_value.to_json()
                spans.append(
                    (
                        parsed["edge_bounds_span"]["start"],
                        parsed["edge_bounds_span"]["end"],
                        encode_rect(edge_value),
                    )
                )
            new_payload = _replace_spans(node.payload, spans)
            _validate_replacement_payload(node, new_payload, document.version)
            reparsed_shape = _parse_shape(dataclasses.replace(node, payload=new_payload), document.version)
            if (
                not reparsed_shape["geometry_inside_declared_bounds"]
                and change.get("allow_geometry_outside_bounds") is not True
            ):
                raise SwfConserveError(
                    f"{identifier} new bounds exclude shape geometry; explicit override required"
                )
            extra = {"before_bounds": actual.to_json(), "after_bounds": value.to_json()}
            if edge_record is not None:
                extra["after_edge_bounds"] = edge_record
        elif operation == "set_place_matrix":
            node = _resolve_tag(document, change, set(PLACE_VERSIONS), identifier)
            parsed = _parse_place(node)
            if parsed["matrix_span"] is None or parsed["matrix"] is None:
                raise SwfConserveError(f"{identifier} target has no encoded MATRIX field")
            expected = Matrix.from_json(change.get("expected", {}))
            actual = Matrix.from_json(parsed["matrix"])
            if expected != actual:
                raise SwfConserveError(f"{identifier} expected matrix does not match {node.path}")
            value = Matrix.from_json(change.get("value", {}))
            if abs(value.determinant()) < 1e-12:
                raise SwfConserveError(f"{identifier} refuses to create a singular matrix")
            span = parsed["matrix_span"]
            new_payload = _replace_spans(
                node.payload, [(span["start"], span["end"], encode_matrix(value))]
            )
            reparsed = _parse_place(dataclasses.replace(node, payload=new_payload))
            if Matrix.from_json(reparsed["matrix"]) != value:
                raise SwfConserveError(f"{identifier} matrix did not round-trip")
            extra = {"before_matrix": actual.to_json(), "after_matrix": value.to_json()}
        elif operation == "set_place_color_transform":
            node = _resolve_tag(document, change, set(PLACE_VERSIONS), identifier)
            parsed = _parse_place(node)
            if parsed["color_transform_span"] is None or parsed["color_transform"] is None:
                raise SwfConserveError(f"{identifier} target has no encoded CXFORM field")
            has_alpha = PLACE_VERSIONS[node.code] >= 2
            expected = ColorTransform.from_json(change.get("expected", {}), has_alpha)
            actual = ColorTransform.from_json(parsed["color_transform"], has_alpha)
            if expected != actual:
                raise SwfConserveError(f"{identifier} expected CXFORM does not match {node.path}")
            value = ColorTransform.from_json(change.get("value", {}), has_alpha)
            span = parsed["color_transform_span"]
            new_payload = _replace_spans(
                node.payload, [(span["start"], span["end"], encode_color_transform(value))]
            )
            reparsed = _parse_place(dataclasses.replace(node, payload=new_payload))
            if ColorTransform.from_json(reparsed["color_transform"], has_alpha) != value:
                raise SwfConserveError(f"{identifier} CXFORM did not round-trip")
            extra = {
                "before_color_transform": actual.to_json(),
                "after_color_transform": value.to_json(),
            }
        elif operation == "replace_bitmap_data":
            node = _resolve_tag(document, change, BITMAP_CODES, identifier)
            new_payload, extra = _patch_bitmap_payload(node, change, manifest_dir)
            _validate_replacement_payload(node, new_payload, document.version)
        elif operation == "replace_whitelisted_tag_payload":
            node = _resolve_tag(document, change, RAW_REPLACEMENT_CODES, identifier)
            if node.code in MORPH_VERSIONS and change.get("manual_repair") is not True:
                raise SwfConserveError(f"{identifier} morph replacement requires manual_repair=true")
            asset_path, new_payload = _read_asset(
                manifest_dir,
                change.get("payload_file"),
                change.get("payload_sha256"),
                "replacement tag payload",
            )
            _validate_replacement_payload(node, new_payload, document.version)
            extra = {"asset": str(asset_path)}
        else:
            raise SwfConserveError(f"change {identifier} uses unsupported operation {operation!r}")
        if node.path in changed_paths:
            raise SwfConserveError(f"multiple operations target {node.path}")
        if new_payload == node.payload:
            raise SwfConserveError(f"change {identifier} is a no-op")
        changed_paths.add(node.path)
        replacements[node.path] = new_payload
        base_record.update(
            {
                "target": node.path,
                "tag": node.name,
                "character_id": node.character_id,
                "before_payload_sha256": sha256_bytes(node.payload),
                "after_payload_sha256": sha256_bytes(new_payload),
                "before_payload_bytes": len(node.payload),
                "after_payload_bytes": len(new_payload),
                **extra,
            }
        )
        records.append(base_record)

    output_raw = document.serialize(replacements, frame_size)
    patched = SwfDocument.from_bytes(output_raw, output_path.resolve())
    verification = verify_documents(
        document,
        patched,
        allowed_changed_paths=changed_paths,
        allow_frame_size_change=frame_size_changed,
    )
    if not verification["all_invariants_passed"]:
        failed = [check["name"] for check in verification["checks"] if not check["passed"]]
        raise SwfConserveError(f"patched SWF failed conservation invariants: {failed}")
    provenance = {
        "format": PROVENANCE_FORMAT,
        "patcher_version": PATCHER_VERSION,
        "manifest_sha256": _canonical_json_sha256(manifest),
        "source": {
            "path": str(document.source_path),
            "sha256": document.source_sha256,
            "bytes": len(document.raw),
        },
        "output": {
            "path": str(output_path.resolve()),
            "sha256": sha256_bytes(output_raw),
            "bytes": len(output_raw),
        },
        "compression_preserved": document.signature == patched.signature,
        "changes": records,
        "timeline_changed": False,
        "actionscript_changed": False,
        "audio_changed_in_swf": False,
        "verification": verification,
    }
    return output_raw, provenance


def verify_documents(
    source: SwfDocument,
    patched: SwfDocument,
    *,
    allowed_changed_paths: set[str] | None = None,
    allow_frame_size_change: bool = False,
) -> dict[str, Any]:
    allowed = allowed_changed_paths or set()
    source_fingerprints = invariant_fingerprints(source)
    patched_fingerprints = invariant_fingerprints(patched)
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, before: Any = None, after: Any = None) -> None:
        item: dict[str, Any] = {"name": name, "passed": bool(passed)}
        if before is not None or after is not None:
            item.update({"before": before, "after": after})
        checks.append(item)

    check("signature_preserved", source.signature == patched.signature, source.signature, patched.signature)
    check("version_preserved", source.version == patched.version, source.version, patched.version)
    check(
        "frame_rate_preserved",
        source.frame_rate_raw == patched.frame_rate_raw,
        source.frame_rate_raw,
        patched.frame_rate_raw,
    )
    check("frame_count_preserved", source.frame_count == patched.frame_count, source.frame_count, patched.frame_count)
    check(
        "frame_size_policy",
        source.frame_size == patched.frame_size or allow_frame_size_change,
        source.frame_size.to_json(),
        patched.frame_size.to_json(),
    )
    check("root_trailing_bytes_preserved", source.root_trailing == patched.root_trailing)
    for fingerprint in (
        "tag_order_and_codes_sha256",
        "character_ids_sha256",
        "display_list_depths_sha256",
        "actionscript_payloads_sha256",
        "audio_payloads_sha256",
        "timeline_counts",
    ):
        check(
            fingerprint,
            source_fingerprints[fingerprint] == patched_fingerprints[fingerprint],
            source_fingerprints[fingerprint],
            patched_fingerprints[fingerprint],
        )
    source_leaves = {node.path: node for node in iter_leaf_tags(source.tags)}
    patched_leaves = {node.path: node for node in iter_leaf_tags(patched.tags)}
    check("leaf_tag_paths_preserved", set(source_leaves) == set(patched_leaves))
    unexpected_changes = []
    for path in sorted(set(source_leaves) & set(patched_leaves)):
        before = source_leaves[path]
        after = patched_leaves[path]
        if before.code != after.code:
            unexpected_changes.append({"path": path, "problem": "tag_code_changed"})
        elif before.payload != after.payload and path not in allowed:
            unexpected_changes.append(
                {
                    "path": path,
                    "problem": "payload_changed_outside_manifest",
                    "before": sha256_bytes(before.payload),
                    "after": sha256_bytes(after.payload),
                }
            )
    check("unchanged_leaf_payloads_byte_identical", not unexpected_changes, [], unexpected_changes)
    actual_changed = {
        path
        for path in set(source_leaves) & set(patched_leaves)
        if source_leaves[path].payload != patched_leaves[path].payload
    }
    check("manifest_change_set_exact", actual_changed == allowed, sorted(allowed), sorted(actual_changed))
    return {
        "format": VERIFY_FORMAT,
        "patcher_version": PATCHER_VERSION,
        "source_sha256": source.source_sha256,
        "patched_sha256": patched.source_sha256,
        "allowed_changed_paths": sorted(allowed),
        "frame_size_change_allowed": allow_frame_size_change,
        "checks": checks,
        "all_invariants_passed": all(item["passed"] for item in checks),
    }


def manifest_template(document: SwfDocument) -> dict[str, Any]:
    return {
        "format": PATCH_FORMAT,
        "source_sha256": document.source_sha256,
        "policy": {
            "allowed_classes": ["A", "B", "C"],
            "creative_class_d_prohibited": True,
            "character_ids_stable": True,
            "display_list_depths_stable": True,
            "tag_order_stable": True,
            "frame_boundaries_stable": True,
            "timeline_length_stable": True,
            "actionscript_byte_identical": True,
            "audio_byte_identical": True,
        },
        "changes": [],
    }
