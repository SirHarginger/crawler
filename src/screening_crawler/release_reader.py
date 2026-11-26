"""Read back an already-published release bundle -- the read-side counterpart to
`release.ReleaseBuilder` (write-only) and `validation.validate_release_bundle` (checks
structure, does not expose rows to callers). Used by the run engine to diff a new release
against the dataset's previous one, and by the `compare-releases` CLI command to diff any two
release directories a caller names directly. Deliberately narrow: this reads NDJSON rows for a
given manifest role, nothing more -- it is not a second release-parsing implementation, just a
thin iterator over files `release.py` already wrote in a known, schema-fixed shape.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any


class ReleaseReadError(Exception):
    """A release directory could not be read back (missing/unreadable manifest.json)."""


def read_manifest(release_dir: Path) -> dict[str, Any]:
    manifest_path = release_dir / "manifest.json"
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReleaseReadError(f"cannot read manifest at {manifest_path}") from exc
    try:
        data: dict[str, Any] = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ReleaseReadError(f"manifest at {manifest_path} is not valid JSON") from exc
    return data


def read_role_rows(release_dir: Path, manifest: dict[str, Any], role: str) -> Iterator[dict[str, Any]]:
    """Yield every NDJSON row across every file declared under `role` in the manifest, in file
    order (never re-sorted here -- callers needing a deterministic order, e.g. the diff
    engine, do that themselves so this stays a plain, honest passthrough of what's on disk).
    """
    for entry in manifest.get("files", []):
        if entry.get("role") != role:
            continue
        path = release_dir / entry["path"]
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    yield json.loads(line)


def read_raw_records(release_dir: Path) -> Iterator[dict[str, Any]]:
    """Streams `raw_records.ndjson` rows -- never materializes the release as a list. The
    record-diff engine (record_diff.py) only ever needs `record_type`/`source_record_id`/
    `content_hash` per row, so this deliberately stays a thin passthrough rather than a second
    place that decides what a caller "should" need.
    """
    manifest = read_manifest(release_dir)
    yield from read_role_rows(release_dir, manifest, "raw_records")


def dataset_entry(manifest: dict[str, Any], dataset_key: str) -> dict[str, Any] | None:
    for entry in manifest.get("datasets", []):
        if entry.get("key") == dataset_key:
            result: dict[str, Any] = entry
            return result
    return None


def read_release_pointer(output_root: Path, source_key: str) -> Path | None:
    """Resolve `<output_root>/.pointers/<source_key>.json` to the most recently published
    release directory for that source, or None if no release has ever been published (or the
    pointer's release directory has since gone missing). Shared by `run.py` (diffing a new
    release against the previous one) and any connector that wants to read its own dataset's
    last release without duplicating this lookup -- see `datasets/gh_parliament/crawler.py`'s
    two-phase roster-then-enrichment design.
    """
    path = output_root / ".pointers" / f"{source_key}.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    release_dir = output_root / data["release_id"]
    return release_dir if release_dir.is_dir() else None
