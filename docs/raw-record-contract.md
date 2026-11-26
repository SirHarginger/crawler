# RawRecord contract

`RawRecord` (`src/screening_crawler/raw_record.py`) is the single shape every dataset in this
repository produces — machine-crawled or PEP-shaped intake alike. It is the one thing this repo
hands across the crawler/engine boundary: everything upstream of it (acquisition, parsing, field
accounting) is this repo's business; everything downstream (identity, PEP classification, sanctions
interpretation, entity resolution) is `screening-engine`'s.

## Fields

| Field | Type | Meaning |
|---|---|---|
| `event_id` | `str` | Deterministic ID, `(source_key, snapshot_id, record_kind, native_key)` — see [docs/architecture.md](architecture.md)'s "Publisher keys define source identity". |
| `source_key` | `str` | The `SourceConfig.key` that produced this record. |
| `source_record_id` | `str` | The publisher's own native key for the record — never a random or crawler-assigned value. |
| `record_type` | `str` | The record kind as the parser classified it (e.g. `individual`, `entity`, `occupancy`). |
| `crawl_run_id` | `str \| None` | The `CrawlRun.run_id` that produced this record, when built through the run engine (`None` for `build-fixture-release`/`build-pep-release`, which don't go through `run_source`). |
| `release_id` | `str` | The release this record was published in. |
| `retrieved_at` | `str` | ISO-8601 UTC timestamp of acquisition. |
| `published_at` | `str \| None` | The publisher's own asserted validity/publication date, when the parser could determine one — distinct from `retrieved_at`. |
| `source_url` | `str \| None` | The exact URL fetched. |
| `content_type` | `str \| None` | The response's `Content-Type`, when the transport captured one. |
| `content_hash` | `str` | SHA-256 of the record's native parsed content — what `record_diff.py` keys change-detection on. |
| `connector_version` | `str` | This repo's own `__version__` at build time. |
| `parser_version` | `str` | The specific parser's version — bumped whenever byte-to-record behavior changes (see [docs/versioning.md](versioning.md)). |
| `payload` | `dict[str, Any]` | The parser's full native dict, verbatim — nothing summarized, renamed, or pre-interpreted away. |

`RawRecord.from_source_record()` builds one from an already-parsed `SourceRecord` plus release
context; `to_dict()` is the exact shape serialized into `raw_records.ndjson` (see
[docs/releases-and-provenance.md](releases-and-provenance.md)).

## Why `payload` is never summarized

Earlier revisions of this repository ran a projection step here that turned `payload` into a
FollowTheMoney entity before publication. `RawRecord.payload` deliberately carries the same native
dict a `SourceRecord.parsed` always was, untouched — the engine's normalizers, not this repo,
decide what fields matter for PEP classification, sanctions interpretation, or entity properties.
This is what lets a new engine-side normalizer be written and iterated on without re-crawling or
re-parsing anything: the full source-native data was already captured and released.

## Mirrored across repositories

This shape is mirrored byte-for-byte in `screening-engine`'s own ingestion contract module, the
same way `schemas/release-manifest.schema.json` is. `tests/test_schema_sync.py` (in both repos)
compares the shared schema files and fails if they've silently drifted when a sibling checkout is
present — see [docs/releases-and-provenance.md](releases-and-provenance.md)'s "Changing the
contract" section for the procedure to follow when this contract itself needs to change.

`schemas/raw-record.schema.json` is the JSON Schema counterpart, used by
`validate_release_bundle` to check every row of `raw_records.ndjson`; its required fields are
`event_id`, `source_key`, `source_record_id`, `record_type`, `release_id`, `retrieved_at`,
`content_hash`, `connector_version`, `parser_version`, and `payload`.
