# Releases and provenance

The release bundle is the only supported interface between this public crawler and
`screening-engine`. This document describes what `ReleaseBuilder`
(`src/screening_crawler/release.py`) actually emits and `validate_release_bundle`
(`src/screening_crawler/validation.py`) actually checks. Someone reading only this document should
be able to predict every file in a real bundle correctly.

## Bundle layout

```text
release-<content-derived-id>/
  manifest.json
  artifacts.ndjson
  source_records.ndjson
  source_record_extents.ndjson
  raw_records.ndjson
  field_coverage.ndjson
  validation_report.ndjson
  pep_assertions.ndjson          only when the release includes PUBLISHED PEP assertions
  checksums.sha256
```

Every file except `manifest.json` and `checksums.sha256` is NDJSON: one canonical JSON object per
line, sorted keys, no insignificant whitespace, one LF per row (`canonical_ndjson`).

**Every file above `pep_assertions.ndjson` is written unconditionally, every time**, even when
empty — including `source_record_extents.ndjson`: `screening-engine`'s ingestion boundary
hard-requires the `source_record_extents` role to be present on every release regardless of
whether any dataset in it actually uses extents. `pep_assertions.ndjson` is the one genuinely
conditional file, written only when `ReleaseInput.pep_assertions` is non-empty.

There is no `entities.ndjson` or `projection_statements.ndjson` — those were the old FollowTheMoney
projection output, removed when the projection step moved to `screening-engine` (see
[docs/architecture.md](architecture.md)). `raw_records.ndjson` is what replaced them: one
`RawRecord` per source record, publisher-native `payload` unchanged (see
[docs/raw-record-contract.md](raw-record-contract.md)).

## Per-file roles and row shapes

