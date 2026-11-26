from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from datasets.eu_fsf.crawler import connector
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)
FIXTURE_PATH = Path("tests/fixtures/eu_fsf/synthetic.xml")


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
            request_url="fixture://eu_fsf/synthetic.xml",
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
def eu_build():
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    return process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_person_and_organization_records_are_extracted(eu_build) -> None:
    kinds = {record.record_kind for record in eu_build.source_records}
    assert kinds == {"P", "E"}
    assert len(eu_build.source_records) == 2


def test_person_record_retains_name_alias_address_birthdate_and_nationality(eu_build) -> None:
    """Native field capture, not projection -- FollowTheMoney mapping moved to
    screening-engine's normalizer (docs/decisions/crawler-engine-boundary.md); this asserts
    the parser still hands that normalizer everything it needs, untouched.
    """
    person = next(r for r in eu_build.source_records if r.record_kind == "P")
    names = person.parsed.get("nameAlias", [])
    assert any(alias.get("wholeName") == "Synthetic Testperson" for alias in names)
    assert any(alias.get("wholeName") == "Synth Alias" for alias in names)
    addresses = person.parsed.get("address", [])
    assert any(item.get("city") == "Synthetic City" for item in addresses)
    assert any(item.get("country") == "Synthetica" for item in addresses)
    birthdates = person.parsed.get("birthdate", [])
    assert any(item.get("birthdate") == "1975-04-12" for item in birthdates)
    citizenships = person.parsed.get("citizenship", [])
    assert any(
        item.get("countryIso2Code") == "ZZ" or item.get("countryDescription") == "ZZ"
        for item in citizenships
    )


def test_organization_record_retains_wholename(eu_build) -> None:
    org = next(r for r in eu_build.source_records if r.record_kind == "E")
    names = org.parsed.get("nameAlias", [])
    assert any(alias.get("wholeName") == "Synthetic Holdings Ltd" for alias in names)


def test_field_coverage_has_no_quarantine_findings(eu_build) -> None:
    assert eu_build.field_coverage.quarantined is False


def test_unsupported_subject_type_quarantines() -> None:
    body = FIXTURE_PATH.read_bytes().replace(
        b'<subjectType classificationCode="P"/>', b'<subjectType classificationCode="V"/>'
    )
    store, snapshot = _snapshot_from(body)
    with pytest.raises(QuarantineRequired, match="unsupported subjectType"):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


def test_regeneration_is_deterministic(eu_build) -> None:
    store, snapshot = _snapshot_from(FIXTURE_PATH.read_bytes())
    rebuilt = process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)
    assert [r.content_sha256 for r in rebuilt.source_records] == [
        r.content_sha256 for r in eu_build.source_records
    ]
