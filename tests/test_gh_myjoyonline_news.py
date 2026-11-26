"""MyJoyOnline RSS connector: discovery, canonicalization, content normalization, and the
security/failure-tolerance behavior the media-connector milestone requires. Every synthetic
name/URL below is obviously fake -- `example-synthetic-wire.test` is not a real publisher and
none of the synthetic people/institutions describe anyone real.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gh_myjoyonline_news.crawler import connector
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import DuplicateRecordKey, QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)
FIXTURE_PATH = Path("tests/fixtures/gh_myjoyonline_news/synthetic.xml")


def _snapshot_from(body: bytes):
    store = MemoryBlobStore()
    artifact = Acquirer(
        store,
        crawler_version="test-v1",
        parser_version=connector.parser.version,
        runtime_version="test-runtime",
    ).capture_response(
        source_key=connector.metadata.key,
        response=FetchResponse(
            request_url="fixture://gh_myjoyonline_news/feed",
            status=200,
            headers={"content-type": "application/rss+xml"},
            body=body,
        ),
        retrieved_at=FIXED_TIME,
        restriction=DistributionRestriction.PUBLIC,
    )
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=1)
    assembler.add(artifact)
    snapshot = assembler.finalize(CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"fixture": True}))
    return store, snapshot


@pytest.fixture
def myjoy_build():
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_valid_items_are_extracted_and_malformed_item_is_skipped_not_quarantined(myjoy_build) -> None:
    """Fixture has 3 <item>s; the third deliberately has no pubDate. A single malformed item
    must be skipped, never sink the other two valid articles in the same feed fetch."""
    assert len(myjoy_build.source_records) == 2
    assert {r.record_kind for r in myjoy_build.source_records} == {"NewsArticle"}


def test_field_coverage_has_no_quarantine_findings(myjoy_build) -> None:
    assert myjoy_build.field_coverage.quarantined is False


def test_article_text_strips_script_content_and_preserves_paragraph_boundaries(myjoy_build) -> None:
    record = next(
        r for r in myjoy_build.source_records if "court-dismisses-fixture-appeal" in r.publisher_native_key
    )
    text = record.parsed["article_text"]
    assert "console.log" not in text
    assert "this must never appear" not in text
    paragraphs = text.split("\n\n")
    assert len(paragraphs) == 3
    assert paragraphs[0].startswith("A synthetic fixture court")
    assert "Fixture Person One and Fixture Person Two" in paragraphs[2]


def test_canonical_url_strips_tracking_params_but_discovered_url_keeps_them(myjoy_build) -> None:
    record = next(
        r for r in myjoy_build.source_records if "court-dismisses-fixture-appeal" in r.publisher_native_key
    )
    assert "utm_source" not in record.parsed["canonical_url"]
    assert "utm_medium" not in record.parsed["canonical_url"]
    assert record.parsed["canonical_url"] == record.publisher_native_key
    assert "utm_source=newsletter" in record.parsed["discovered_url"]


def test_authors_tags_and_image_metadata_are_captured_only_when_the_feed_provides_them(myjoy_build) -> None:
    with_image = next(
        r for r in myjoy_build.source_records if "court-dismisses-fixture-appeal" in r.publisher_native_key
    )
    assert with_image.parsed["authors"] == ["Synthetic Reporter"]
    assert with_image.parsed["tags"] == ["Synthetic National", "Synthetic Fixture Case"]
    assert with_image.parsed["lead_image_url"].endswith("synthetic-image.png")
    assert with_image.parsed["image_urls"] == [with_image.parsed["lead_image_url"]]

    without_image = next(
        r for r in myjoy_build.source_records if "ministry-announces-fixture-policy" in r.publisher_native_key
    )
    assert "lead_image_url" not in without_image.parsed
    assert "image_urls" not in without_image.parsed


def test_published_at_is_parsed_to_utc_iso8601_with_exact_precision(myjoy_build) -> None:
    record = next(
        r for r in myjoy_build.source_records if "court-dismisses-fixture-appeal" in r.publisher_native_key
    )
    assert record.parsed["published_at"] == "2026-09-01T11:57:21Z"
    assert record.asserted_valid_from == "2026-09-01T11:57:21Z"
    assert record.precision == "exact"


def test_regeneration_is_deterministic(myjoy_build) -> None:
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    second = process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)
    first_hashes = sorted(r.content_sha256 for r in myjoy_build.source_records)
    second_hashes = sorted(r.content_sha256 for r in second.source_records)
    assert first_hashes == second_hashes


def test_feed_with_zero_items_quarantines() -> None:
    body = FIXTURE_PATH.read_bytes()
    empty = body[: body.index(b"<item>")] + b"</channel></rss>"
    store, snapshot = _snapshot_from(empty)
    with pytest.raises(QuarantineRequired, match="zero"):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_malformed_xml_quarantines() -> None:
    store, snapshot = _snapshot_from(b"<rss><channel><item><title>broken")
    with pytest.raises(QuarantineRequired, match="not well-formed"):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_feed_declaring_a_doctype_is_rejected_before_parsing() -> None:
    """XML entity-expansion ("billion laughs") hardening: a feed asserting its own DOCTYPE is
    refused outright, never handed to the XML parser at all."""
    hostile = (
        b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "y">]>'
        b"<rss><channel><item><title>x</title></item></channel></rss>"
    )
    store, snapshot = _snapshot_from(hostile)
    with pytest.raises(QuarantineRequired, match="DOCTYPE"):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_duplicate_canonical_url_across_items_is_rejected() -> None:
    body = FIXTURE_PATH.read_text().replace(
        "https://example-synthetic-wire.test/synthetic-ministry-announces-fixture-policy/",
        "https://example-synthetic-wire.test/synthetic-testville-court-dismisses-fixture-appeal/",
    )
    store, snapshot = _snapshot_from(body.encode("utf-8"))
    with pytest.raises(DuplicateRecordKey):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_dataset_key_matches_directory() -> None:
    assert connector.metadata.key == "gh_myjoyonline_news"


def test_authority_tier_is_reliable_media_not_authoritative() -> None:
    """RELIABLE_MEDIA per docs/source-registry.md's trust model: this source can support a
    screening-engine claim, never independently establish a canonical PEP/sanctions fact."""
    assert connector.metadata.authority_tier == "RELIABLE_MEDIA"
    assert connector.metadata.can_establish_canonical_fact is False
