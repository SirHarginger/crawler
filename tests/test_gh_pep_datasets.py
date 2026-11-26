"""Parametrized end-to-end coverage for the PEP-shaped datasets that reuse
gh_parliament's pattern: gh_article71, gh_mmdce, gh_siga_boards.

tests/test_gh_parliament.py already exercises the shared mechanism in depth
(covering the full DRAFT->PUBLISHED lifecycle, quarantine paths, and
determinism); this file confirms the same mechanism holds for the other
three datasets without re-deriving every case, and separately guards the
shipped intake files. `gh_mmdce`/`gh_siga_boards` remain genuinely empty
placeholders (asserted below); `gh_article71` was populated with real,
cited Chief Justice succession entries staged as `state: EVIDENCED` (see
that file's own header comment for the two source pages and what is/isn't
covered) -- never `PUBLISHED`, since publishing requires a second, genuinely
independent human reviewer this session cannot manufacture. The safety
invariant this file actually guards for `gh_article71` is therefore not
"still empty" but "still nothing published without real independent
review" -- verified directly below rather than assumed. Every synthetic
name used elsewhere in this file is obviously fake, never a real person.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.connectors import load_connector
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pep import load_pep_connector
from screening_crawler.pipeline import process_pep_snapshot
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)
DATASET_KEYS = ["gh_article71", "gh_mmdce", "gh_siga_boards"]


def _synthetic_entry(key: str) -> dict[str, Any]:
    return {
        "subject_key": f"synthetic-subject-{key}",
        "assertion_kind": "occupancy",
        "source_document_id": f"synthetic-document-{key}",
        "source_url_or_receipt": f"fixture://{key}/synthetic",
        "retrieval_timestamp": "2024-01-01T00:00:00+00:00",
        "locator": "page 1, synthetic table, row 1",
        "supporting_passage_or_region": "region:synthetic-001",
        "asserted_by": "synthetic-transcriber",
        "reviewed_by": "synthetic-reviewer",
        "state": "PUBLISHED",
        "valid_from": "2024",
        "valid_to": None,
        "precision": "year",
        "role_classification": "pep",
        "person_native_key": f"synthetic-person-{key}",
        "published_name": "Synthetic Person Alpha",
        "position_native_key": f"synthetic-office-{key}",
        "published_position": "Synthetic Public Office",
    }


def _build(key: str, entries: list[dict[str, Any]]):
    connector = load_pep_connector(key)
    body = yaml.safe_dump({"version": connector.parser.version, "assertions": entries}).encode("utf-8")
    store = MemoryBlobStore()
    artifact = Acquirer(
        store,
        crawler_version="test-v1",
        parser_version=connector.parser.version,
        runtime_version="test-runtime",
    ).capture_response(
        source_key=connector.metadata.key,
        response=FetchResponse(
            request_url=f"fixture://{key}/intake.yml",
            status=200,
            headers={"content-type": "application/yaml"},
            body=body,
        ),
        retrieved_at=FIXED_TIME,
        restriction=DistributionRestriction.PUBLIC,
    )
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=1)
    assembler.add(artifact)
    snapshot = assembler.finalize(CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"fixture": True}))
    return process_pep_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


@pytest.mark.parametrize("key", ["gh_mmdce"])
def test_shipped_intake_file_is_still_an_empty_placeholder(key: str) -> None:
    raw = yaml.safe_load(Path(f"datasets/{key}/intake/current.yml").read_text())
    assert raw["assertions"] == []


@pytest.mark.parametrize("key", ["gh_article71", "gh_siga_boards"])
def test_populated_intake_has_real_staged_entries_none_published(key: str) -> None:
    """gh_article71/gh_siga_boards are no longer empty placeholders -- each carries real, cited
    entries (see each file's own header for sourcing). The invariant that actually matters is
    guarded directly: every entry is staged (state != PUBLISHED, reviewed_by still the
    PENDING_HUMAN_REVIEW placeholder) until an actual second person reviews it -- this session
    populating both `asserted_by` and a real `reviewed_by` itself would defeat the dual-review
    safety check the parser enforces (crawler.py's own docstring), not satisfy it."""
    raw = yaml.safe_load(Path(f"datasets/{key}/intake/current.yml").read_text())
    assertions = raw["assertions"]
    assert len(assertions) > 0, "expected real staged entries, not an empty placeholder"
    for entry in assertions:
        assert entry["state"] != "PUBLISHED", f"{entry['subject_key']} must not be self-published"
        assert entry["reviewed_by"] == "PENDING_HUMAN_REVIEW"
        assert entry["asserted_by"] != entry["reviewed_by"]
        # Every entry must carry a real, non-empty citation -- never staged without evidence.
        assert entry["source_url_or_receipt"].startswith("https://")
        assert entry["supporting_passage_or_region"].strip()

    # Building a release from the shipped file must still quarantine cleanly (nothing leaks
    # into a release just because entries exist in the intake file).
    connector = load_pep_connector(key)
    body = Path(f"datasets/{key}/intake/current.yml").read_bytes()
    store = MemoryBlobStore()
    artifact = Acquirer(
        store,
        crawler_version="test-v1",
        parser_version=connector.parser.version,
        runtime_version="test-runtime",
    ).capture_response(
        source_key=connector.metadata.key,
        response=FetchResponse(
            request_url=f"fixture://{key}/intake.yml",
            status=200,
            headers={"content-type": "application/yaml"},
            body=body,
        ),
        retrieved_at=FIXED_TIME,
        restriction=DistributionRestriction.PUBLIC,
    )
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=1)
    assembler.add(artifact)
    snapshot = assembler.finalize(CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"fixture": True}))
    with pytest.raises(QuarantineRequired, match="no PUBLISHED assertions"):
        process_pep_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)


