"""One-directional orchestration from complete snapshot to RawRecords ready for release.

Projection to FollowTheMoney entities used to happen here (see git history and
docs/decisions/crawler-engine-boundary.md); it moved to screening-engine's normalizers, which
is why `DatasetBuild` below carries `source_records` and nothing shaped like an "entity" --
this repository stops at RawRecord, deliberately.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .assertions import PepAssertion
from .connectors import Connector
from .errors import QuarantineRequired
from .field_inventory import FieldCoverage
from .model import Snapshot, SourceRecord
from .pep import PepConnector, assertion_from_parsed
from .source import extract_source_records
from .storage import BlobStore


@dataclass(frozen=True, slots=True)
class DatasetBuild:
    snapshot: Snapshot
    source_records: tuple[SourceRecord, ...]
    field_coverage: FieldCoverage
    pep_assertions: tuple[PepAssertion, ...] = ()


def process_snapshot(
    connector: Connector,
    snapshot: Snapshot,
    store: BlobStore,
    *,
    observed_at: datetime,
    previous_record_count: int | None = None,
    previous_field_coverage: FieldCoverage | None = None,
) -> DatasetBuild:
    """Run extraction and safety gates without network or clock access."""

    snapshot.require_complete()
    if snapshot.source_key != connector.metadata.key:
        raise ValueError("snapshot does not belong to connector's source")
    records = extract_source_records(snapshot, connector.parser, store, observed_at=observed_at)
    source_findings = connector.validate_source(snapshot, records, store)
    if source_findings:
        raise QuarantineRequired("; ".join(source_findings))
    if previous_record_count is not None and previous_record_count > 0:
        change = abs(len(records) - previous_record_count) / previous_record_count
        # A connector may declare, for this run only, that it *expects* its record volume to
        # differ substantially from the previous release for a reason it understands and this
        # generic gate cannot (e.g. gh_parliament's one-time roster-only -> roster+profile+
        # portrait transition, where every member suddenly contributes 3-5 records instead of
        # 1). This is a narrow, connector-owned, self-documenting override -- the *default*
        # anomaly_threshold, and the protection it gives every other run, is unchanged; a real
        # anomaly (a broken selector, a truncated fetch) still trips this gate exactly as before
        # for every run that doesn't explicitly opt out of it.
        threshold = getattr(connector, "anomaly_threshold_override", None)
        threshold = connector.metadata.anomaly_threshold if threshold is None else threshold
        if change > threshold:
            raise QuarantineRequired(
                f"record volume change {change:.4f} exceeds dataset threshold {threshold:.4f}"
            )
    coverage = connector.inventory.assess(records, previous=previous_field_coverage)
    coverage.require_safe()
    return DatasetBuild(snapshot, tuple(records), coverage)


def process_pep_snapshot(
    connector: PepConnector,
    snapshot: Snapshot,
    store: BlobStore,
    *,
    observed_at: datetime,
    previous_record_count: int | None = None,
    previous_field_coverage: FieldCoverage | None = None,
) -> DatasetBuild:
    """The PEP-shaped counterpart to ``process_snapshot``. Capture, snapshot assembly,
    extraction, and field accounting are identical -- only the extra PepAssertion lifecycle
    replay differs, because a conforming parser only ever emits a ``ParsedRecord`` for an
    assertion it has already validated as independently-reviewed and ``PUBLISHED`` (see
    ``pep.assertion_from_parsed``); this function does not re-check that, only the parser can,
    since it alone sees the pre-publication lifecycle.
    """
    snapshot.require_complete()
    if snapshot.source_key != connector.metadata.key:
        raise ValueError("snapshot does not belong to connector's source")
    records = extract_source_records(snapshot, connector.parser, store, observed_at=observed_at)
    source_findings = connector.validate_source(snapshot, records, store)
    if source_findings:
        raise QuarantineRequired("; ".join(source_findings))
    if previous_record_count is not None and previous_record_count > 0:
        change = abs(len(records) - previous_record_count) / previous_record_count
        if change > connector.metadata.anomaly_threshold:
            raise QuarantineRequired(
                f"record volume change {change:.4f} exceeds dataset threshold "
                f"{connector.metadata.anomaly_threshold:.4f}"
            )
    coverage = connector.inventory.assess(records, previous=previous_field_coverage)
    coverage.require_safe()
    assertions = tuple(assertion_from_parsed(record) for record in records)
    return DatasetBuild(snapshot, tuple(records), coverage, assertions)
