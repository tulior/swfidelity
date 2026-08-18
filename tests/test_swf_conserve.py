from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zlib


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import swf_conserve as swf  # noqa: E402


def tag(code: int, payload: bytes = b"", *, extended: bool = False) -> bytes:
    return swf._encode_tag_header(code, len(payload), extended) + payload


def straight_edge(bits: swf.BitWriter, dx: int, dy: int) -> None:
    bits.write_unsigned(1, 1)
    bits.write_unsigned(1, 1)
    count = max(swf._signed_bit_count(dx), swf._signed_bit_count(dy), 2)
    bits.write_unsigned(4, count - 2)
    general = dx != 0 and dy != 0
    bits.write_unsigned(1, int(general))
    if not general:
        bits.write_unsigned(1, int(dx == 0))
    if general or dx != 0:
        bits.write_signed(count, dx)
    if general or dy != 0:
        bits.write_signed(count, dy)


def rectangle_shape(character_id: int = 1) -> bytes:
    payload = bytearray(character_id.to_bytes(2, "little"))
    payload.extend(swf.encode_rect(swf.Rect(0, 200, 0, 100)))
    payload.extend(b"\x01\x00\xff\x00\x00")  # one red solid fill
    payload.extend(b"\x00")  # no line styles
    payload.extend(b"\x10")  # one fill bit, zero line bits
    bits = swf.BitWriter()
    bits.write_unsigned(1, 0)
    bits.write_unsigned(5, 0x05)  # MoveTo + FillStyle1
    bits.write_unsigned(5, 1)
    bits.write_signed(1, 0)
    bits.write_signed(1, 0)
    bits.write_unsigned(1, 1)
    straight_edge(bits, 200, 0)
    straight_edge(bits, 0, 100)
    straight_edge(bits, -200, 0)
    straight_edge(bits, 0, -100)
    bits.write_unsigned(6, 0)
    payload.extend(bits.finish())
    return bytes(payload)


def place_object_2(character_id: int, depth: int, matrix: swf.Matrix) -> bytes:
    return (
        b"\x06"  # HasCharacter + HasMatrix
        + depth.to_bytes(2, "little")
        + character_id.to_bytes(2, "little")
        + swf.encode_matrix(matrix)
    )


def synthetic_swf(signature: str = "FWS", frame_count: int = 1) -> bytes:
    nested_place = tag(26, place_object_2(1, 1, swf.Matrix()))
    sprite_payload = (2).to_bytes(2, "little") + (1).to_bytes(2, "little")
    sprite_payload += nested_place + tag(1) + tag(0)
    root_tags = b"".join(
        (
            tag(9, b"\x10\x20\x30"),
            tag(2, rectangle_shape()),
            tag(39, sprite_payload, extended=True),
            tag(26, place_object_2(2, 1, swf.Matrix(65536, 65536, 0, 0, 20, 40))),
            tag(12, b"\x07\x00"),
            tag(1),
            tag(0),
        )
    )
    body = (
        swf.encode_rect(swf.Rect(0, 11000, 0, 8000))
        + (25 * 256).to_bytes(2, "little")
        + frame_count.to_bytes(2, "little")
        + root_tags
    )
    return swf._compress_swf(signature, 13, body)


