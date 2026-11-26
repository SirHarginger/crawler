"""The one RawRecord contract this repository hands across the crawler/engine boundary.

Every dataset -- machine-crawled or PEP-shaped intake -- produces the same shape. The
crawler's job stops here: it never decides what a record *means* (PEP status, sanction
programme membership, FollowTheMoney schema). `payload` carries the parser's full native
dict verbatim (nothing summarized away), so the engine's normalizers have everything the
publisher actually said to work with, not a lossy pre-interpretation of it.

Mirrored byte-for-byte in screening-engine (see that repo's ingestion contract module) the
same way `schemas/release-manifest.schema.json` always has been -- `tests/test_schema_sync.py`
in both repos fails if the two ever drift.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .model import Artifact, SourceRecord, utc_iso


@dataclass(frozen=True, slots=True)
class RawRecord:
    event_id: str
    source_key: str
    source_record_id: str
    record_type: str
    release_id: str
    retrieved_at: str
    content_hash: str
    connector_version: str
    parser_version: str
    payload: dict[str, Any]
    crawl_run_id: str | None = None
    published_at: str | None = None
    source_url: str | None = None
    content_type: str | None = None

    @classmethod
    def from_source_record(
        cls,
        record: SourceRecord,
        *,
        release_id: str,
        connector_version: str,
        artifact_by_id: dict[str, Artifact],
        crawl_run_id: str | None = None,
    ) -> RawRecord:
        # A record can resolve to more than one artifact (multipart sources); the first is
        # representative for source_url/content_type -- the full set is still recoverable via
        # source_records/source_record_extents-style provenance if a future need justifies it.
        artifact = artifact_by_id[record.artifact_ids[0]]
        return cls(
            event_id=record.id,
            source_key=record.source_key,
            source_record_id=record.publisher_native_key,
            record_type=record.record_kind,
            release_id=release_id,
            retrieved_at=utc_iso(record.observed_from),
            content_hash=record.content_sha256,
            connector_version=connector_version,
            parser_version=record.parser_version,
            payload=record.parsed,
            crawl_run_id=crawl_run_id,
            published_at=record.asserted_valid_from,
            source_url=artifact.request_url,
            content_type=(
                artifact.response_headers.get("content-type")
                or artifact.response_headers.get("Content-Type")
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "source_key": self.source_key,
            "source_record_id": self.source_record_id,
            "record_type": self.record_type,
            "release_id": self.release_id,
            "retrieved_at": self.retrieved_at,
            "content_hash": self.content_hash,
            "connector_version": self.connector_version,
            "parser_version": self.parser_version,
            "payload": self.payload,
            "crawl_run_id": self.crawl_run_id,
            "published_at": self.published_at,
            "source_url": self.source_url,
            "content_type": self.content_type,
        }
