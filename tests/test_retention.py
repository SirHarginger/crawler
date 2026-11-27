"""`screening-crawler prune` (retention.py): a superseded release goes, the current release and
anything it names stay, and nothing is removed without --apply."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

from screening_crawler.retention import prune

DAY = 86400


def _release(output: Path, release_id: str, generated_at: str, sources: list[str], *,
             artifacts: tuple[str, ...] = (), images: tuple[str, ...] = (),
             status: str = "PUBLISHED") -> None:
    root = output / release_id
    root.mkdir(parents=True)
    (root / "artifacts.ndjson").write_text(
        "".join(json.dumps({"request_metadata": {"storage_key": key}}) + "\n" for key in artifacts))
    (root / "raw_records.ndjson").write_text(
        "".join(json.dumps({"payload": {"image_storage_key": key}}) + "\n" for key in images))
    (root / "manifest.json").write_text(json.dumps({
        "status": status, "generated_at": generated_at, "release_id": release_id,
        "datasets": [{"key": source} for source in sources],
        "files": [{"path": "artifacts.ndjson", "role": "artifacts"},
                  {"path": "raw_records.ndjson", "role": "raw_records"}],
    }))


def _point(output: Path, source: str, release_id: str) -> None:
    (output / ".pointers").mkdir(exist_ok=True)
    (output / ".pointers" / f"{source}.json").write_text(json.dumps({"release_id": release_id}))


def _blob(work: Path, digest: str, age_days: float) -> str:
    path = work / "capture_store" / "sha256" / digest[:2] / digest
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 10)
    when = time.time() - age_days * DAY
    os.utime(path, (when, when))
    return f"sha256/{digest[:2]}/{digest}"


def test_only_superseded_releases_and_old_unnamed_originals_go(tmp_path: Path) -> None:
    work, output = tmp_path / "work", tmp_path / "releases"
    old_original = _blob(work, "aa" + "0" * 62, age_days=200)
    current_original = _blob(work, "bb" + "0" * 62, age_days=200)
    image = _blob(work, "cc" + "0" * 62, age_days=200)
    recent = _blob(work, "dd" + "0" * 62, age_days=5)

    _release(output, "release-old", "2026-11-01T00:00:00Z", ["eu_fsf"], artifacts=(old_original,))
    _release(output, "release-current", "2026-11-20T00:00:00Z", ["eu_fsf"],
             artifacts=(current_original,), images=(image,))
    _point(output, "eu_fsf", "release-current")
    # Published after the pointer was last written (the importer runs beside the crawler):
    # newer, not superseded.
    _release(output, "release-just-published", "2026-11-21T00:00:00Z", ["eu_fsf"])
    # A release with two sources goes only when both have moved on.
    _release(output, "release-shared", "2026-11-02T00:00:00Z", ["eu_fsf", "gb_ofsi"])
    _release(output, "release-ofsi", "2026-11-01T00:00:00Z", ["gb_ofsi"])
    _point(output, "gb_ofsi", "release-ofsi")
    (output / ".release-x.staging").mkdir()

    dry = prune(work, output)
    assert dry.releases_removed == ["release-old"] and (output / "release-old").is_dir()
    assert dry.originals_removed == 1 and (work / "capture_store" / old_original).is_file()

    done = prune(work, output, apply=True)
    assert done.releases_removed == ["release-old"]
    assert sorted(p.name for p in output.iterdir() if p.name.startswith("release-")) == [
        "release-current", "release-just-published", "release-ofsi", "release-shared"]
    assert (output / ".release-x.staging").is_dir()
    store = work / "capture_store"
    assert not (store / old_original).exists()
    # Named by the current release (an artifact, a media image), or recent: kept.
    assert all((store / key).is_file() for key in (current_original, image, recent))


def test_a_release_stays_for_an_hour_after_it_is_replaced(tmp_path: Path) -> None:
    output = tmp_path / "releases"
    _release(output, "release-old", "2026-11-01T00:00:00Z", ["eu_fsf"])
    _release(output, "release-new", "2026-11-20T12:00:00Z", ["eu_fsf"])
    _point(output, "eu_fsf", "release-new")
    half_hour_later = datetime(2026, 11, 20, 12, 30, tzinfo=UTC).timestamp()
    assert prune(tmp_path / "work", output, now=half_hour_later).releases_removed == []
    two_hours_later = datetime(2026, 11, 20, 14, 0, tzinfo=UTC).timestamp()
    assert prune(tmp_path / "work", output, now=two_hours_later).releases_removed == ["release-old"]


def test_a_source_without_a_pointer_keeps_its_releases(tmp_path: Path) -> None:
    output = tmp_path / "releases"
    _release(output, "release-a", "2026-11-01T00:00:00Z", ["gh_judicial"])
    _release(output, "release-b", "2026-11-02T00:00:00Z", ["gh_judicial"])
    assert prune(tmp_path / "work", output, apply=True).releases_removed == []
