"""SIGA Specified Entities Directory connector, against real pages captured on 2026-10-24
(tests/fixtures/gh_siga_entities): sitemap discovery, the fields of one entity page, the
two-phase plan, and refusal of malformed input."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gh_siga_entities.crawler import (
    SITEMAP_URL,
    connector,
    extract_entity_urls,
    parse_entity_page,
)
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)
FX = Path("tests/fixtures/gh_siga_entities")
PAGES = {
    slug: (FX / f"{slug}.html").read_bytes()
    for slug in ("national-investment-bank", "ghana-railway-company-limited",
                 "standard-chartered-bank", "ghana-broadcasting-corporation-gbc")
}


def _url(slug: str) -> str:
    return f"https://siga.gov.gh/entity/{slug}/"


def _build(parts: list[tuple[str, bytes, str]]):
    store = MemoryBlobStore()
    acquirer = Acquirer(store, crawler_version="test-v1", parser_version=connector.parser.version,
                        runtime_version="test-runtime")
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=len(parts))
    for url, body, ct in parts:
        assembler.add(acquirer.capture_response(
            source_key=connector.metadata.key,
            response=FetchResponse(request_url=url, status=200, headers={"content-type": ct},
                                   body=body),
            retrieved_at=FIXED_TIME, restriction=DistributionRestriction.PUBLIC))
    kind = (CompletenessKind.SINGLE_FILE if len(parts) == 1
            else CompletenessKind.DECLARED_PAGES_FETCHED)
    snapshot = assembler.finalize(CompletenessEvidence(kind, {"fixture": True}))
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


SITEMAP = (SITEMAP_URL, (FX / "sitemap_entities.xml").read_bytes(), "application/xml")


def test_the_sitemap_lists_every_directory_entity() -> None:
    urls = extract_entity_urls(SITEMAP[1])
    assert len(urls) == 80
    assert _url("national-investment-bank") in urls
    assert all(u.startswith("https://siga.gov.gh/entity/") and u.endswith("/") for u in urls)


def test_an_entity_page_gives_name_chief_executive_sector_type_and_website() -> None:
    page = parse_entity_page(PAGES["ghana-railway-company-limited"].decode(),
                             url=_url("ghana-railway-company-limited"))
    assert page == {
        "entity_url": _url("ghana-railway-company-limited"),
        "entity_key": "ghana-railway-company-limited",
        "name": "Ghana Railway Company Limited",
        "chief_executive": "Dr. Michael Adjei Anyetei",
        "sector": "Railway Development",
        "entity_type": "SOE",
        "website": "http://grcl.gov.gh/",
    }
    jvc = parse_entity_page(PAGES["standard-chartered-bank"].decode(),
                            url=_url("standard-chartered-bank"))
    assert jvc is not None and jvc["entity_type"] == "JVC"


def test_discovery_run_then_entity_pages() -> None:
    discovery = _build([SITEMAP])
    assert {r.record_kind for r in discovery.source_records} == {"specified_entity_ref"}
    assert len(discovery.source_records) == 80

    parts = [SITEMAP, *((_url(s), body, "text/html") for s, body in PAGES.items())]
    enriched = _build(parts)
    pages = [r for r in enriched.source_records if r.record_kind == "specified_entity"]
    refs = [r for r in enriched.source_records if r.record_kind == "specified_entity_ref"]
    assert len(pages) == 4 and len(refs) == 76
    assert {r.parsed["chief_executive"] for r in pages} >= {"Augustus Yamson", "Mrs. Mansa Nettey"}


def test_an_entity_page_without_a_chief_executive_still_publishes() -> None:
    # SIGA leaves some entities' CEO blank; the release must carry the entity without one.
    railway = PAGES["ghana-railway-company-limited"].decode()
    blank = railway.replace("Dr. Michael Adjei Anyetei", "")
    assert parse_entity_page(blank, url=_url("ghana-railway-company-limited")).get(
        "chief_executive") is None
    parts = [SITEMAP, *((_url(s), body, "text/html") for s, body in PAGES.items()
                        if s != "ghana-railway-company-limited"),
             (_url("ghana-railway-company-limited"), blank.encode(), "text/html")]
    pages = [r for r in _build(parts).source_records if r.record_kind == "specified_entity"]
    assert len(pages) == 4
    assert sum(1 for r in pages if "chief_executive" not in r.parsed) == 1


def test_a_snapshot_without_the_sitemap_is_refused() -> None:
    with pytest.raises(QuarantineRequired):
        _build([(_url("national-investment-bank"), PAGES["national-investment-bank"],
                 "text/html")])


def test_a_hostile_sitemap_is_refused() -> None:
    with pytest.raises(QuarantineRequired):
        extract_entity_urls(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><urlset/>')


def test_the_second_run_plans_the_pages_the_first_release_listed(tmp_path: Path,
                                                                  monkeypatch) -> None:
    from datasets.gh_siga_entities import crawler

    monkeypatch.setattr(crawler, "_previous_entity_urls",
                        lambda output_root: (_url("national-investment-bank"),))
    monkeypatch.setattr(crawler, "read_release_pointer", lambda root, key: None)
    connector.prepare_for_run(output_root=tmp_path)
    assert [r.url for r in connector.acquisition_requests()] == [
        SITEMAP_URL, _url("national-investment-bank")]
    connector.entity_targets = ()
