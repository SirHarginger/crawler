"""Citi Newsroom WordPress-REST connector: single-phase JSON discovery, post parsing,
canonicalization, in-body chrome trimming, and the security / failure-tolerance behaviour the
media-connector milestone requires. Every fixture name/URL is obviously synthetic ("Faketown",
"Synthetic Minister", 2099 dates); none describes anyone real.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gh_citi_news.crawler import API_URL, connector, parse_post
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import (
    CompletenessEvidence,
    CompletenessKind,
    DistributionRestriction,
)
from screening_crawler.pipeline import process_snapshot
from screening_crawler.record_diff import diff_raw_records
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2099, 3, 10, 12, 0, tzinfo=UTC)
FX = Path("tests/fixtures/gh_citi_news")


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
    build = _build(_POSTS)
    return {r.publisher_native_key: r.parsed for r in build.source_records}


# --- pure parsing ---------------------------------------------------------------------------


def test_parse_post_builds_the_native_payload() -> None:
    native = _posts_dict()[
        "https://www.citinewsroom.com/2099/03/synthetic-minister-launches-fund/"
    ]
    assert native["headline"] == "Synthetic Minister launches placeholder development fund"
    assert native["published_at"] == "2099-03-02T09:15:00Z"
    assert native["modified_at"] == "2099-03-02T11:40:00Z"  # edited: modified_gmt != date_gmt
    assert native["source_native_id"] == "900001"
    assert native["authors"] == ["Ama Synthetic"]
    assert native["tags"] == ["Faketown", "Placeholder Fund"]  # post_tag only, not categories
    assert native["language"] == "en"
    assert "GHS5 million placeholder development fund" in native["article_text"]
    assert native["lead_image_url"] == (
        "https://www.citinewsroom.com/wp-content/uploads/2099/03/lead.jpeg"
    )


def test_read_also_and_embed_chrome_is_trimmed_from_the_body() -> None:
    native = _posts_dict()[
        "https://www.citinewsroom.com/2099/03/synthetic-court-adjourns-case/"
    ]
    text = native["article_text"]
    assert "adjourned a synthetic placeholder case" in text  # real prose kept
    assert "Read Also" not in text
    assert "must not leak into the body" not in text  # wp-embedded blockquote card removed
    assert "youtube.com" not in text and "Synthetic clip" not in text  # iframe removed
    # in-body upload image is still harvested even though its markup is stripped from the text
    assert (
        "https://www.citinewsroom.com/wp-content/uploads/2099/03/faketown-court.jpeg"
        in native["image_urls"]
    )


def test_house_byline_is_not_stored_as_an_author() -> None:
    native = _posts_dict()[
        "https://www.citinewsroom.com/2099/03/synthetic-house-byline/"
    ]
    assert "authors" not in native


def test_modified_at_is_absent_when_the_post_was_not_edited() -> None:
    native = _posts_dict()[
        "https://www.citinewsroom.com/2099/03/synthetic-court-adjourns-case/"
    ]
    assert "modified_at" not in native  # modified_gmt == date_gmt in the fixture


def test_a_percent_encoded_slug_is_still_a_valid_article() -> None:
    keys = _posts_dict().keys()
    assert (
        "https://www.citinewsroom.com/2099/03/synthetic-gh%c2%a25m-grant-for-faketown/" in keys
    )


@pytest.mark.parametrize(
    "link",
    [
        "https://www.citinewsroom.com/2099/03/synthetic-thin/",  # body too short
        "https://www.citinewsroom.com/2099/03/synthetic-no-date/",  # no date_gmt
        "https://www.citinewsroom.com/category/business/",  # not a dated article permalink
    ],
)
def test_unusable_posts_are_skipped(link: str) -> None:
    assert link not in _posts_dict()


def test_parse_post_directly_returns_none_for_a_thin_body() -> None:
    assert (
        parse_post(
            {
                "type": "post",
                "date_gmt": "2099-03-03T08:00:00",
                "link": "https://www.citinewsroom.com/2099/03/x/",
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
    kinds = {r.record_kind for r in build.source_records}
    assert kinds == {"NewsArticle"}  # no NewsArticleRef -- single-phase
    assert len(build.source_records) == 4  # 3 skipped (thin, no-date, category)
    assert not build.field_coverage.quarantined


def test_acquisition_plan_is_the_single_rest_endpoint() -> None:
    assert [r.url for r in connector.acquisition_requests()] == [API_URL]


def test_a_duplicate_canonical_url_in_the_response_is_deduped() -> None:
    build = _build((FX / "synthetic_posts_duplicate_link.json").read_bytes())
    assert len(build.source_records) == 1


def _diff_rows(build):
    return [
        {
            "record_type": r.record_kind,
            "source_record_id": r.publisher_native_key,
            "content_hash": r.content_sha256,
        }
        for r in build.source_records
    ]


def test_second_run_incrementality_added_amended_removed_unchanged() -> None:
    """A later run where the REST window has moved on: one post edited (new modified_gmt + body),
    one post rolled off the window, one new post at the top. The release-to-release diff must
    report exactly that -- no duplicate explosion, no false deletions beyond the one real drop."""
    run1 = json.loads(_POSTS)
    prev = _diff_rows(_build(json.dumps(run1).encode()))

    run2 = [p for p in run1 if p["id"] != 900006]  # 900006 (percent-slug post) rolled off
    for p in run2:
        if p["id"] == 900001:  # edited: publisher amended the body and bumped modified_gmt
            p["modified_gmt"] = "2099-03-02T18:05:00"
            p["content"]["rendered"] = p["content"]["rendered"].replace(
                "boost for local enterprise", "major boost for local enterprise and jobs"
            )
    run2.insert(0, {  # a brand-new post at the top of the window
        "id": 900100, "type": "post", "date_gmt": "2099-03-05T06:00:00",
        "modified_gmt": "2099-03-05T06:00:00", "status": "publish",
        "link": "https://www.citinewsroom.com/2099/03/synthetic-new-top-post/",
        "title": {"rendered": "Synthetic new top-of-window post"},
        "content": {"rendered": run1[0]["content"]["rendered"]},
        "_embedded": {"author": [{"name": "Ama Synthetic"}], "wp:term": []},
    })
    curr = _diff_rows(_build(json.dumps(run2).encode()))

    delta = diff_raw_records(prev, curr)
    added = {k[1] for k in delta.added}
    amended = {k[1] for k in delta.amended}
    removed = {k[1] for k in delta.removed}
    assert added == {"https://www.citinewsroom.com/2099/03/synthetic-new-top-post/"}
    assert amended == {"https://www.citinewsroom.com/2099/03/synthetic-minister-launches-fund/"}
    assert removed == {
        "https://www.citinewsroom.com/2099/03/synthetic-gh%c2%a25m-grant-for-faketown/"
    }
    assert delta.unchanged_count == len(prev) - len(removed) - len(amended)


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
    giant = b"[" + b'{"x":1},' * 400_000 + b'{"x":1}]'
    with pytest.raises(QuarantineRequired):
        _build(giant)


# --- registry -------------------------------------------------------------------------


def test_metadata_is_a_valid_reliable_media_json_source() -> None:
    connector.metadata.validate()
    assert connector.metadata.key == "gh_citi_news"
    assert connector.metadata.category == "news"
    assert connector.metadata.authority_tier == "RELIABLE_MEDIA"
    assert connector.metadata.can_establish_canonical_fact is False
    assert connector.metadata.connector_type == "json"
    assert connector.metadata.change_detection == "content_hash"
