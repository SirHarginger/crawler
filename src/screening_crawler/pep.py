"""The Connector contract for a human-assembled (reviewed intake, not machine-fetched) PEP
source, and the assertion-to-RawRecord bridge.

Person/Position/Occupancy construction used to happen here too (`PepOccupancyProjector`); it
moved to screening-engine's PEP normalizer along with every other dataset's projection -- see
docs/decisions/crawler-engine-boundary.md. What's left is exactly what only the crawler can
do: replay and validate the assertion's independent-review lifecycle before a record is ever
allowed to become a RawRecord.
"""

from __future__ import annotations

import importlib
from datetime import datetime
from typing import Protocol

from .assertions import AssertionState, PepAssertion
from .connectors import SourceConfig
from .field_inventory import FieldInventory
from .model import Snapshot, SourceRecord
from .source import SourceParser
from .storage import BlobStore


class PepConnector(Protocol):
    """Distinct from ``connectors.Connector``: a PEP-shaped source's "artifact" is a
    dual-reviewed intake file, not a machine fetch, so it has no live acquisition to
    validate against -- otherwise it is the same capture/snapshot/field-accounting pipeline
    every other source goes through (``pipeline.process_pep_snapshot``).
    """

    @property
    def metadata(self) -> SourceConfig: ...
    @property
    def parser(self) -> SourceParser: ...
    @property
    def inventory(self) -> FieldInventory: ...

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]: ...


def load_pep_connector(key: str) -> PepConnector:
    """Mirrors ``connectors.load_connector`` exactly, kept separate because the return type is
    ``PepConnector``, not ``Connector``."""
    module_name = f"datasets.{key}.crawler"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        raise ValueError(f"no dataset package registered for {key!r}") from exc
    try:
        connector: PepConnector = module.connector
    except AttributeError as exc:
        raise ValueError(f"{module_name} does not expose a 'connector'") from exc
    if connector.metadata.key != key:
        raise ValueError(
            f"{module_name}.connector.metadata.key is {connector.metadata.key!r}, expected {key!r}"
        )
    return connector


def assertion_from_parsed(record: SourceRecord) -> PepAssertion:
    """Reconstruct the PUBLISHED ``PepAssertion`` a PEP-source parser embedded in a record.

    A conforming parser is expected to have already replayed and validated the assertion's
    full DRAFT -> EVIDENCED -> REVIEWED -> PUBLISHED lifecycle -- including the
    independent-reviewer invariant -- at parse time, only ever emitting a ``ParsedRecord`` once
    that succeeds (see docs/adding-a-source.md). This function re-hydrates the same object from
    the record's stored fields for serialization; it does not re-derive or re-validate the
    lifecycle. Corrections and disputes are not represented here (``supersedes``/
    ``correction_history`` are always empty) -- a documented simplification, not a claim that
    this repository supports the full correction workflow yet.
    """
    native = record.parsed
    return PepAssertion(
        id=record.publisher_native_key,
        subject_key=native["subject_key"],
        assertion_kind=native["assertion_kind"],
        source_document_id=native["source_document_id"],
        source_url_or_receipt=native["source_url_or_receipt"],
        retrieval_timestamp=datetime.fromisoformat(native["retrieval_timestamp"]),
        locator=native["locator"],
        supporting_passage_or_region=native["supporting_passage_or_region"],
        asserted_by=native["asserted_by"],
        reviewed_by=native["reviewed_by"],
        state=AssertionState.PUBLISHED,
        valid_from=native.get("valid_from"),
        valid_to=native.get("valid_to"),
        precision=native["precision"],
        supersedes=None,
        correction_history=(),
        role_classification=native["role_classification"],
    )
