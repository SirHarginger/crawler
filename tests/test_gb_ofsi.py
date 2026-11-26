"""datasets/gb_ofsi/crawler.py against the real UK Sanctions List schema (rewritten 2026-08-28
against a live capture -- see that module's docstring). The fixture models Individual, Entity,
and Ship designations, matching the three real IndividualEntityShip values.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.gb_ofsi.crawler import connector
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)
FIXTURE_PATH = Path("tests/fixtures/gb_ofsi/synthetic.xml")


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
            request_url="fixture://gb_ofsi/synthetic.xml",
            status=200,
            headers={"content-type": "application/xml"},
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
def gb_build():
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_individual_entity_and_ship_records_are_extracted(gb_build) -> None:
    kinds = {record.record_kind for record in gb_build.source_records}
    assert kinds == {"Individual", "Entity", "Ship"}
    assert len(gb_build.source_records) == 3


def test_individual_record_retains_name_and_alias(gb_build) -> None:
    person = next(r for r in gb_build.source_records if r.record_kind == "Individual")
    names = person.parsed["Names"]
    primary = next(n for n in names if n["NameType"] == "Primary Name")
    assert primary["Name1"] == "Synthetic"
    assert primary["Name6"] == "Testperson"
    alias = next(n for n in names if n["NameType"] == "Alias")
    assert alias["Name6"] == "Synth Alias"


def test_individual_record_retains_dob_nationality_passport_and_national_id(gb_build) -> None:
    """Native field capture, not projection -- FollowTheMoney mapping moved to
    screening-engine's normalizer (docs/decisions/crawler-engine-boundary.md); this asserts
    the parser still hands that normalizer everything it needs, untouched.
    """
    person = next(r for r in gb_build.source_records if r.record_kind == "Individual")
    detail = person.parsed["IndividualDetails"][0]
    assert detail["DOBs"] == ["1975", "1976"]
    assert detail["Nationalities"] == ["Synthetica"]
    assert detail["PassportDetails"][0]["PassportNumber"] == "SYN0000001"
    assert detail["NationalIdentifierDetails"][0]["NationalIdentifierNumber"] == "SYN-NID-0001"
    assert detail["BirthDetails"][0]["TownOfBirth"] == "Synthetic Town"
    addresses = person.parsed["Addresses"]
    assert any(a.get("AddressLine1") == "1 Synthetic Way" for a in addresses)
    assert any(a.get("AddressCountry") == "Synthetica" for a in addresses)


def test_entity_record_retains_name_variation_and_registration_number(gb_build) -> None:
    entity = next(r for r in gb_build.source_records if r.record_kind == "Entity")
    names = entity.parsed["Names"]
    assert any(n["Name6"] == "Synthetic Holdings Ltd" for n in names)
    assert any(n["NameType"] == "Primary name variation" for n in names)
    detail = entity.parsed["EntityDetails"][0]
    assert detail["BusinessRegistrationNumbers"] == ["SYN-REG-0002"]
    assert detail["TypeOfEntities"] == ["Synthetic holding company"]


def test_ship_record_retains_imo_number_and_ship_details(gb_build) -> None:
    """Real bug fixed 2026-08-28: the v1 parser modeled the closed ConList.xml schema and had
    no concept of a Ship record at all -- IndividualEntityShip=Ship is a real, common value
    (664 of 6,334 real designations) that the old parser would have quarantined outright."""
    ship = next(r for r in gb_build.source_records if r.record_kind == "Ship")
    assert ship.parsed["Names"][0]["Name6"] == "SYNTHETIC VESSEL ONE"
    detail = ship.parsed["ShipDetails"][0]
    assert detail["IMONumbers"] == ["IMO0000001"]
    assert detail["CurrentOwnerOperators"] == ["Synthetic Shipping Co."]
    assert detail["CurrentBelievedFlagOfShips"] == ["Synthetica"]
    assert detail["TonnageOfShipDetails"] == ["1000"]


def test_field_coverage_has_no_quarantine_findings(gb_build) -> None:
    assert gb_build.field_coverage.quarantined is False


def test_unsupported_individual_entity_ship_value_quarantines() -> None:
    body = FIXTURE_PATH.read_bytes().replace(
        b"<IndividualEntityShip>Individual</IndividualEntityShip>",
        b"<IndividualEntityShip>Aircraft</IndividualEntityShip>",
    )
    store, snapshot = _snapshot_from(body)
    with pytest.raises(QuarantineRequired, match="unsupported IndividualEntityShip"):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_regeneration_is_deterministic(gb_build) -> None:
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    rebuilt = process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)
    assert [r.content_sha256 for r in rebuilt.source_records] == [
        r.content_sha256 for r in gb_build.source_records
    ]
