from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.us_ofac_consolidated.crawler import connector
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)
FIXTURE_PATH = Path("tests/fixtures/us_ofac_consolidated/synthetic.xml")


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
            request_url="fixture://us_ofac_consolidated/synthetic.xml",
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
def consolidated_build():
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_individual_and_entity_records_are_extracted(consolidated_build) -> None:
    kinds = {record.record_kind for record in consolidated_build.source_records}
    assert kinds == {"Individual", "Entity"}
    assert len(consolidated_build.source_records) == 2


def test_individual_record_retains_first_and_last_name(consolidated_build) -> None:
    person = next(r for r in consolidated_build.source_records if r.record_kind == "Individual")
    assert person.parsed["firstName"] == "Synthetic"
    assert person.parsed["lastName"] == "Sectoral"


def test_entity_record_retains_lastname_only(consolidated_build) -> None:
    entity = next(r for r in consolidated_build.source_records if r.record_kind == "Entity")
    assert entity.parsed["lastName"] == "Synthetic Sectoral Bank PLC"


def test_individual_record_retains_alias_address_birthdate_and_nationality(consolidated_build) -> None:
    """Native field capture, not projection -- FollowTheMoney mapping moved to
    screening-engine's normalizer (docs/decisions/crawler-engine-boundary.md); this asserts
    the parser still hands that normalizer everything it needs, untouched.
    """
    person = next(r for r in consolidated_build.source_records if r.record_kind == "Individual")
    akas = person.parsed.get("akaList", [])
    assert any(
        item.get("firstName") == "Synth" and item.get("lastName") == "SectoralAlias" for item in akas
    )
    addresses = person.parsed.get("addressList", [])
    assert any(item.get("city") == "Synthetic Harbor" for item in addresses)
    assert any(item.get("country") == "Synthetica" for item in addresses)
    dates = person.parsed.get("dateOfBirthList", [])
    assert any(item.get("dateOfBirth") == "1980-06-15" for item in dates)
    nationalities = person.parsed.get("nationalityList", [])
    assert any(item.get("country") == "Synthetica" for item in nationalities)


def test_field_coverage_has_no_quarantine_findings(consolidated_build) -> None:
    assert consolidated_build.field_coverage.quarantined is False


def test_unsupported_sdn_type_quarantines() -> None:
    body = FIXTURE_PATH.read_bytes().replace(b"<sdnType>Individual</sdnType>", b"<sdnType>Vessel</sdnType>")
    store, snapshot = _snapshot_from(body)
    with pytest.raises(QuarantineRequired, match="unsupported sdnType"):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_regeneration_is_deterministic(consolidated_build) -> None:
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    rebuilt = process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)
    assert [r.content_sha256 for r in rebuilt.source_records] == [
        r.content_sha256 for r in consolidated_build.source_records
    ]


def test_source_keys_do_not_collide_with_sdn_dataset() -> None:
    """Guards against copy-paste error: this must not silently alias us_ofac_sdn."""
    from datasets.us_ofac_sdn.crawler import connector as sdn_connector

    assert connector.metadata.key != sdn_connector.metadata.key
    assert connector.parser.version != sdn_connector.parser.version
