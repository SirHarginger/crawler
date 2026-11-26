"""Official Parliament roster parsing tests use synthetic HTML with the real page shape."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from datasets.gh_parliament.crawler import DECLARED_PAGE_COUNT, MEMBERS_URL, connector
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)


def _card(member_id: int) -> str:
    return f"""
      <a class="col-10" href="members?mp={member_id}">
        <div><h5> Synthetic Member {member_id} </h5></div>
        <p>Synthetic Constituency {member_id}<br>National Democratic Congress </p>
      </a>
    """


def _build(*, cards_per_page: int = 30):
    store = MemoryBlobStore()
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=DECLARED_PAGE_COUNT)
    for page in range(1, DECLARED_PAGE_COUNT + 1):
        start = (page - 1) * cards_per_page
        body = ("<html><body>" + "".join(
            _card(94000 + start + offset) for offset in range(cards_per_page)
        ) + "</body></html>").encode()
        artifact = Acquirer(
            store,
            crawler_version="test-v1",
            parser_version=connector.parser.version,
            runtime_version="test-runtime",
        ).capture_response(
            source_key=connector.metadata.key,
            response=FetchResponse(
                request_url=MEMBERS_URL if page == 1 else f"{MEMBERS_URL}?page={page}",
                status=200,
                headers={"content-type": "text/html; charset=UTF-8"},
                body=body,
            ),
            retrieved_at=FIXED_TIME,
            restriction=DistributionRestriction.PUBLIC,
        )
        assembler.add(artifact)
    snapshot = assembler.finalize(
        CompletenessEvidence(
            CompletenessKind.DECLARED_PAGES_FETCHED,
            {"expected_parts": DECLARED_PAGE_COUNT, "received_parts": DECLARED_PAGE_COUNT},
        )
    )
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_metadata_points_to_verified_official_roster() -> None:
    assert connector.metadata.base_url == MEMBERS_URL
    assert connector.metadata.official is True
    assert connector.metadata.authority_tier == "AUTHORITATIVE"
    assert connector.metadata.connector_type == "html"


def test_acquisition_plan_declares_every_roster_page() -> None:
    requests = connector.acquisition_requests()
    assert len(requests) == 7
    assert requests[0].url == MEMBERS_URL
    assert requests[-1].url == f"{MEMBERS_URL}?page=7"


def test_parser_emits_source_facts_without_pep_interpretation() -> None:
    [record, *_] = _build().source_records
    assert record.record_kind == "occupancy"
    assert record.publisher_native_key.startswith("parliament-9-member-")
    assert record.parsed == {
        "member_id": record.publisher_native_key.rsplit("-", maxsplit=1)[-1],
        "published_name": "Synthetic Member 94000",
        "constituency": "Synthetic Constituency 94000",
        "party": "National Democratic Congress",
        "profile_url": f"{MEMBERS_URL}?mp=94000",
        "roster_kind": "current_members",
        "parliament_term": "9",
    }
    assert "pep_status" not in record.parsed
    assert "position_native_key" not in record.parsed


def test_complete_roster_build_is_deterministic() -> None:
    first = _build()
    second = _build()
    assert len(first.source_records) == 210
    assert [record.content_sha256 for record in first.source_records] == [
        record.content_sha256 for record in second.source_records
    ]


def test_suspiciously_small_roster_is_quarantined() -> None:
    with pytest.raises(QuarantineRequired, match="official roster yielded only 7 member cards"):
        _build(cards_per_page=1)
