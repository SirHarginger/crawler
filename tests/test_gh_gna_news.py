"""Ghana News Agency HTML connector: front-page discovery, article-page parsing,
canonicalization, content normalization, two-phase acquisition, and the security/
failure-tolerance behavior the media-connector milestone requires. Every name/URL in the
fixtures is obviously synthetic -- "Faketown", "Synthetic Minister", 2099 dates -- and none
describes anyone real.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gh_gna_news.crawler import (
    FRONT_PAGE_URL,
    connector,
    extract_front_page_articles,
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

FIXED_TIME = datetime(2099, 1, 20, 12, 0, tzinfo=UTC)
FX = Path("tests/fixtures/gh_gna_news")


def _snapshot(parts: list[tuple[str, bytes]]):
    """parts = [(request_url, body), ...] -> (store, COMPLETE multi-artifact snapshot)."""
    store = MemoryBlobStore()
    acquirer = Acquirer(
        store,
        crawler_version="test-v1",
        parser_version=connector.parser.version,
        runtime_version="test-runtime",
    )
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=len(parts))
    for url, body in parts:
        assembler.add(
            acquirer.capture_response(
                source_key=connector.metadata.key,
                response=FetchResponse(
                    request_url=url,
                    status=200,
                    headers={"content-type": "text/html"},
                    body=body,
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


# --- pure helpers -----------------------------------------------------------------------------


def test_front_page_discovery_finds_only_dated_article_links_in_order() -> None:
    html = (FX / "synthetic_homepage.html").read_text(encoding="utf-8")
    found = extract_front_page_articles(html)
    urls = [u for u, _ in found]
    assert urls == [
        "https://gna.org.gh/2099/01/synthetic-minister-opens-borehole/",
        "https://gna.org.gh/2099/01/synthetic-parliament-debates-budget/",
        "https://gna.org.gh/2099/01/synthetic-thin/",
        "https://gna.org.gh/2099/01/synthetic-no-ld/",
        "https://gna.org.gh/2099/01/synthetic-only-on-front-page/",
    ]
    # category pages, the About page, an external link and the month archive are NOT articles
    assert all("business" not in u and "example.com" not in u for u in urls)
    assert found[0][1] == "Synthetic Minister opens community borehole at Faketown"


def test_article_page_parse_extracts_the_native_payload() -> None:
    html = (FX / "synthetic_article_ok.html").read_text(encoding="utf-8")
    native = parse_article_page(
        html, request_url="https://gna.org.gh/2099/01/synthetic-minister-opens-borehole/"
    )
    assert native is not None
    assert native["canonical_url"] == (
        "https://gna.org.gh/2099/01/synthetic-minister-opens-borehole/"
    )
    assert native["headline"] == "Synthetic Minister opens community borehole at Faketown"
    assert native["published_at"] == "2099-01-15T09:30:00Z"
    assert native["modified_at"] == "2099-01-15T10:05:00Z"
    assert native["authors"] == ["GNA"]
    assert native["tags"] == ["Headline", "Social"]
    assert native["language"] == "en-US"
    assert "borehole for the people of Faketown" in native["article_text"]
    # figure caption and inline <script> are dropped by content normalization
    assert "Synthetic caption" not in native["article_text"]
    assert "var tracking" not in native["article_text"]
    assert native["lead_image_url"].startswith("https://gna.org.gh/")


@pytest.mark.parametrize("name", ["synthetic_article_thin", "synthetic_article_no_ld"])
def test_article_page_parse_returns_none_for_unusable_pages(name: str) -> None:
    html = (FX / f"{name}.html").read_text(encoding="utf-8")
    assert parse_article_page(html, request_url=f"https://gna.org.gh/2099/01/{name}/") is None


# --- two-phase acquisition --------------------------------------------------------------------


def test_bootstrap_run_front_page_only_emits_refs_not_articles() -> None:
    build = _build([(FRONT_PAGE_URL, (FX / "synthetic_homepage.html").read_bytes())])
    kinds = {r.record_kind for r in build.source_records}
    assert kinds == {"NewsArticleRef"}
    assert len(build.source_records) == 5
    assert not build.field_coverage.quarantined


def test_enriched_run_emits_full_articles_and_refs_for_the_rest() -> None:
    parts = [
        (FRONT_PAGE_URL, (FX / "synthetic_homepage.html").read_bytes()),
        (
            "https://gna.org.gh/2099/01/synthetic-minister-opens-borehole/",
            (FX / "synthetic_article_ok.html").read_bytes(),
        ),
        (
            "https://gna.org.gh/2099/01/synthetic-parliament-debates-budget/",
            (FX / "synthetic_article_two.html").read_bytes(),
        ),
        (
            "https://gna.org.gh/2099/01/synthetic-thin/",
            (FX / "synthetic_article_thin.html").read_bytes(),
        ),
    ]
    build = _build(parts)
    articles = [r for r in build.source_records if r.record_kind == "NewsArticle"]
    refs = [r for r in build.source_records if r.record_kind == "NewsArticleRef"]
    assert {r.publisher_native_key for r in articles} == {
        "https://gna.org.gh/2099/01/synthetic-minister-opens-borehole/",
        "https://gna.org.gh/2099/01/synthetic-parliament-debates-budget/",
    }
    # the thin page produced no article; the two front-page URLs we never fetched stay refs;
    # a URL that became a full article is NOT also emitted as a ref
    ref_keys = {r.publisher_native_key for r in refs}
    assert "https://gna.org.gh/2099/01/synthetic-only-on-front-page/" in ref_keys
    assert "https://gna.org.gh/2099/01/synthetic-minister-opens-borehole/" not in ref_keys


def test_an_article_not_linked_from_this_runs_front_page_is_dropped() -> None:
    """Defensive cross-check: a stale target URL that the current front page no longer links
    must not be published as an article."""
    parts = [
        (FRONT_PAGE_URL, (FX / "synthetic_homepage.html").read_bytes()),
        (
            "https://gna.org.gh/2099/01/synthetic-not-on-front-page-anymore/",
            (FX / "synthetic_article_ok.html").read_bytes().replace(
                b"synthetic-minister-opens-borehole",
                b"synthetic-not-on-front-page-anymore",
            ),
        ),
    ]
    build = _build(parts)
    assert not any(r.record_kind == "NewsArticle" for r in build.source_records)


# --- failure tolerance ----------------------------------------------------------------------


def test_snapshot_without_a_front_page_artifact_quarantines() -> None:
    with pytest.raises(QuarantineRequired):
        _build(
            [
                (
                    "https://gna.org.gh/2099/01/synthetic-minister-opens-borehole/",
                    (FX / "synthetic_article_ok.html").read_bytes(),
                )
            ]
        )


def test_front_page_with_zero_article_links_quarantines_visibly() -> None:
    """A front page that yields no article links at all is a broken selector or a truncated
    fetch -- it must fail visibly, never publish an empty "successful" release."""
    with pytest.raises(QuarantineRequired, match="no article links"):
        _build([(FRONT_PAGE_URL, (FX / "synthetic_homepage_empty.html").read_bytes())])


def test_an_implausibly_large_document_is_refused_before_parsing() -> None:
    giant = b"<html><body>" + b"x" * 5_000_000 + b"</body></html>"
    with pytest.raises(QuarantineRequired):
        _build([(FRONT_PAGE_URL, giant)])


def test_metadata_is_a_valid_reliable_media_source() -> None:
    connector.metadata.validate()
    assert connector.metadata.key == "gh_gna_news"
    assert connector.metadata.category == "news"
    assert connector.metadata.authority_tier == "RELIABLE_MEDIA"
    assert connector.metadata.can_establish_canonical_fact is False
    assert connector.metadata.connector_type == "html"


def test_acquisition_plan_is_front_page_only_until_a_prior_release_exists(tmp_path: Path) -> None:
    connector.article_targets = ()
    assert [r.url for r in connector.acquisition_requests()] == [FRONT_PAGE_URL]
    connector.prepare_for_run(output_root=tmp_path)  # no release on disk
    assert connector.article_targets == ()
