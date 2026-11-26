from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from conftest import FIXED_TIME

from datasets.un_sc_consolidated.crawler import connector
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.errors import IncompleteSnapshot, QuarantineRequired
from screening_crawler.model import (
    CompletenessEvidence,
    CompletenessKind,
    DistributionRestriction,
    SnapshotState,
)
from screening_crawler.pipeline import process_snapshot
from screening_crawler.storage import MemoryBlobStore


def test_incomplete_snapshot_never_reaches_field_accounting(captured) -> None:
    store, _artifact, snapshot = captured
    incomplete = replace(snapshot, state=SnapshotState.INCOMPLETE, completeness_evidence=None)
    with pytest.raises(IncompleteSnapshot):
        process_snapshot(connector, incomplete, store, observed_at=FIXED_TIME)


def test_volume_anomaly_quarantines(dataset_build, captured) -> None:
    store, _artifact, snapshot = captured
    with pytest.raises(QuarantineRequired):
        process_snapshot(
            connector, snapshot, store, observed_at=FIXED_TIME, previous_record_count=100
        )


def test_parser_format_drift_reaches_field_accounting_and_quarantines(fixture_bytes: bytes) -> None:
    changed = fixture_bytes.replace(
        b"<VERSIONNUM>1</VERSIONNUM>",
        b"<VERSIONNUM>1</VERSIONNUM><NEW_PUBLISHER_FIELD>synthetic</NEW_PUBLISHER_FIELD>",
    )
    store = MemoryBlobStore()
    artifact = Acquirer(
        store,
        crawler_version="test-v1",
        parser_version=connector.parser.version,
        runtime_version="test-runtime",
    ).capture_response(
        source_key=connector.metadata.key,
        response=FetchResponse("fixture://drift.xml", 200, {}, changed),
        retrieved_at=datetime(2024, 3, 1, tzinfo=UTC),
        restriction=DistributionRestriction.PUBLIC,
    )
    assembler = SnapshotAssembler(connector.metadata.key)
    assembler.add(artifact)
    snapshot = assembler.finalize(CompletenessEvidence(CompletenessKind.SINGLE_FILE))
    with pytest.raises(QuarantineRequired, match="no reviewed disposition"):
        process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)