Every file is declared in `manifest["files"]` with a `role` (from
`schemas/release-manifest.schema.json`'s `files[].role` enum), a `sha256`, `size_bytes`, a
`media_type`, and the `datasets` it covers. The role, not the filename, is what a consumer should
key off of — `validate_release_bundle` does.

| File | Role | Row shape (NDJSON fields) |
|---|---|---|
| `artifacts.ndjson` | `artifacts` | `id`, `snapshot_id`, `uri`, `sha256`, `media_type`, `size_bytes`, `acquired_at`, `request_metadata` (`http_status`, `redirect_chain`, `publisher_publication_date`, `crawler_version`, `parser_version`, `runtime_version`, `distribution_restriction`, `storage_key`) |
| `source_records.ndjson` | `source_records` | `SourceRecord.to_dict()` fields, with two renames from the Python attribute names: `source_key` -> **`dataset_key`**, `publisher_native_key` -> **`source_record_key`** |
| `source_record_extents.ndjson` | `source_record_extents` | `SourceRecordExtent.to_dict()` fields, unchanged |
| `raw_records.ndjson` | `raw_records` | `RawRecord.to_dict()` fields plus an added **`dataset_key`** (`= source_key`) — see [docs/raw-record-contract.md](raw-record-contract.md) for the full field list |
| `field_coverage.ndjson` | `field_coverage` | `dataset_key`, `field_path`, `disposition`, `observed_count`, `null_count`, `enum_values` |
| `validation_report.ndjson` | `validation_report` | `dataset_key`, `valid` (bool), `findings`, `controls` |
| `pep_assertions.ndjson` | `pep_assertions` | `PepAssertion.to_dict()` fields (unchanged), plus an added `dataset_key` |
| `checksums.sha256` | `checksums` | not NDJSON — see below |

All renames are in the **serialized dict output only**. The Python dataclass field names
(`SourceRecord.source_key`, etc.) are unchanged and still used internally as identity/sort keys
throughout `pep.py`/`release.py` — do not "fix" those to match the file output, they're not the
same thing.

`pep_assertions.ndjson` rows: every row must have `state: PUBLISHED` with `reviewed_by` distinct
from `asserted_by`, and its `id` must equal some `source_records.ndjson` row's
**`source_record_key`**. `validate_release_bundle` enforces all three, plus schema conformance
against `schemas/pep-assertion.schema.json` (validated with `dataset_key` stripped first, since
that key isn't part of the shared schema).

## Manifest

`manifest.json` conforms to `schemas/release-manifest.schema.json`. Top-level fields:

- `release_id`, `release_schema_version` (currently `"2.0"`), `status` (always the literal
  `"PUBLISHED"` — an unpublished bundle never exists on disk, per the atomic-publish design),
  `generated_at`
- `crawler_version`, `crawler_revision` (the real checked-out `git rev-parse HEAD`, 7-64 hex
  characters — `cli.py`'s `_git_revision()` reads it fresh per release rather than pinning a
  stale constant), `deterministic_id_method` (currently always
  `"uuid5-namespaced-stable-id"`)
- `datasets[]`: one entry per dataset in the release — `key`, `version` (the dataset's
  snapshot's `combined_manifest_sha256`), `record_count`, `publication_date`,
  `freshness_checked_at`
- `snapshots[]`: embedded snapshot data — `id`, `dataset_key`, `state`,
  `combined_manifest_sha256`, `completeness_evidence`
- `files[]`: one entry per file in the bundle (including `checksums.sha256` itself) — `path`,
  `role`, `sha256`, `size_bytes`, `media_type`, `datasets`

There is no `ftm_schema_version`, `mapping_version`, or `normalization_version` — those tracked the
old FollowTheMoney projection step, which no longer exists in this repository (see
[docs/architecture.md](architecture.md)). `RawRecord.parser_version` still carries per-record
parser provenance; `record_count` replaces the old `entity_count`/`source_record_count`/
`projection_statement_count` triple with the one count that's actually meaningful now.

`checksums.sha256` covers every file in `files[]` except itself, one line each: lowercase SHA-256,
two spaces, a relative POSIX path, LF-terminated, ASCII. `validate_release_bundle` rejects missing,
additional, duplicated, or mismatched entries, and independently re-hashes every declared file
rather than trusting the manifest's own `sha256`/`size_bytes` fields.

## Canonical form

- encoding: UTF-8
- JSON key order: lexicographic
- NDJSON row order: stable object ID
- whitespace: no insignificant whitespace
- newline: one LF after `manifest.json` and after each NDJSON row
- numbers: finite JSON numbers only
- versions: schema and serializer dependencies pinned by the build environment

Regeneration is accepted only when rebuilding a release from the same retained Layer 0 artifacts at
the same pinned `parser_version` yields identical `raw_records.ndjson` content — this is what
every dataset's `test_regeneration_is_deterministic` test asserts.

## Provenance chain

Every `RawRecord` carries the full chain from publisher bytes to published release without any
step summarizing it away:

```text
Artifact (raw bytes, sha256, acquired_at, crawler/parser/runtime versions)
  -> SourceRecord (parsed native payload, content hash, artifact_ids)
    -> RawRecord (+ release_id, crawl_run_id, retrieved_at, source_url, content_type)
      -> raw_records.ndjson row in a published, checksummed release
```

`screening-engine`'s own provenance model (per-fact source/record/crawl-run/release/field
attribution — see that repo's `docs/decisions/` for the ADR) is built on top of this chain, not a
replacement for it: this repo's job stops at proving what the publisher said and when; the
engine's job is proving which of its own derived facts trace back to which piece of it.

## Verifying against screening-engine

A real `build-fixture-release` bundle from this repo can be built offline and checked against
`screening-engine`'s own ingestion contract without a live database:

```sh
# 1. Build a release from this repo (offline, no network needed):
.venv/bin/screening-crawler build-fixture-release --work /tmp/w --output /tmp/o
```

See `screening-engine`'s own `docs/ingestion.md` for the corresponding verification step on that
side. This requires a local sibling checkout of `screening-engine` (expected dev layout: both
repos cloned side by side) — it is not something this repo's own test suite or CI can do alone.

## Changing the contract

`schemas/release-manifest.schema.json` and `schemas/raw-record.schema.json` are not imported or
submoduled between the two repos — each repo carries its own copy, and nothing stops them from
silently drifting apart. **A change to either is never safe to land in only one repo.** If you
change one here:

1. Edit the schema in this repo.
2. Run `pytest tests/test_schema_sync.py`. It compares this repo's copy byte-for-byte against a
   sibling `screening-engine` checkout's copy, and skips gracefully if no sibling checkout is
   present locally — it is a local drift guard, not a CI dependency between the repos.
3. Copy the changed file into `screening-engine`'s `schemas/` directory.
4. Open a note or PR in `screening-engine` too. Neither repo's CI checks out the other, so nothing
   will catch a one-sided change automatically except the local `test_schema_sync.py` guard, and
   only for whoever happens to run it with both repos checked out.

## Importer obligations

**This repo's own `validate_release_bundle`** runs before every release is published, and checks
things a generic importer reasonably wouldn't: every projection... (there is no projection anymore
— this now means every `RawRecord` references a real, declared source record and artifact, per
`raw-record.schema.json`, and every `pep_assertions.ndjson` row references a real
`source_records.ndjson` row).

**`screening-engine`'s ingestion boundary** independently re-verifies the same bundle before any
database write — manifest schema conformance, checksum/size re-verification against actual bytes
on disk, per-dataset `record_count` matching what's actually in `raw_records.ndjson`, and rejection
of any release with a `quarantined` field-coverage row. See that repo's `docs/ingestion.md` for the
exact list on that side.

Import itself must be transactional, and must never treat a filesystem path as permission for
direct database access from this repo's side — the two repos share a contract, not a connection.
