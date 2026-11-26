"""Judiciary of Ghana (judicial.gov.gh) HTML connector -- Chief Justice history table + current
Supreme Court bench parsing, the two-page completeness contract, name normalization, year-range
parsing, and the failure/quarantine behavior a PEP-official connector needs. Every name in the
fixtures is obviously synthetic ("Synthetic Justice Alpha", 1966-2010 ranges) and describes no
one real -- the real judicial.gov.gh data only ever arrives from a live `crawl`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gh_judicial.crawler import (
    CHIEF_JUSTICES_URL,
    SUPREME_COURT_URL,
    connector,
    parse_chief_justice_history,
    parse_supreme_court_bench,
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
FX = Path("tests/fixtures/gh_judicial")


def _snapshot(parts: list[tuple[str, bytes]]):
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
    return store, assembler.finalize(
        CompletenessEvidence(CompletenessKind.DECLARED_PAGES_FETCHED, {"fixture": True})
    )


def _both_pages() -> list[tuple[str, bytes]]:
    return [
        (CHIEF_JUSTICES_URL, (FX / "synthetic_chief_justices.html").read_bytes()),
        (SUPREME_COURT_URL, (FX / "synthetic_supreme_court.html").read_bytes()),
    ]


def _build(parts):
    store, snapshot = _snapshot(parts)
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


# --- pure parsing --------------------------------------------------------------------------------


def test_history_table_parse_skips_the_header_and_reads_name_and_year_range() -> None:
    rows = parse_chief_justice_history(
        (FX / "synthetic_chief_justices.html").read_text(encoding="utf-8")
    )
    assert [r["name"] for r in rows] == [
        "Synthetic Justice Alpha",
        "Synthetic Justice Beta, Esq.",  # nbsp collapsed, "Esq." kept, honorific-free
        "Synthetic Justice Gamma",
        "Synthetic Justice Delta",
    ]
    assert (rows[0]["valid_from"], rows[0]["valid_to"]) == ("1966", "1972")
    assert (rows[1]["valid_from"], rows[1]["valid_to"]) == ("1972", "1980")  # spaced hyphen
    assert (rows[2]["valid_from"], rows[2]["valid_to"]) == ("1980", "1991")  # en-dash
    # the trailing free-text row has no NAME + PERIOD -> excluded, never guessed
    assert all("not maintained" not in r["name"] for r in rows)


def test_bench_parse_flags_exactly_the_chief_justice_and_strips_courtesy_titles() -> None:
    bench = parse_supreme_court_bench(
        (FX / "synthetic_supreme_court.html").read_text(encoding="utf-8")
    )
    assert [b["name"] for b in bench] == [
        "Synthetic Epsilon",
        "Synthetic Zeta",
        "Prof. Synthetic Eta",
        "Synthetic Theta",
    ]
    assert [b["is_chief_justice"] for b in bench] == [True, False, False, False]


# --- pipeline ----------------------------------------------------------------------------------


def test_build_emits_a_historical_and_a_current_position_shape() -> None:
    build = _build(_both_pages())
    records = list(build.source_records)
    assert all(r.record_kind == "occupancy" for r in records)

    history = [r for r in records if r.parsed["roster_kind"] == "chief_justice_history"]
    bench = [r for r in records if r.parsed["roster_kind"] == "supreme_court_bench"]
    current_cj = [r for r in records if r.parsed["roster_kind"] == "current_chief_justice"]
    assert len(history) == 4
    assert len(bench) == 4
    assert len(current_cj) == 1  # the one designated Chief Justice on the bench page

    h0 = next(r for r in history if r.parsed["published_name"] == "Synthetic Justice Alpha")
    assert h0.parsed["published_position"] == "Chief Justice of the Republic of Ghana"
    assert h0.parsed["valid_from"] == "1966"
    assert h0.parsed["valid_to"] == "1972"
    assert h0.parsed["precision"] == "year"
    assert h0.asserted_valid_from == "1966"
    assert h0.asserted_valid_to == "1972"

    # The sitting Chief Justice: one person_native_key, two distinct position_native_keys.
    cj = current_cj[0]
    twin = next(r for r in bench if r.parsed["published_name"] == cj.parsed["published_name"])
    assert cj.parsed["person_native_key"] == twin.parsed["person_native_key"]
    assert cj.parsed["position_native_key"] != twin.parsed["position_native_key"]
    assert "valid_from" not in cj.parsed and cj.parsed["precision"] == "unknown"


def test_a_missing_page_quarantines_rather_than_publishing_half_the_data() -> None:
    with pytest.raises(QuarantineRequired, match="missing one of its two required pages"):
        _build([(CHIEF_JUSTICES_URL, (FX / "synthetic_chief_justices.html").read_bytes())])


def test_an_empty_history_table_quarantines() -> None:
    empty_history = b"<html><body><table><tr><td>NAME</td><td>PERIOD</td></tr></table></body></html>"
    with pytest.raises(QuarantineRequired, match="zero rows from the List of Chief Justices"):
        _build(
            [
                (CHIEF_JUSTICES_URL, empty_history),
                (SUPREME_COURT_URL, (FX / "synthetic_supreme_court.html").read_bytes()),
            ]
        )


def test_acquisition_plan_is_exactly_the_two_official_pages() -> None:
    urls = [r.url for r in connector.acquisition_requests()]
    assert urls == [CHIEF_JUSTICES_URL, SUPREME_COURT_URL]


def test_field_inventory_accepts_the_emitted_native_payloads() -> None:
    # process_snapshot already ran connector.inventory.assess + require_safe inside _build;
    # this asserts it did not merely warn -- the build object exists and carries no quarantine.
    build = _build(_both_pages())
    assert build.field_coverage.quarantined is False
