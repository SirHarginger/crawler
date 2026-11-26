"""Ghanaian Times WordPress-REST connector: single-phase JSON discovery, post parsing,
canonicalization, trailing-byline extraction, in-body chrome trimming (GTimeslogo figure,
"TimesNewsPlus" / "Read More" cross-promo), and the security / failure-tolerance behaviour the
media-connector milestone requires. Every fixture name/URL is obviously synthetic ("Faketown",
"Synthetic Minister", 2099 dates); none describes anyone real.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gh_ghanaian_times_news.crawler import API_URL, connector, parse_post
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
FX = Path("tests/fixtures/gh_ghanaian_times_news")
_BASE = "https://ghanaiantimes.com.gh/"


def _snapshot(body: bytes):
    store = MemoryBlobStore()
    acquirer = Acquirer(
        store,
        crawler_version="test-v1",
        parser_version=connector.parser.version,
        runtime_version="test-runtime",
    )
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=1)
    assembler.add(
        acquirer.capture_response(
            source_key=connector.metadata.key,
            response=FetchResponse(
                request_url=API_URL,
                status=200,
                headers={"content-type": "application/json"},
                body=body,
            ),
            retrieved_at=FIXED_TIME,
            restriction=DistributionRestriction.PUBLIC,
        )
    )
    return store, assembler.finalize(
        CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"fixture": True})
    )


def _build(body: bytes):
    store, snapshot = _snapshot(body)
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


_POSTS = (FX / "synthetic_posts.json").read_bytes()


def _posts_dict():
    return {r.publisher_native_key: r.parsed for r in _build(_POSTS).source_records}


# --- pure parsing ---------------------------------------------------------------------------


def test_parse_post_builds_the_native_payload_with_a_trailing_byline() -> None:
    native = _posts_dict()[_BASE + "synthetic-minister-commissions-water-project/"]
    assert native["headline"] == "Synthetic Minister commissions placeholder water project"
    assert native["published_at"] == "2099-03-02T09:15:00Z"
    assert native["modified_at"] == "2099-03-02T09:15:01Z"  # 1-second CMS bump is a real value
    assert native["source_native_id"] == "900001"
    assert native["authors"] == ["Ama Synthetic"]  # from the trailing "By: Ama Synthetic" <p>
    assert native["tags"] == ["Faketown", "Water"]  # post_tag only, not categories
    assert "placeholder water project in Faketown" in native["article_text"]
    assert "By: Ama Synthetic" not in native["article_text"]  # byline paragraph trimmed
    assert native["lead_image_url"] == (
        "https://ghanaiantimes.com.gh/wp-content/uploads/2099/03/water.jpeg"
    )


def test_caps_two_author_byline_and_trailing_gtimeslogo_figure_are_handled() -> None:
    native = _posts_dict()[_BASE + "synthetic-court-adjourns-case/"]
    assert native["authors"] == ["Kwame Synthetic", "Ama Placeholder"]  # "BY X &amp; Y," -> two names, Title-cased
    assert "GTimeslogo" not in native["article_text"]  # trailing logo <figure> removed
    assert "BY KWAME" not in native["article_text"]


def test_teaser_post_keeps_the_lead_and_drops_the_cross_promo_chrome() -> None:
    native = _posts_dict()[_BASE + "synthetic-roads-programme-review/"]
    assert "accelerate work on three stalled contracts" in native["article_text"]
    assert "Read More" not in native["article_text"]
    assert "TimesNewsPlus" not in native["article_text"]
    assert "Follow our WhatsApp Channel" not in native["article_text"]


def test_house_byline_is_not_stored_as_an_author() -> None:
    native = _posts_dict()[_BASE + "synthetic-committee-to-reconvene/"]
    assert "authors" not in native  # "By: TIMES REPORTER" dropped


def test_wire_copy_has_no_byline_and_keeps_its_agency_tag() -> None:
    native = _posts_dict()[_BASE + "synthetic-wire-international-event/"]
    assert "authors" not in native
    assert native["article_text"].rstrip().endswith("-AFP")  # agency attribution kept
    assert "modified_at" not in native  # modified_gmt == date_gmt in the fixture


@pytest.mark.parametrize(
    "slug",
    ["synthetic-thin/", "synthetic-no-date/", "category/sports/"],
)
def test_unusable_posts_are_skipped(slug: str) -> None:
    assert _BASE + slug not in _posts_dict()


def test_parse_post_directly_returns_none_for_a_thin_body() -> None:
    assert (
        parse_post(
            {
                "type": "post",
                "date_gmt": "2099-03-03T08:00:00",
                "link": "https://ghanaiantimes.com.gh/x/",
                "title": {"rendered": "X"},
                "content": {"rendered": "<p>short</p>"},
            },
            request_url="u",
        )
        is None
    )


# --- single-phase acquisition -------------------------------------------------------------


def test_first_run_emits_full_articles_with_no_ref_bootstrap() -> None:
    build = _build(_POSTS)
    assert {r.record_kind for r in build.source_records} == {"NewsArticle"}
    assert len(build.source_records) == 5  # 3 skipped (thin, no-date, category)
    assert not build.field_coverage.quarantined


def test_acquisition_plan_is_the_single_rest_endpoint() -> None:
    assert [r.url for r in connector.acquisition_requests()] == [API_URL]


def test_a_duplicate_canonical_url_in_the_response_is_deduped() -> None:
    build = _build((FX / "synthetic_posts_duplicate_link.json").read_bytes())
    assert len(build.source_records) == 1


# --- failure tolerance ------------------------------------------------------------------


def test_empty_posts_array_quarantines() -> None:
    with pytest.raises(QuarantineRequired):
        _build((FX / "synthetic_posts_empty.json").read_bytes())


def test_a_non_json_body_quarantines() -> None:
    with pytest.raises(QuarantineRequired):
        _build(b"<html>not json</html>")


def test_a_json_object_that_is_not_an_array_quarantines() -> None:
    with pytest.raises(QuarantineRequired):
        _build(b'{"code":"rest_no_route","message":"No route was found"}')


def test_an_oversized_response_is_refused() -> None:
    giant = b"[" + b'{"x":1},' * 520_000 + b'{"x":1}]'
    with pytest.raises(QuarantineRequired):
        _build(giant)


# --- registry -------------------------------------------------------------------------


def test_metadata_is_a_valid_reliable_media_json_source() -> None:
    connector.metadata.validate()
    assert connector.metadata.key == "gh_ghanaian_times_news"
    assert connector.metadata.category == "news"
    assert connector.metadata.authority_tier == "RELIABLE_MEDIA"
    assert connector.metadata.can_establish_canonical_fact is False
    assert connector.metadata.connector_type == "json"
    assert connector.metadata.change_detection == "content_hash"
