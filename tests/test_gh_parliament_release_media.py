"""End-to-end: a member_portrait record's bytes actually land in the published release bundle
under `media/<storage_key>`, declared with role `media_blobs`, and validate cleanly -- not just
that the in-memory ParsedRecord looks right (covered separately in
test_gh_parliament_enrichment.py).
"""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FIXED_TIME
from test_gh_parliament_enrichment import _build_with_enrichment_and_store

from datasets.gh_parliament.crawler import connector
from screening_crawler.release import ReleaseBuilder, ReleaseInput, ReleaseVersions
from screening_crawler.validation import validate_release_bundle

_TEST_REVISION = "0123456789abcdef0123456789abcdef01234567"


def _builder() -> ReleaseBuilder:
    return ReleaseBuilder(
        Path("schemas"),
        ReleaseVersions(
            release_schema_version="2.0", crawler_version="test-v1", crawler_revision=_TEST_REVISION
        ),
    )


def test_portrait_bytes_are_copied_into_the_release_as_a_media_blob(tmp_path: Path) -> None:
    build, store = _build_with_enrichment_and_store()
    release_input = ReleaseInput(
        datasets=(connector.metadata,),
        snapshots=(build.snapshot,),
        source_records=build.source_records,
        field_coverages={connector.metadata.key: build.field_coverage},
        media_store=store,
    )
    release = _builder().build(release_input, output_root=tmp_path, generated_at=FIXED_TIME)
    validate_release_bundle(release, Path("schemas"))

    manifest = json.loads((release / "manifest.json").read_text())
    media_entries = [item for item in manifest["files"] if item["role"] == "media_blobs"]
    assert len(media_entries) == 1
    entry = media_entries[0]
    assert entry["media_type"] == "image/jpeg"
    assert entry["path"].startswith("media/sha256/")

    on_disk = release / entry["path"]
    assert on_disk.is_file()
    assert on_disk.stat().st_size == entry["size_bytes"]

    portrait_record = next(r for r in build.source_records if r.record_kind == "member_portrait")
    assert entry["sha256"] == portrait_record.parsed["image_sha256"]


def test_a_release_with_no_portraits_has_no_media_blobs(tmp_path: Path) -> None:
    from test_gh_parliament import _build as _roster_only_build

    build = _roster_only_build()
    release_input = ReleaseInput(
        datasets=(connector.metadata,),
        snapshots=(build.snapshot,),
        source_records=build.source_records,
        field_coverages={connector.metadata.key: build.field_coverage},
    )
    release = _builder().build(release_input, output_root=tmp_path, generated_at=FIXED_TIME)
    validate_release_bundle(release, Path("schemas"))
    manifest = json.loads((release / "manifest.json").read_text())
    assert not [item for item in manifest["files"] if item["role"] == "media_blobs"]
    assert not (release / "media").exists()
