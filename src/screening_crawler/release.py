"""Validated, immutable, atomically published release bundle builder.

Every payload file is NDJSON (one record per line), declared in manifest["files"] with a role
from schemas/release-manifest.schema.json's enum, and cross-checked against a
checksums.sha256 ledger covering exactly the declared files -- nothing more, nothing less.
Mirrored byte-for-byte in screening-engine's ingestion contract (see that repo's
docs/ingestion.md); `tests/test_schema_sync.py` in both repos fails if they ever drift.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .assertions import AssertionState, PepAssertion
from .canonical import canonical_json_bytes, canonical_ndjson, sha256_bytes
from .connectors import SourceConfig
from .errors import ReleaseValidationError
from .field_inventory import FieldCoverage
from .ids import stable_id
from .model import Artifact, Snapshot, SnapshotState, SourceRecord, utc_iso
from .raw_record import RawRecord
from .storage import BlobStore
from .validation import validate_release_bundle

# Record kinds whose `parsed` payload references an already-captured, already-hashed blob (see
# Acquirer.capture_response/LocalBlobStore) that belongs in the release bundle itself, not just
# referenced by storage key -- e.g. gh_parliament's member_portrait records. A release is the
# only thing screening-engine's importer ever reads, so any binary this repo wants the engine to
# receive must be copied in here; the crawler's own `work/capture_store` never crosses that
# boundary. Keyed by record_kind so a future media-bearing record kind can opt in without
# touching every dataset that doesn't have one.
MEDIA_BLOB_RECORD_KINDS = frozenset({"member_portrait", "entity_image"})


@dataclass(frozen=True, slots=True)
class ReleaseVersions:
    release_schema_version: str
    crawler_version: str
    crawler_revision: str
    deterministic_id_method: str = "uuid5-namespaced-stable-id"


@dataclass(frozen=True, slots=True)
class ReleaseInput:
    datasets: tuple[SourceConfig, ...]
    snapshots: tuple[Snapshot, ...]
    source_records: tuple[SourceRecord, ...]
    field_coverages: dict[str, FieldCoverage]
    pep_assertions: tuple[PepAssertion, ...] = ()
    crawl_run_id: str | None = None
    # The same BlobStore `run.py` captured artifacts into during this run -- needed only when
    # `source_records` includes a MEDIA_BLOB_RECORD_KINDS record (e.g. gh_parliament's
    # member_portrait). None is fine (and simplest) for every dataset that never produces one.
    media_store: BlobStore | None = None


@dataclass(frozen=True, slots=True)
class _FileEntry:
    path: str
    role: str
    sha256: str
    size_bytes: int
    media_type: str
    datasets: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "role": self.role,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "media_type": self.media_type,
            "datasets": list(self.datasets),
        }


class ReleaseBuilder:
    def __init__(self, schema_root: Path, versions: ReleaseVersions) -> None:
        self.schema_root = schema_root
        self.versions = versions

    def build(
        self,
        release_input: ReleaseInput,
        *,
        output_root: Path,
        generated_at: datetime,
    ) -> Path:
        if not release_input.datasets:
            raise ReleaseValidationError("a release must contain at least one dataset")
        for snapshot in release_input.snapshots:
            snapshot.require_complete()
        if any(coverage.quarantined for coverage in release_input.field_coverages.values()):
            raise ReleaseValidationError("quarantined field coverage cannot be published")
        if any(item.state != AssertionState.PUBLISHED for item in release_input.pep_assertions):
            raise ReleaseValidationError(
                "only independently-reviewed, PUBLISHED assertions may enter a release"
            )
        source_keys = {item.key for item in release_input.datasets}
        if {item.source_key for item in release_input.snapshots} != source_keys:
            raise ReleaseValidationError("release must have snapshot coverage for every dataset")

        release_id = self._release_id(release_input)
        destination = output_root / release_id
        if destination.exists():
            raise FileExistsError(f"immutable release already exists: {destination}")
        output_root.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=f".{release_id}.", suffix=".staging", dir=output_root)
        )
        try:
            entries, published_snapshots, raw_record_rows = self._write_payload(
                staging, release_id, release_input
            )
            manifest, checksums_content = self._manifest(
                release_id, release_input, generated_at, entries, published_snapshots, raw_record_rows
            )
            self._write(staging / "manifest.json", canonical_json_bytes(manifest, newline=True))
            self._write(staging / "checksums.sha256", checksums_content)
            validate_release_bundle(staging, self.schema_root)
            self._fsync_tree(staging)
            os.replace(staging, destination)
            self._fsync_directory(output_root)
            return destination
        except Exception:
            self._remove_staging(staging)
            raise

    def _release_id(self, release_input: ReleaseInput) -> str:
        parts = [
            item.combined_manifest_sha256
            for item in sorted(release_input.snapshots, key=lambda item: item.source_key)
        ]
        return f"release-{stable_id('release', self.versions.release_schema_version, *parts)}"

    def _write_payload(
        self,
        root: Path,
        release_id: str,
        release_input: ReleaseInput,
    ) -> tuple[list[_FileEntry], list[Snapshot], list[dict[str, Any]]]:
        dataset_keys = tuple(sorted(item.key for item in release_input.datasets))
        entries: list[_FileEntry] = []
        dataset_by_key = {item.key: item for item in release_input.datasets}

        published_snapshots = [
            snapshot.transition(SnapshotState.PUBLISHED)
            for snapshot in sorted(release_input.snapshots, key=lambda item: item.source_key)
        ]
        snapshot_by_source = {snapshot.source_key: snapshot for snapshot in published_snapshots}

        artifacts = sorted(
            (artifact for snapshot in published_snapshots for artifact in snapshot.artifacts),
            key=lambda item: item.id,
        )
        artifact_by_id: dict[str, Artifact] = {artifact.id: artifact for artifact in artifacts}
        artifact_rows = [
            {
                "id": artifact.id,
                "snapshot_id": snapshot_by_source[artifact.source_key].id,
                "uri": artifact.request_url,
                "sha256": artifact.sha256,
                "media_type": (
                    artifact.response_headers.get("content-type")
                    or artifact.response_headers.get("Content-Type")
                    or "application/octet-stream"
                ),
                "size_bytes": artifact.byte_length,
                "acquired_at": utc_iso(artifact.retrieved_at),
                "request_metadata": {
                    "http_status": artifact.http_status,
                    "redirect_chain": [hop.to_dict() for hop in artifact.redirects],
                    "publisher_publication_date": artifact.publisher_publication_date,
                    "crawler_version": artifact.crawler_version,
                    "parser_version": artifact.parser_version,
                    "runtime_version": artifact.runtime_version,
                    "distribution_restriction": (
                        dataset_by_key[artifact.source_key].distribution_restriction.value
                    ),
                    "storage_key": artifact.storage_key,
                },
            }
            for artifact in artifacts
        ]
        entries.append(
            self._write_ndjson(root, "artifacts.ndjson", "artifacts", artifact_rows, dataset_keys)
        )

        records = sorted(release_input.source_records, key=lambda item: item.id)
        record_rows = [
            {
                **{
                    key: value
                    for key, value in record.to_dict().items()
                    if key not in {"source_key", "publisher_native_key"}
                },
                "dataset_key": record.source_key,
                "source_record_key": record.publisher_native_key,
            }
            for record in records
        ]
        entries.append(
            self._write_ndjson(
                root, "source_records.ndjson", "source_records", record_rows, dataset_keys
            )
        )

        extent_rows = [
            {**extent.to_dict(record.id)}
            for record in records
            for extent in sorted(record.extents, key=lambda item: item.ordinal)
        ]
        # screening-engine's importer hard-requires the source_record_extents role to be
        # present on every release even when no dataset in it uses extents -- an empty NDJSON
        # file satisfies that, so this is never conditional on extent_rows being non-empty.
        entries.append(
            self._write_ndjson(
                root, "source_record_extents.ndjson", "source_record_extents", extent_rows, dataset_keys
            )
        )

        raw_records = [
            RawRecord.from_source_record(
                record,
                release_id=release_id,
                connector_version=self.versions.crawler_version,
                artifact_by_id=artifact_by_id,
                crawl_run_id=release_input.crawl_run_id,
            )
            for record in records
        ]
        raw_record_rows = [
            {**raw.to_dict(), "dataset_key": raw.source_key} for raw in raw_records
        ]
        entries.append(
            self._write_ndjson(
                root, "raw_records.ndjson", "raw_records", raw_record_rows, dataset_keys
            )
        )

        entries.extend(self._write_media_blobs(root, records, release_input, dataset_keys))

        coverage_rows = []
        for dataset_key, coverage in sorted(release_input.field_coverages.items()):
            for path, stats in sorted(coverage.paths.items()):
                coverage_rows.append(
                    {
                        "dataset_key": dataset_key,
                        "field_path": path,
                        "disposition": stats["disposition"],
                        "observed_count": stats["present_records"],
                        "null_count": coverage.record_count - stats["present_records"],
                        "enum_values": stats["observed_values"] or None,
                    }
                )
        entries.append(
            self._write_ndjson(
                root, "field_coverage.ndjson", "field_coverage", coverage_rows, dataset_keys
            )
        )

        report_rows = [
            {
                "dataset_key": dataset_key,
                "valid": not coverage.quarantined,
                "findings": [finding.to_dict() for finding in coverage.findings],
                "controls": {
                    "snapshot_completeness": "passed",
                    "field_accounting": "passed",
                    "deterministic_serialization": "passed",
                    "schema_validation": "passed",
                },
            }
            for dataset_key, coverage in sorted(release_input.field_coverages.items())
        ]
        entries.append(
            self._write_ndjson(
                root, "validation_report.ndjson", "validation_report", report_rows, dataset_keys
            )
        )

        assertions = sorted(release_input.pep_assertions, key=lambda item: item.id)
        if assertions:
            assertion_rows = [
                {**item.to_dict(), "dataset_key": dataset_keys[0]} for item in assertions
            ]
            entries.append(
                self._write_ndjson(
                    root, "pep_assertions.ndjson", "pep_assertions", assertion_rows, dataset_keys
                )
            )

        return entries, published_snapshots, raw_record_rows

    def _write_media_blobs(
        self,
        root: Path,
        records: list[SourceRecord],
        release_input: ReleaseInput,
        dataset_keys: tuple[str, ...],
    ) -> list[_FileEntry]:
        """Copy the actual bytes for every MEDIA_BLOB_RECORD_KINDS record into
        `media/<storage_key>` inside the release bundle, declared with role `media_blobs`.
        Additive: a release with no such record produces no media/ directory and no entries at
        all -- every existing dataset's release shape is completely unaffected."""
        media_records = [record for record in records if record.record_kind in MEDIA_BLOB_RECORD_KINDS]
        if not media_records:
            return []
        if release_input.media_store is None:
            raise ReleaseValidationError(
                f"{len(media_records)} media-bearing record(s) present but no media_store was "
                "supplied to ReleaseInput"
            )
        store = release_input.media_store
        entries: list[_FileEntry] = []
        written: set[str] = set()
        for record in sorted(media_records, key=lambda item: item.id):
            storage_key = record.parsed.get("image_storage_key")
            expected_sha256 = record.parsed.get("image_sha256")
            mime_type = record.parsed.get("mime_type", "application/octet-stream")
            if not isinstance(storage_key, str) or not isinstance(expected_sha256, str):
                raise ReleaseValidationError(
                    f"media record {record.id} is missing image_storage_key/image_sha256"
                )
            if storage_key in written:  # the same portrait can be a target for at most one
                continue  # member per run; this guards idempotent re-release construction only
            body = store.get(storage_key)
            digest = sha256_bytes(body)
            if digest != expected_sha256:
                raise ReleaseValidationError(
                    f"media blob for {record.id} does not match its recorded content_hash"
                )
            relative_path = f"media/{storage_key}"
            destination = root / relative_path
            destination.parent.mkdir(parents=True, exist_ok=True)
            self._write(destination, body)
            entries.append(
                _FileEntry(
                    path=relative_path,
                    role="media_blobs",
                    sha256=digest,
                    size_bytes=len(body),
                    media_type=str(mime_type),
                    datasets=dataset_keys,
                )
            )
            written.add(storage_key)
        return entries

    def _write_ndjson(
        self,
        root: Path,
        filename: str,
        role: str,
        rows: list[dict[str, Any]],
        dataset_keys: tuple[str, ...],
    ) -> _FileEntry:
        content = canonical_ndjson(rows)
        self._write(root / filename, content)
        return _FileEntry(
            path=filename,
            role=role,
            sha256=sha256_bytes(content),
            size_bytes=len(content),
            media_type="application/x-ndjson",
            datasets=dataset_keys,
        )

    def _manifest(
        self,
        release_id: str,
        release_input: ReleaseInput,
        generated_at: datetime,
        entries: list[_FileEntry],
        published_snapshots: list[Snapshot],
        raw_record_rows: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], bytes]:
        dataset_by_key = {item.key: item for item in release_input.datasets}
        record_counts = {key: 0 for key in dataset_by_key}
        for row in raw_record_rows:
            record_counts[row["dataset_key"]] += 1

        snapshot_by_source = {snapshot.source_key: snapshot for snapshot in published_snapshots}
        publication_dates: dict[str, str | None] = {}
        for snapshot in published_snapshots:
            dates = sorted(
                {
                    artifact.publisher_publication_date
                    for artifact in snapshot.artifacts
                    if artifact.publisher_publication_date is not None
                }
            )
            publication_dates[snapshot.source_key] = dates[-1] if dates else None

        ledger_lines = [f"{entry.sha256}  {entry.path}" for entry in sorted(entries, key=lambda e: e.path)]
        checksums_content = ("\n".join(ledger_lines) + "\n").encode("ascii") if ledger_lines else b""
        checksums_entry = _FileEntry(
            path="checksums.sha256",
            role="checksums",
            sha256=sha256_bytes(checksums_content),
            size_bytes=len(checksums_content),
            media_type="text/plain",
            datasets=tuple(sorted(dataset_by_key)),
        )
        all_entries = [*entries, checksums_entry]

        manifest = {
            "release_id": release_id,
            "release_schema_version": self.versions.release_schema_version,
            "status": "PUBLISHED",
            "generated_at": utc_iso(generated_at),
            "crawler_version": self.versions.crawler_version,
            "crawler_revision": self.versions.crawler_revision,
            "deterministic_id_method": self.versions.deterministic_id_method,
            "datasets": [
                {
                    "key": key,
                    "version": snapshot_by_source[key].combined_manifest_sha256,
                    "record_count": record_counts[key],
                    "publication_date": publication_dates.get(key),
                    "freshness_checked_at": utc_iso(generated_at),
                }
                for key in sorted(dataset_by_key)
            ],
            "snapshots": [self._snapshot_dict(snapshot) for snapshot in published_snapshots],
            "files": [entry.to_dict() for entry in all_entries],
        }
        return manifest, checksums_content

    @staticmethod
    def _snapshot_dict(snapshot: Snapshot) -> dict[str, Any]:
        return {
            "id": snapshot.id,
            "dataset_key": snapshot.source_key,
            "state": snapshot.state.value,
            "combined_manifest_sha256": snapshot.combined_manifest_sha256,
            "completeness_evidence": (
                snapshot.completeness_evidence.to_dict()
                if snapshot.completeness_evidence
                else None
            ),
        }

    @staticmethod
    def _write(path: Path, content: bytes) -> None:
        with path.open("xb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _fsync_tree(self, root: Path) -> None:
        for directory in sorted((path for path in root.rglob("*") if path.is_dir()), reverse=True):
            self._fsync_directory(directory)
        self._fsync_directory(root)

    @staticmethod
    def _remove_staging(root: Path) -> None:
        if not root.exists():
            return
        for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
            if path.is_file():
                path.unlink()
            elif path.is_dir():
                path.rmdir()
        root.rmdir()