@pytest.mark.parametrize("key", DATASET_KEYS)
def test_published_entry_retains_person_and_position_native_fields(key: str) -> None:
    build = _build(key, [_synthetic_entry(key)])
    record = build.source_records[0]
    assert record.parsed["published_name"] == "Synthetic Person Alpha"
    assert record.parsed["published_position"] == "Synthetic Public Office"
    assert len(build.pep_assertions) == 1
    assert build.pep_assertions[0].state.value == "PUBLISHED"


@pytest.mark.parametrize("key", DATASET_KEYS)
def test_assertion_id_matches_source_record_publisher_native_key(key: str) -> None:
    build = _build(key, [_synthetic_entry(key)])
    assert build.pep_assertions[0].id == build.source_records[0].publisher_native_key


@pytest.mark.parametrize("key", DATASET_KEYS)
def test_self_review_is_rejected_as_a_quarantine(key: str) -> None:
    entry = _synthetic_entry(key)
    entry["reviewed_by"] = entry["asserted_by"]
    with pytest.raises(QuarantineRequired, match="assertion lifecycle validation"):
        _build(key, [entry])


@pytest.mark.parametrize("key", DATASET_KEYS)
def test_field_coverage_has_no_quarantine_findings(key: str) -> None:
    build = _build(key, [_synthetic_entry(key)])
    assert build.field_coverage.quarantined is False


@pytest.mark.parametrize("key", DATASET_KEYS)
def test_empty_intake_quarantines_via_validate_source(key: str) -> None:
    with pytest.raises(QuarantineRequired, match="no PUBLISHED assertions"):
        _build(key, [])


@pytest.mark.parametrize("key", DATASET_KEYS)
def test_regeneration_is_deterministic(key: str) -> None:
    entry = _synthetic_entry(key)
    first = _build(key, [entry])
    second = _build(key, [entry])
    assert [r.content_sha256 for r in first.source_records] == [
        r.content_sha256 for r in second.source_records
    ]


def test_dataset_versions_do_not_collide_across_the_four_pep_datasets() -> None:
    """Guards against copy-paste error: each must have its own key and parser version."""
    keys = [*DATASET_KEYS, "gh_parliament"]
    connectors = {key: load_connector(key) for key in keys}
    parser_versions = {key: connector.parser.version for key, connector in connectors.items()}
    assert len(set(parser_versions.values())) == len(keys)