class SwfConserveTests(unittest.TestCase):
    def document(self, raw: bytes | None = None) -> swf.SwfDocument:
        return swf.SwfDocument.from_bytes(raw or synthetic_swf(), pathlib.Path("synthetic.swf"))

    def test_reads_all_compressions_and_noop_is_exact(self) -> None:
        for signature in ("FWS", "CWS", "ZWS"):
            with self.subTest(signature=signature):
                document = self.document(synthetic_swf(signature))
                self.assertEqual(document.signature, signature)
                self.assertEqual(document.frame_count, 1)
                self.assertEqual(document.serialize({}), document.raw)

    def test_audit_recurses_and_protects_scripts(self) -> None:
        document = self.document()
        report = swf.audit_document(document, include_tag_index=True)
        self.assertEqual(report["mode"], "read_only")
        self.assertEqual(report["whitelist_audit"]["shapes"]["count"], 1)
        self.assertEqual(report["whitelist_audit"]["sprites"]["count"], 1)
        self.assertEqual(report["protected_content"]["actionscript"]["count"], 1)
        self.assertFalse(report["summary"]["patch_recommended"])
        self.assertTrue(any(item["path"].startswith("root/2/sprite/") for item in report["tag_index"]))

    def test_manifest_patches_only_declared_fields(self) -> None:
        document = self.document()
        background = document.tag_by_path("root/0")
        nested_place = document.tag_by_path("root/2/sprite/0")
        old_matrix = swf._parse_place(nested_place)["matrix"]
        manifest = swf.manifest_template(document)
        manifest["changes"] = [
            {
                "id": "expand-stage",
                "op": "set_frame_size",
                "class": "C",
                "reason": "Synthetic clipping regression fixture.",
                "evidence": {"fixture": True},
                "expected": document.frame_size.to_json(),
                "value": swf.Rect(-20, 11020, -20, 8020).to_json(),
            },
            {
                "id": "background",
                "op": "set_background_color",
                "class": "C",
                "reason": "Synthetic matte regression fixture.",
                "evidence": {"fixture": True},
                "path": background.path,
                "expected_payload_sha256": swf.sha256_bytes(background.payload),
                "expected_rgb": [16, 32, 48],
                "rgb": [1, 2, 3],
            },
            {
                "id": "nested-transform",
                "op": "set_place_matrix",
                "class": "C",
                "reason": "Synthetic recursive-splice regression fixture.",
                "evidence": {"fixture": True},
                "path": nested_place.path,
                "expected_payload_sha256": swf.sha256_bytes(nested_place.payload),
                "expected": old_matrix,
                "value": swf.Matrix(65536, 65536, 0, 0, 1, -1).to_json(),
            },
        ]
        output, provenance = swf.apply_patch_manifest(
            document, manifest, pathlib.Path("."), pathlib.Path("patched.swf")
        )
        patched = swf.SwfDocument.from_bytes(output, pathlib.Path("patched.swf"))
        self.assertEqual(patched.frame_size, swf.Rect(-20, 11020, -20, 8020))
        self.assertEqual(patched.tag_by_path("root/0").payload, b"\x01\x02\x03")
        self.assertEqual(
            swf._parse_place(patched.tag_by_path("root/2/sprite/0"))["matrix"]["values"][
                "translate_x_twips"
            ],
            1,
        )
        self.assertEqual(
            document.tag_by_path("root/4").payload, patched.tag_by_path("root/4").payload
        )
        self.assertTrue(provenance["verification"]["all_invariants_passed"])
        self.assertFalse(provenance["timeline_changed"])
        self.assertFalse(provenance["actionscript_changed"])

    def test_shape_bounds_patch_round_trips(self) -> None:
        document = self.document()
        shape = document.tag_by_path("root/1")
        manifest = swf.manifest_template(document)
        manifest["changes"] = [
            {
                "id": "shape-bounds",
                "op": "set_shape_bounds",
                "class": "A",
                "reason": "Synthetic bounds regression fixture.",
                "evidence": {"fixture": True},
                "character_id": 1,
                "expected_payload_sha256": swf.sha256_bytes(shape.payload),
                "expected": swf.Rect(0, 200, 0, 100).to_json(),
                "value": swf.Rect(-1, 201, -1, 101).to_json(),
            }
        ]
        output, _ = swf.apply_patch_manifest(
            document, manifest, pathlib.Path("."), pathlib.Path("patched.swf")
        )
        patched = swf.SwfDocument.from_bytes(output, pathlib.Path("patched.swf"))
        parsed = swf._parse_shape(patched.tag_by_path("root/1"), patched.version)
        self.assertEqual(parsed["shape_bounds"]["twips"]["x_min"], -1)

    def test_class_d_and_character_id_change_are_rejected(self) -> None:
        document = self.document()
        manifest = swf.manifest_template(document)
        manifest["changes"] = [
            {
                "id": "creative",
                "op": "set_frame_size",
                "class": "D",
                "reason": "Not allowed.",
                "evidence": {"fixture": True},
            }
        ]
        with self.assertRaisesRegex(swf.SwfConserveError, "class D"):
            swf.apply_patch_manifest(
                document, manifest, pathlib.Path("."), pathlib.Path("patched.swf")
            )

        shape = document.tag_by_path("root/1")
        changed_id = (99).to_bytes(2, "little") + shape.payload[2:]
        with tempfile.TemporaryDirectory() as directory:
            asset = pathlib.Path(directory) / "shape.payload"
            asset.write_bytes(changed_id)
            manifest = swf.manifest_template(document)
            manifest["changes"] = [
                {
                    "id": "bad-id",
                    "op": "replace_whitelisted_tag_payload",
                    "class": "A",
                    "reason": "Negative regression fixture.",
                    "evidence": {"fixture": True},
                    "path": shape.path,
                    "expected_payload_sha256": swf.sha256_bytes(shape.payload),
                    "payload_file": asset.name,
                    "payload_sha256": swf.sha256_bytes(changed_id),
                }
            ]
            with self.assertRaisesRegex(swf.SwfConserveError, "Character ID"):
                swf.apply_patch_manifest(
                    document,
                    manifest,
                    pathlib.Path(directory),
                    pathlib.Path("patched.swf"),
                )

    def test_frame_count_mismatch_is_actionable(self) -> None:
        report = swf.audit_document(self.document(synthetic_swf(frame_count=2)))
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("timeline_frame_count_mismatch", codes)
        self.assertTrue(report["summary"]["patch_recommended"])

    def test_lossless_bitmap_is_validated(self) -> None:
        plane = b"\xff\x00\x00\xff"
        bitmap_payload = (
            (3).to_bytes(2, "little")
            + b"\x05"
            + (1).to_bytes(2, "little")
            + (1).to_bytes(2, "little")
            + zlib.compress(plane)
        )
        document = self.document()
        insertion = tag(36, bitmap_payload)
        body = document.body[: document.tag_start] + insertion + document.body[document.tag_start :]
        raw = swf._compress_swf("FWS", document.version, body)
        report = swf.audit_document(self.document(raw))
        bitmap = report["whitelist_audit"]["bitmaps"]["items"][0]
        self.assertTrue(bitmap["decoded_size_matches"])
        self.assertEqual(bitmap["decoded_sha256"], swf.sha256_bytes(plane))

    def test_cli_noop_apply_is_an_exact_copy_with_provenance(self) -> None:
        raw = synthetic_swf()
        with tempfile.TemporaryDirectory() as directory:
            base = pathlib.Path(directory)
            source = base / "source.swf"
            manifest_path = base / "patch.json"
            output = base / "patched.swf"
            source.write_bytes(raw)
            document = swf.SwfDocument.read(source)
            manifest_path.write_text(json.dumps(swf.manifest_template(document)), encoding="utf-8")
            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "scripts" / "swf-conserve.py"),
                    "apply",
                    str(source),
                    str(manifest_path),
                    str(output),
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(output.read_bytes(), raw)
            provenance = json.loads(
                output.with_suffix(".swf.provenance.json").read_text(encoding="utf-8")
            )
            self.assertTrue(provenance["verification"]["all_invariants_passed"])
            self.assertEqual(provenance["changes"], [])


if __name__ == "__main__":
    unittest.main()
