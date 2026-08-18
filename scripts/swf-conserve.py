#!/usr/bin/env python3
"""Command-line interface for the SWF conservation patcher."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import tempfile
from typing import Any

from swf_conserve import (
    PATCHER_VERSION,
    SwfConserveError,
    SwfDocument,
    apply_patch_manifest,
    audit_document,
    manifest_template,
    sha256_bytes,
    verify_documents,
)


def _json_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
        + b"\n"
    )


def _write_atomic(path: pathlib.Path, data: bytes, force: bool) -> None:
    path = path.resolve()
    if path.exists() and not force:
        raise SwfConserveError(f"refusing to replace existing file without --force: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.partial.", dir=path.parent)
    temporary = pathlib.Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _load_json(path: pathlib.Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, json.JSONDecodeError) as error:
        raise SwfConserveError(f"cannot read JSON {path}: {error}") from error


def _emit_json(value: Any, output: pathlib.Path | None, force: bool) -> None:
    data = _json_bytes(value)
    if output is None:
        sys.stdout.buffer.write(data)
    else:
        _write_atomic(output, data, force)


def _audit(args: argparse.Namespace) -> int:
    document = SwfDocument.read(args.source)
    before = document.source_sha256
    report = audit_document(document, include_tag_index=args.include_tag_index)
    # Re-read after the audit so "read-only" is verified rather than merely
    # asserted by the CLI.
    after = sha256_bytes(args.source.read_bytes())
    if before != after:
        raise SwfConserveError("source changed while the read-only audit was running")
    report["source"]["sha256_after_audit"] = after
    report["source"]["unchanged_by_audit"] = True
    _emit_json(report, args.output, args.force)
    if args.output:
        summary = report["summary"]
        print(f"Audit:   {args.output.resolve()}")
        print(f"Source:  {before} (unchanged)")
        print(
            "Result:  "
            f"{summary['actionable_findings']} actionable finding(s); "
            f"patch_recommended={str(summary['patch_recommended']).lower()}"
        )
    return 0


def _template(args: argparse.Namespace) -> int:
    document = SwfDocument.read(args.source)
    _emit_json(manifest_template(document), args.output, args.force)
    if args.output:
        print(f"Template: {args.output.resolve()}")
    return 0


def _apply(args: argparse.Namespace) -> int:
    source = args.source.resolve()
    output = args.output.resolve()
    if source == output:
        raise SwfConserveError("output must not be the source SWF")
    if output.exists() and not args.force:
        raise SwfConserveError(f"refusing to replace existing file without --force: {output}")
    manifest_path = args.manifest.resolve()
    manifest = _load_json(manifest_path)
    if not isinstance(manifest, dict):
        raise SwfConserveError("patch manifest root must be an object")
    document = SwfDocument.read(source)
    output_raw, provenance = apply_patch_manifest(
        document,
        manifest,
        manifest_path.parent,
        output,
    )
    provenance_path = (
        args.provenance.resolve()
        if args.provenance
        else output.with_suffix(output.suffix + ".provenance.json")
    )
    if provenance_path == source or provenance_path == output:
        raise SwfConserveError("provenance path must be distinct from source and output")
    if provenance_path.exists() and not args.force:
        raise SwfConserveError(
            f"refusing to replace existing provenance without --force: {provenance_path}"
        )
    _write_atomic(output, output_raw, args.force)
    try:
        _write_atomic(provenance_path, _json_bytes(provenance), args.force)
    except BaseException:
        # The SWF is valid and recoverable if provenance writing fails. Keep it
        # rather than deleting a completed conservation output.
        raise
    print(f"Source:     {document.source_sha256}")
    print(f"Output:     {provenance['output']['sha256']}  {output}")
    print(f"Changes:    {len(provenance['changes'])}")
    print(f"Provenance: {provenance_path}")
    print("Verified:   timeline/scripts/audio/IDs/depths/tag order preserved")
    return 0


def _verify(args: argparse.Namespace) -> int:
    source = SwfDocument.read(args.source)
    patched = SwfDocument.read(args.patched)
    expected_output_sha256 = None
    if args.manifest:
        manifest_path = args.manifest.resolve()
        manifest = _load_json(manifest_path)
        if not isinstance(manifest, dict):
            raise SwfConserveError("patch manifest root must be an object")
        expected, provenance = apply_patch_manifest(
            source,
            manifest,
            manifest_path.parent,
            args.patched,
        )
        report = provenance["verification"]
        expected_output_sha256 = sha256_bytes(expected)
        actual_output_sha256 = patched.source_sha256
        report["expected_output_sha256"] = expected_output_sha256
        report["actual_output_sha256"] = actual_output_sha256
        report["deterministic_output_matches"] = expected == patched.raw
        report["all_invariants_passed"] = (
            report["all_invariants_passed"] and report["deterministic_output_matches"]
        )
    else:
        report = verify_documents(source, patched)
    _emit_json(report, args.output, args.force)
    if args.output:
        print(f"Verify:  {args.output.resolve()}")
    print(f"Result:  all_invariants_passed={str(report['all_invariants_passed']).lower()}")
    if expected_output_sha256:
        print(f"Output:  {expected_output_sha256}")
    return 0 if report["all_invariants_passed"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Audit and explicitly patch SWFs without normalizing untouched tags."
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {PATCHER_VERSION}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    audit = subparsers.add_parser("audit", help="perform a strictly read-only structural audit")
    audit.add_argument("source", type=pathlib.Path)
    audit.add_argument("--output", type=pathlib.Path)
    audit.add_argument(
        "--include-tag-index",
        action="store_true",
        help="include every recursively indexed tag and payload hash",
    )
    audit.add_argument("--force", action="store_true", help="replace an existing report")
    audit.set_defaults(function=_audit)

    template = subparsers.add_parser("template", help="create an empty, source-locked patch manifest")
    template.add_argument("source", type=pathlib.Path)
    template.add_argument("--output", type=pathlib.Path)
    template.add_argument("--force", action="store_true")
    template.set_defaults(function=_template)

    apply = subparsers.add_parser("apply", help="apply a whitelist-only conservation manifest")
    apply.add_argument("source", type=pathlib.Path)
    apply.add_argument("manifest", type=pathlib.Path)
    apply.add_argument("output", type=pathlib.Path)
    apply.add_argument("--provenance", type=pathlib.Path)
    apply.add_argument("--force", action="store_true")
    apply.set_defaults(function=_apply)

    verify = subparsers.add_parser("verify", help="verify source/patched conservation invariants")
    verify.add_argument("source", type=pathlib.Path)
    verify.add_argument("patched", type=pathlib.Path)
    verify.add_argument("--manifest", type=pathlib.Path)
    verify.add_argument("--output", type=pathlib.Path)
    verify.add_argument("--force", action="store_true")
    verify.set_defaults(function=_verify)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.function(args)
    except (OSError, SwfConserveError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
