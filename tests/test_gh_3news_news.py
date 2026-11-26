"""3News RSS + article-page (RSC) connector: feed discovery, RSC-stream body extraction,
canonicalization, robots-path filtering, two-phase acquisition, and the security / failure-
tolerance behaviour the media-connector milestone requires. Every fixture name/URL is
obviously synthetic ("Faketown", "Synthetic Minister", 2099 dates); none describes anyone real.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gh_3news_news.crawler import (
    FEED_URL,
    connector,
    extract_feed_articles,
    parse_article_page,
)
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import (
    CompletenessEvidence,
    CompletenessKind,
    DistributionRestriction,
)
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2099, 3, 10, 12, 0, tzinfo=UTC)
FX = Path("tests/fixtures/gh_3news_news")


def _snapshot(parts: list[tuple[str, bytes, str]]):
    store = MemoryBlobStore()
    acquirer = Acquirer(
        store,
        crawler_version="test-v1",
        parser_version=connector.parser.version,
        runtime_version="test-runtime",
    )
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=len(parts))
    for url, body, ct in parts:
        assembler.add(
            acquirer.capture_response(
                source_key=connector.metadata.key,
                response=FetchResponse(
                    request_url=url, status=200, headers={"content-type": ct}, body=body
                ),
                retrieved_at=FIXED_TIME,
                restriction=DistributionRestriction.PUBLIC,
            )
        )
    kind = (
        CompletenessKind.SINGLE_FILE
        if len(parts) == 1
        else CompletenessKind.DECLARED_PAGES_FETCHED
    )
    return store, assembler.finalize(CompletenessEvidence(kind, {"fixture": True}))


def _build(parts):
    store, snapshot = _snapshot(parts)
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


_FEED = (FEED_URL, (FX / "synthetic_feed.xml").read_bytes(), "application/rss+xml")


def _art(name: str, url: str):
    return (url, (FX / f"{name}.html").read_bytes(), "text/html")


_OK_URL = "https://3news.com/news/synthetic-minister-commissions-office"
_TWO_URL = "https://3news.com/news/synthetic-court-adjourns-case"
_THIN_URL = "https://3news.com/news/synthetic-thin"


# --- pure helpers -----------------------------------------------------------------------------


def test_feed_discovery_extracts_items_and_filters_disallowed_paths() -> None:
    found = extract_feed_articles(_FEED[1])
    urls = [m["canonical_url"] for m in found]
    assert urls == [
        _OK_URL,
        _TWO_URL,
        _THIN_URL,
        "https://3news.com/news/synthetic-no-body",
        "https://3news.com/sports/synthetic-only-in-feed",
    ]
    assert not any("/admin/" in u for u in urls)  # robots-disallowed prefix excluded
    assert found[0]["published_at"] == "2099-03-02T09:15:00Z"
    assert found[0]["byline"] == "Ama Synthetic"  # "(Name)" extracted from "email (Name)"
    assert found[1]["byline"] == ""  # generic house byline dropped
    assert found[0]["tags"] == ["News"]
    assert found[0]["lead_image_url"] == "https://media.3news.com/synthetic-office.jpg"
    assert [m["discovery_rank"] for m in found] == [0, 1, 2, 3, 4]


def test_article_page_parse_builds_the_native_payload_from_the_rsc_stream() -> None:
    feed_meta = {m["canonical_url"]: m for m in extract_feed_articles(_FEED[1])}
    native = parse_article_page(
        (FX / "synthetic_article_ok.html").read_text(encoding="utf-8"),
        request_url=_OK_URL,
        feed_meta=feed_meta[_OK_URL],
    )
    assert native is not None
    assert native["canonical_url"] == _OK_URL
    assert native["headline"] == "Synthetic Minister commissions placeholder development office"
    assert native["published_at"] == "2099-03-02T09:15:00Z"
    assert native["modified_at"] == "2099-03-02T11:40:07Z"  # 3News exposes a real modified time
    assert native["authors"] == ["Ama Synthetic"]
    assert native["tags"] == ["News"]
    assert "placeholder development office in Faketown" in native["article_text"]
    assert "nothing here describes a real person" in native["article_text"]  # quote kept
    # the visible "Stay informed" newsletter <p> lives in the plain HTML, NOT the RSC body blob
    assert "Stay informed" not in native["article_text"]
    assert native["lead_image_url"] == "https://media.3news.com/synthetic-office.jpg"


@pytest.mark.parametrize("name,url", [("synthetic_article_thin", _THIN_URL),
                                      ("synthetic_article_no_body",
                                       "https://3news.com/news/synthetic-no-body")])
def test_article_page_parse_returns_none_for_unusable_pages(name: str, url: str) -> None:
    html = (FX / f"{name}.html").read_text(encoding="utf-8")
    assert parse_article_page(html, request_url=url) is None


def test_house_byline_is_not_stored_as_an_author() -> None:
    # synthetic_article_thin's feed <author> is "3News Editorial Team"; even with a padded body
    # it must not be stored. Verify via a body-padded copy of the ok fixture.
    html = (FX / "synthetic_article_ok.html").read_text(encoding="utf-8").replace(
        '"name": "Ama Synthetic"', '"name": "3News Editorial Team"'
    )
    feed_meta = {m["canonical_url"]: dict(m, byline="") for m in extract_feed_articles(_FEED[1])}
    native = parse_article_page(html, request_url=_OK_URL, feed_meta=feed_meta[_OK_URL])
    assert native is not None
    assert "authors" not in native


# --- two-phase acquisition ------------------------------------------------------------------


def test_bootstrap_run_feed_only_emits_refs_not_articles() -> None:
    build = _build([_FEED])
    assert {r.record_kind for r in build.source_records} == {"NewsArticleRef"}
    assert len(build.source_records) == 5
    assert not build.field_coverage.quarantined


def test_enriched_run_emits_full_articles_and_refs_for_the_rest() -> None:
    build = _build([
        _FEED,
        _art("synthetic_article_ok", _OK_URL),
        _art("synthetic_article_two", _TWO_URL),
        _art("synthetic_article_thin", _THIN_URL),
    ])
    articles = {r.publisher_native_key for r in build.source_records if r.record_kind == "NewsArticle"}
    refs = {r.publisher_native_key for r in build.source_records if r.record_kind == "NewsArticleRef"}
    assert articles == {_OK_URL, _TWO_URL}  # thin one parses to None -> stays a ref
    assert "https://3news.com/sports/synthetic-only-in-feed" in refs
    assert not (articles & refs)


def test_a_target_not_in_this_runs_feed_is_dropped() -> None:
    stale_url = "https://3news.com/news/no-longer-in-the-feed"
    stale_html = (FX / "synthetic_article_ok.html").read_bytes().replace(
        b"synthetic-minister-commissions-office", b"no-longer-in-the-feed"
    )
    build = _build([_FEED, (stale_url, stale_html, "text/html")])
    assert not any(r.record_kind == "NewsArticle" for r in build.source_records)


# --- failure tolerance --------------------------------------------------------------------


def test_snapshot_without_a_feed_artifact_quarantines() -> None:
    with pytest.raises(QuarantineRequired):
        _build([_art("synthetic_article_ok", _OK_URL)])


def test_feed_with_zero_items_quarantines() -> None:
    with pytest.raises(QuarantineRequired):
        _build([(FEED_URL, (FX / "synthetic_feed_empty.xml").read_bytes(), "application/rss+xml")])


def test_feed_declaring_a_doctype_is_refused_before_parsing() -> None:
    hostile = b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "y">]><rss><channel></channel></rss>'
    with pytest.raises(QuarantineRequired):
        _build([(FEED_URL, hostile, "application/rss+xml")])


def test_oversized_article_document_is_refused() -> None:
    giant = b"<html><body>" + b"x" * 6_000_000 + b"</body></html>"
    with pytest.raises(QuarantineRequired):
        _build([_FEED, ("https://3news.com/news/x", giant, "text/html")])


# --- registry -------------------------------------------------------------------------


def test_metadata_is_a_valid_reliable_media_source() -> None:
    connector.metadata.validate()
    assert connector.metadata.key == "gh_3news_news"
    assert connector.metadata.category == "news"
    assert connector.metadata.authority_tier == "RELIABLE_MEDIA"
    assert connector.metadata.can_establish_canonical_fact is False
    assert connector.metadata.connector_type == "rss"
    assert connector.metadata.change_detection == "content_hash"


def test_acquisition_plan_is_feed_only_until_a_prior_release_exists(tmp_path: Path) -> None:
    connector.article_targets = ()
    assert [r.url for r in connector.acquisition_requests()] == [FEED_URL]
    connector.prepare_for_run(output_root=tmp_path)
    assert connector.article_targets == ()
