"""Graphic Online RSS + article-page connector: feed discovery, article parsing,
canonicalization, robots-path filtering, two-phase acquisition, and the security/
failure-tolerance behaviour the media-connector milestone requires. Every fixture name/URL is
obviously synthetic ("Faketown", "Synthetic Minister", 2099 dates); none describes anyone real.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gh_graphic_news.crawler import (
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
FX = Path("tests/fixtures/gh_graphic_news")


def _snapshot(parts: list[tuple[str, bytes, str]]):
    """parts = [(request_url, body, content_type), ...] -> (store, COMPLETE snapshot)."""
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


# --- pure helpers -----------------------------------------------------------------------------


def test_feed_discovery_extracts_items_and_filters_disallowed_paths() -> None:
    found = extract_feed_articles((FX / "synthetic_feed.xml").read_bytes())
    urls = [m["canonical_url"] for m in found]
    assert urls == [
        "https://www.graphic.com.gh/business/business-news/synthetic-minister-launches-fund.html",
        "https://www.graphic.com.gh/news/politics/synthetic-court-adjourns-case.html",
        "https://www.graphic.com.gh/news/general/synthetic-thin.html",
        "https://www.graphic.com.gh/news/politics/synthetic-no-body.html",
        "https://www.graphic.com.gh/news/politics/synthetic-only-in-feed.html",
    ]
    # the /archive/ link is robots-disallowed and must not appear
    assert not any("/archive/" in u for u in urls)
    assert found[0]["published_at"] == "2099-03-04T09:15:00Z"
    assert found[0]["tags"] == ["Business News"]
    assert [m["discovery_rank"] for m in found] == [0, 1, 2, 3, 4]


def test_article_page_parse_builds_the_native_payload() -> None:
    feed_meta = {m["canonical_url"]: m for m in extract_feed_articles(_FEED[1])}
    url = "https://www.graphic.com.gh/business/business-news/synthetic-minister-launches-fund.html"
    native = parse_article_page(
        (FX / "synthetic_article_ok.html").read_text(encoding="utf-8"),
        request_url=url,
        feed_meta=feed_meta[url],
    )
    assert native is not None
    assert native["canonical_url"] == url
    assert native["headline"] == "Synthetic Minister launches placeholder development fund"
    assert native["published_at"] == "2099-03-04T09:15:00Z"
    assert native["authors"] == ["Ama Synthetic"]
    assert native["tags"] == ["Business News"]
    assert "GHS10 million placeholder development fund" in native["article_text"]
    assert "Synthetic caption" not in native["article_text"]  # figcaption dropped
    assert "var track" not in native["article_text"]  # inline script dropped
    assert native["lead_image_url"].startswith("https://www.graphic.com.gh/")
    assert "modified_at" not in native  # Graphic exposes none


@pytest.mark.parametrize("name", ["synthetic_article_thin", "synthetic_article_no_body"])
def test_article_page_parse_returns_none_for_unusable_pages(name: str) -> None:
    html = (FX / f"{name}.html").read_text(encoding="utf-8")
    assert parse_article_page(html, request_url="https://www.graphic.com.gh/x/y.html") is None


def test_house_byline_is_not_stored_as_an_author() -> None:
    # synthetic_article_thin has itemprop=author "GraphicOnline"; even if the body were long
    # enough, that byline is dropped. Verify via a body-padded copy.
    html = (FX / "synthetic_article_ok.html").read_text(encoding="utf-8").replace(
        "Ama Synthetic", "GraphicOnline"
    )
    native = parse_article_page(
        html,
        request_url=(
            "https://www.graphic.com.gh/business/business-news/synthetic-minister-launches-fund.html"
        ),
    )
    assert native is not None
    assert "authors" not in native


# --- two-phase acquisition ------------------------------------------------------------------


def test_bootstrap_run_feed_only_emits_refs_not_articles() -> None:
    build = _build([_FEED])
    assert {r.record_kind for r in build.source_records} == {"NewsArticleRef"}
    assert len(build.source_records) == 5
    assert not build.field_coverage.quarantined


def test_enriched_run_emits_full_articles_and_refs_for_the_rest() -> None:
    build = _build(
        [
            _FEED,
            _art(
                "synthetic_article_ok",
                "https://www.graphic.com.gh/business/business-news/synthetic-minister-launches-fund.html",
            ),
            _art(
                "synthetic_article_two",
                "https://www.graphic.com.gh/news/politics/synthetic-court-adjourns-case.html",
            ),
            _art("synthetic_article_thin", "https://www.graphic.com.gh/news/general/synthetic-thin.html"),
        ]
    )
    articles = {r.publisher_native_key for r in build.source_records if r.record_kind == "NewsArticle"}
    refs = {r.publisher_native_key for r in build.source_records if r.record_kind == "NewsArticleRef"}
    assert articles == {
        "https://www.graphic.com.gh/business/business-news/synthetic-minister-launches-fund.html",
        "https://www.graphic.com.gh/news/politics/synthetic-court-adjourns-case.html",
    }
    assert "https://www.graphic.com.gh/news/politics/synthetic-only-in-feed.html" in refs
    assert not (articles & refs)  # a URL that became an article is not also a ref


def test_a_target_not_in_this_runs_feed_is_dropped() -> None:
    """Defensive cross-check: a stale target URL whose article page is no longer listed in the
    current feed must not be published as an article."""
    stale_url = "https://www.graphic.com.gh/news/politics/no-longer-in-the-feed.html"
    stale_html = (
        (FX / "synthetic_article_ok.html")
        .read_bytes()
        .replace(b"synthetic-minister-launches-fund", b"no-longer-in-the-feed")
        .replace(b"business/business-news", b"news/politics")
    )
    build = _build([_FEED, (stale_url, stale_html, "text/html")])
    assert not any(r.record_kind == "NewsArticle" for r in build.source_records)


# --- failure tolerance --------------------------------------------------------------------


def test_snapshot_without_a_feed_artifact_quarantines() -> None:
    with pytest.raises(QuarantineRequired):
        _build(
            [
                _art(
                    "synthetic_article_ok",
                    "https://www.graphic.com.gh/business/business-news/synthetic-minister-launches-fund.html",
                )
            ]
        )


def test_feed_with_zero_items_quarantines() -> None:
    with pytest.raises(QuarantineRequired):
        _build([(FEED_URL, (FX / "synthetic_feed_empty.xml").read_bytes(), "application/rss+xml")])


def test_feed_declaring_a_doctype_is_refused_before_parsing() -> None:
    hostile = b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "y">]><rss><channel></channel></rss>'
    with pytest.raises(QuarantineRequired):
        _build([(FEED_URL, hostile, "application/rss+xml")])


def test_oversized_article_document_is_refused() -> None:
    giant = b"<html><body>" + b"x" * 5_000_000 + b"</body></html>"
    with pytest.raises(QuarantineRequired):
        _build([_FEED, ("https://www.graphic.com.gh/news/politics/x.html", giant, "text/html")])


def test_metadata_is_a_valid_reliable_media_source() -> None:
    connector.metadata.validate()
    assert connector.metadata.key == "gh_graphic_news"
    assert connector.metadata.category == "news"
    assert connector.metadata.authority_tier == "RELIABLE_MEDIA"
    assert connector.metadata.can_establish_canonical_fact is False
    assert connector.metadata.connector_type == "rss"


def test_acquisition_plan_is_feed_only_until_a_prior_release_exists(tmp_path: Path) -> None:
    connector.article_targets = ()
    assert [r.url for r in connector.acquisition_requests()] == [FEED_URL]
    connector.prepare_for_run(output_root=tmp_path)
    assert connector.article_targets == ()
