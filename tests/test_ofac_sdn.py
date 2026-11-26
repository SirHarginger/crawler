from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.us_ofac_sdn.crawler import connector
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)
FIXTURE_PATH = Path("tests/fixtures/us_ofac_sdn/synthetic.xml")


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
            request_url="fixture://us_ofac_sdn/synthetic.xml",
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
def ofac_build():
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_individual_and_entity_records_are_extracted(ofac_build) -> None:
    kinds = {record.record_kind for record in ofac_build.source_records}
    assert kinds == {"Individual", "Entity", "Vessel", "Aircraft"}
    assert len(ofac_build.source_records) == 4


def test_individual_record_retains_first_and_last_name(ofac_build) -> None:
    person = next(r for r in ofac_build.source_records if r.record_kind == "Individual")
    assert person.parsed["firstName"] == "Synthetic"
    assert person.parsed["lastName"] == "Testperson"


def test_entity_record_retains_lastname_only(ofac_build) -> None:
    entity = next(r for r in ofac_build.source_records if r.record_kind == "Entity")
    assert entity.parsed["lastName"] == "Synthetic Holdings Ltd"


def test_individual_record_retains_alias_address_birthdate_and_nationality(ofac_build) -> None:
    """Native field capture, not projection -- FollowTheMoney mapping moved to
    screening-engine's normalizer (docs/decisions/crawler-engine-boundary.md); this asserts
    the parser still hands that normalizer everything it needs, untouched.
    """
    person = next(r for r in ofac_build.source_records if r.record_kind == "Individual")
    akas = person.parsed.get("akaList", [])
    assert any(item.get("firstName") == "Synth" and item.get("lastName") == "Alias" for item in akas)
    addresses = person.parsed.get("addressList", [])
    assert any(item.get("city") == "Synthetic City" for item in addresses)
    assert any(item.get("country") == "Synthetica" for item in addresses)
    dates = person.parsed.get("dateOfBirthList", [])
    assert any(item.get("dateOfBirth") == "1975-04-12" for item in dates)
    nationalities = person.parsed.get("nationalityList", [])
    assert any(item.get("country") == "Synthetica" for item in nationalities)


def test_vessel_record_retains_vessel_info(ofac_build) -> None:
    """Real bug fixed 2026-08-28: sdnType=Vessel used to quarantine the whole snapshot (see
    metadata.yml's history) -- 1,540 real vessel entries, 8% of the live dataset, never loaded.
    `vesselInfo`'s six real observed child fields (fetched and confirmed against the current
    live SDN.XML, not guessed) must all survive, untouched, for the engine's normalizer."""
    vessel = next(r for r in ofac_build.source_records if r.record_kind == "Vessel")
    assert vessel.parsed["lastName"] == "SYNTHETIC VESSEL"
    info = vessel.parsed["vesselInfo"]
    assert info["callSign"] == "SYN1234"
    assert info["vesselType"] == "Tug"
    assert info["vesselFlag"] == "Synthetica"
    assert info["vesselOwner"] == "Synthetic Shipping Co."
    assert info["tonnage"] == "500"
    assert info["grossRegisteredTonnage"] == "212"


def test_aircraft_record_retains_aircraft_specific_identifiers(ofac_build) -> None:
    """Real bug fixed 2026-08-28: sdnType=Aircraft used to quarantine the whole snapshot too.
    Aircraft entries need no new native-field extraction -- they only use the already-modeled
    `idList`/`id` mechanism with aircraft-specific `idType` values, confirmed against a real
    live Aircraft entry."""
    aircraft = next(r for r in ofac_build.source_records if r.record_kind == "Aircraft")
    assert aircraft.parsed["lastName"] == "SYN-AIR"
    id_types = {item["idType"] for item in aircraft.parsed["idList"]}
    assert "Aircraft Model" in id_types
    assert "Aircraft Manufacturer's Serial Number (MSN)" in id_types


def test_field_coverage_has_no_quarantine_findings(ofac_build) -> None:
    assert ofac_build.field_coverage.quarantined is False


def test_unsupported_sdn_type_quarantines() -> None:
    """A genuinely unmodeled sdnType (not one of the four real, now-supported values) must still
    quarantine the snapshot rather than being silently mapped or dropped."""
    body = FIXTURE_PATH.read_bytes().replace(
        b"<sdnType>Individual</sdnType>", b"<sdnType>Watercraft</sdnType>"
    )
    store, snapshot = _snapshot_from(body)
    with pytest.raises(QuarantineRequired, match="unsupported sdnType"):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_regeneration_is_deterministic(ofac_build) -> None:
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    rebuilt = process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)
    assert [r.content_sha256 for r in rebuilt.source_records] == [
        r.content_sha256 for r in ofac_build.source_records
    ]
