"""What the crawler keeps on disk, and what it removes (`screening-crawler prune`).

Releases. Each source's current release is the one its pointer names
(`<output>/.pointers/<source>.json`): the next run diffs against it and the importer imports
it. A release is removed only once it is superseded: every source it carries has a pointer to a
newer release, published at least an hour ago (the importer, running beside the crawler, may
still be reading the older one). So the current release always stays, a release whose import failed stays until a
newer one replaces it, and a release just published whose pointer is not written yet (the
importer may be running beside the crawler) is never touched: it is newer, not superseded.
Staging folders (`.<id>.staging`) are never touched.

Downloaded originals (`<work>/capture_store`, content-addressed). Kept: every original a kept
release names (its artifacts, and the media images its records point at, which the next
release copies from here), and any original newer than the retention period, as the record of
what a publisher served. The rest is removed.

A dry run by default: nothing is removed without `apply`.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .release_reader import ReleaseReadError, read_manifest, read_role_rows

DEFAULT_KEEP_ORIGINALS_DAYS = 90
GRACE = timedelta(hours=1)


@dataclass
class PruneResult:
    releases_kept: list[str] = field(default_factory=list)
    releases_removed: list[str] = field(default_factory=list)
    release_bytes_removed: int = 0
    originals_kept: int = 0
    originals_removed: int = 0
    original_bytes_removed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "releases_kept": len(self.releases_kept),
            "releases_removed": self.releases_removed,
            "release_bytes_removed": self.release_bytes_removed,
            "originals_kept": self.originals_kept,
            "originals_removed": self.originals_removed,
            "original_bytes_removed": self.original_bytes_removed,
        }


def _generated_at(manifest: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(str(manifest["generated_at"]).replace("Z", "+00:00"))


def _published(output: Path) -> Iterator[tuple[Path, dict[str, Any]]]:
    for path in sorted(output.glob("release-*")):
        if not path.is_dir():
            continue
        try:
            manifest = read_manifest(path)
        except (OSError, ValueError, ReleaseReadError):
            continue  # unreadable: left for a person, never removed on a guess
        if manifest.get("status") == "PUBLISHED":
            yield path, manifest


def _current(output: Path) -> dict[str, str]:
    """source -> the release its pointer names."""
    current: dict[str, str] = {}
    for pointer in (output / ".pointers").glob("*.json"):
        try:
            current[pointer.stem] = json.loads(pointer.read_text(encoding="utf-8"))["release_id"]
        except (OSError, ValueError, KeyError):
            continue
    return current


def _size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def superseded_releases(output: Path, now: datetime) -> tuple[list[Path], list[Path]]:
    """(kept, superseded) published releases under `output`."""
    releases = list(_published(output))
    current = _current(output)
    published_at = {path.name: _generated_at(manifest) for path, manifest in releases}
    kept: list[Path] = []
    superseded: list[Path] = []
    for path, manifest in releases:
        sources = [str(entry.get("key")) for entry in manifest.get("datasets", [])]
        newer = [
            current.get(source) in published_at
            and current[source] != path.name
            and published_at[current[source]] > published_at[path.name]
            and published_at[current[source]] <= now - GRACE
            for source in sources
        ]
        (superseded if sources and all(newer) else kept).append(path)
    return kept, superseded


def _named_originals(release: Path) -> set[str]:
    """Storage keys of the originals a release names: its artifacts and its media images."""
    manifest = read_manifest(release)
    keys: set[str] = set()
    for row in read_role_rows(release, manifest, "artifacts"):
        key = (row.get("request_metadata") or {}).get("storage_key")
        if isinstance(key, str):
            keys.add(key)
    for row in read_role_rows(release, manifest, "raw_records"):
        key = (row.get("payload") or {}).get("image_storage_key")
        if isinstance(key, str):
            keys.add(key)
    return keys


def prune(work: Path, output: Path, *, keep_originals_days: int = DEFAULT_KEEP_ORIGINALS_DAYS,
          apply: bool = False, now: float | None = None) -> PruneResult:
    result = PruneResult()
    clock = now if now is not None else time.time()
    kept, superseded = superseded_releases(output, datetime.fromtimestamp(clock, UTC))
    result.releases_kept = [path.name for path in kept]
    for path in superseded:
        result.releases_removed.append(path.name)
        result.release_bytes_removed += _size(path)
        if apply:
            shutil.rmtree(path)

    store = work / "capture_store" / "sha256"
    if not store.is_dir():
        return result
    named: set[str] = set()
    for path in kept:
        named |= _named_originals(path)
    cutoff = clock - keep_originals_days * 86400
    for blob in store.glob("*/*"):
        if not blob.is_file():
            continue
        key = f"sha256/{blob.parent.name}/{blob.name}"
        stat = blob.stat()
        if key in named or stat.st_mtime >= cutoff:
            result.originals_kept += 1
            continue
        result.originals_removed += 1
        result.original_bytes_removed += stat.st_size
        if apply:
            blob.unlink()
    return result
