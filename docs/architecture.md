# Architecture and decisions

## Responsibility boundary

This repository answers exactly one question: **what did a source publish, and when.** It
terminates at a validated, immutable release bundle of `RawRecord`s
([docs/raw-record-contract.md](raw-record-contract.md)). `screening-engine` is the only consumer:
it ingests the bundle over its ingestion API, does entity resolution, classifies PEP status,
interprets sanctions designations, builds the Knowledge Layer, indexes Elasticsearch, and runs
Yente. There is no database client dependency, no FollowTheMoney/entity-projection code, and no
registry-connection configuration in this repository. The full rationale is
[docs/decisions/crawler-engine-boundary.md](decisions/crawler-engine-boundary.md).

## Data and release flow

1. A deployment-supplied transport returns a response envelope and exact body bytes.
2. `Acquirer` calculates SHA-256, writes the body to content-addressed storage, and records
   transport, version, time, and distribution metadata.
3. `SnapshotAssembler` binds one or more artifacts and requires explicit completeness evidence.
4. A versioned parser (`Connector.parser`) reads retained artifacts and emits source-native
   `SourceRecord`s. It never claims reserialized XML is byte-identical to the original.
5. Field accounting compares every observed leaf path, type, enumeration, cardinality, and
   coverage against `fields.yml`. Safety findings quarantine (see
   [docs/field-inventory.md](field-inventory.md)).
6. Each `SourceRecord` is wrapped into a `RawRecord` — publisher-native `payload`, unchanged, plus
   acquisition/release provenance. No mapping, no projection, no entity schema.
7. `record_diff.diff_raw_records` compares the new `RawRecord`s against the previous release's,
   keyed by `(record_type, source_record_id) -> content_hash`, and
   `evaluate_statistical_gate` quarantines a catastrophic shrink instead of publishing it.
8. The release builder stages all files, writes checksums, validates the bundle, and atomically
   promotes one immutable directory.

## Architecture decisions

### Layer 0 remains authoritative

Publishers issue bytes, not parsed dictionaries. The raw body is retained without newline
normalization, decompression replacement, XML reserialization, or character conversion. Parsed
representations can be regenerated when parser knowledge improves.

### Content-addressed storage is abstract

Core code depends on `BlobStore`. `LocalBlobStore` supplies one safe first deployment and
`MemoryBlobStore` supplies tests. A private object-store backend can implement the same verified
put/get/exists contract without changing acquisition, parsing, or releases.

### Completeness is evidence, not inference

Parse success and record count do not prove a paginated or multipart source is complete. State
transition guards enforce this independently of individual connectors.

### Publisher keys define source identity

Source record IDs derive from source key, record kind, and publisher-native key — never random
values, never name similarity. `RawRecord.event_id` (`ids.py::source_record_id`) is deterministic
from `(source_key, snapshot_id, record_kind, native_key)`, and `snapshot_id` is itself
content-addressed from the raw fetched bytes (`model.py::Snapshot.assemble`) — so re-fetching
byte-identical content produces the *same* `event_id` again, while a genuine publisher change
produces a new one. `source_record_id` (the publisher-native key alone) stays stable across both
cases — the engine's identity layer, not this repo, is what recognizes "this is the same
real-world record" once native keys or content genuinely change across releases.

### The crawler emits facts about publication, never entities

Earlier revisions of this repository ran a "Layer 2" pure `Projector` that turned each
`SourceRecord` into a FollowTheMoney entity with property-level provenance
(`ProjectionStatement`). That step, and the per-dataset `*ProjectionProfileV1` classes, were
removed: entity/schema modeling is semantic interpretation, and semantic interpretation belongs to
`screening-engine`'s Knowledge Layer, not to a repo whose job is "what did the source say." A
`RawRecord`'s `payload` is the same native dict a `SourceRecord.parsed` always was — nothing was
lost, the transformation step was simply deleted rather than relocated, because relocating it
into `screening-engine` means it can finally be shared across every source's normalizer instead of
being duplicated per connector.

### Publication is atomic and immutable

The final release path appears only after validation, file and directory fsync, and
same-filesystem rename. Existing release IDs are never overwritten. `screening-engine` must still
verify checksums and schema before import.

### Restricted data stays restricted

Manual receipts create restricted artifacts. Distribution restrictions propagate to the release
manifest. Entitlement and redistribution enforcement belong to the private importer and runtime;
public CI prevents generated or restricted data from entering this repository.

### Crawler toolkit is bespoke, not `zavod`

No `zavod` dependency exists in this repository; `pyproject.toml` declares only `jsonschema` and
`PyYAML`, and every acquisition, parsing, field-accounting, and release-building primitive is
implemented directly in `screening_crawler`. This is a deliberate divergence: the field-disposition
quarantine gates, the PEP assertion lifecycle, and the atomic immutable release bundle this
platform requires go beyond what `zavod` provides out of the box, and building them directly
avoided adapting or forking an external framework to get there.

### PEP-shaped sources get their own connector contract, not `Connector`

A human-assembled PEP source (see [docs/adding-a-source.md](adding-a-source.md) and the Ghana PEP
register datasets) is a genuinely different shape from every machine-published source: its
`payload` needs to carry linked person/position/occupancy fields, and its "artifact" is not
fetched over HTTP at all. PEP-shaped datasets implement `pep.PepConnector` instead of
`connectors.Connector`, loaded through `pep.load_pep_connector` instead of
`connectors.load_connector`, and run through `pipeline.process_pep_snapshot` instead of
`pipeline.process_snapshot`. Capture, snapshot assembly, field accounting, and release publication
are exactly the same machinery either way — only the parser differs, because the underlying data
genuinely does.

A PEP source's "artifact" is a reviewed intake file (`datasets/<key>/intake/current.yml`)
maintained through an external dual-review process, captured and built into a release with
`screening-crawler build-pep-release <key>`. The parser is the enforcement point for the review
gate — it replays each entry's `DRAFT -> EVIDENCED -> REVIEWED -> PUBLISHED` transition sequence
(`assertions.PepAssertion`) and only ever emits a record for an entry that reaches `PUBLISHED`
with a reviewer distinct from the asserter.

### Live crawler run engine

Every machine-published source with a confirmed `base_url` runs through one common engine,
`screening_crawler.run.run_source` (invoked via `crawler crawl <key>` / `crawler crawl --all` /
`crawler crawl-due`), rather than each source reimplementing acquisition, retry, and publication.
It provides an explicit run lifecycle state machine (`SCHEDULED -> FETCHING -> FETCHED -> PARSING
-> VALIDATING -> DIFFING -> READY -> PUBLISHED`, with `UNCHANGED` and several distinct
failure/quarantine terminal states — see `run.py`'s `RunState`), local JSON run-record persistence
(`CrawlRunStore`, `runs/<source_key>/<run_id>.json`), `fcntl`-based duplicate-run locking
(`locking.py`), a last-successful-release pointer per source (`output/.pointers/`) used both to
seed conditional-HTTP headers and to look up the previous release for diffing, and deterministic
process exit codes so a systemd timer or cron caller can distinguish success, unchanged,
quarantine, and hard failure without parsing output.

Adding source #10 through this engine is "point a new connector/`metadata.yml` at `run_source`",
not a new run loop — the only source-specific inputs are the `Connector` and its
`base_url`/`anomaly_threshold`. See [docs/scheduling.md](scheduling.md) for how `crawl-due`
decides what's due and stages priority.

### Release-to-release diff engine (`record_diff.py`)

`diff_raw_records()` classifies every `RawRecord` across two releases as added, amended, or
removed, keyed by `(record_type, source_record_id)` with content-hash comparison — it deliberately
retains only `{key: content_hash}` pairs, never full payloads, so memory scales with the number of
distinct keys, not total record volume
(`tests/test_record_diff.py::test_diff_memory_scales_with_unique_key_count_not_payload_size`
proves this with `tracemalloc` rather than asserting it in prose). `evaluate_statistical_gate()`
raises `CatastrophicChangeDetected` when a release's record count collapses past a source's
configured `anomaly_threshold`, and the run engine quarantines instead of publishing. This is a
different diff from anything `screening-engine` computes at promotion time — it runs pre-publish,
inside this repository, over this repository's own two releases.

### The `crawl_run.json` sidecar: how crawl-run provenance crosses the repo boundary

The crawler holds no database credentials, by design — so crawl-run history (HTTP status,
timings, the full state-transition sequence, self-reported diff summary) cannot be written to
`screening-engine`'s database directly. Instead, `run_source` writes a `crawl_run.json` file into
the finished release directory, deliberately **outside** `manifest["files"]` and the
checksum-verified release contract: the release verifier never looks at it and cannot be affected
by its presence or absence. `screening-engine`'s ingestion API records `crawl_run_id`
(`RawRecord.crawl_run_id`) per record it accepts, so provenance survives the boundary through the
contract, not by trusting this sidecar file's contents outright.

## Operational status

Every run records its own traffic (`metering.py`, on the run record as `traffic`): requests,
bytes in and out at the HTTP layer, response codes by class, failed attempts, and the time spent
waiting for a website's turn and for its answers, per website. After every `crawl-due` or
`crawl` pass the crawler writes `<work>/status.json` (`crawler_status.py`; `screening-crawler
status` prints it): when it was written, each source's last run, failure streak and whether it is
due, the websites the sources use with their pause and robots.txt state, and the last day's
traffic. The screening engine's importer shares the work folder and forwards the file and the
run records to the engine's admin area; the crawler itself never calls the engine.

## Retention

`screening-crawler prune` (`retention.py`; a dry run without `--apply`) keeps the disk to what is
needed. A release is removed once every source it carries has a pointer to a newer release
published at least an hour earlier: the current release of each source always stays (the next
run diffs against it and the importer imports it), and a release just published, before its
pointer is written, is newer and never touched. Downloaded originals in `<work>/capture_store`
older than the retention period (90 days by default) are removed unless a kept release names
them: its artifacts, and the media images its records point at, which the next release copies
from the store. Staging folders and unreadable releases are left alone.

## Scaling properties

Parsers receive artifacts independently and can use streaming APIs. Local storage hashes and
paths support idempotent retries and byte-level duplicate suppression. Record content hashes
support incremental comparisons — the diff engine's memory footprint scales with the batch of
records compared, not the whole dataset (see `record_diff.py` above). Deterministic sorting occurs
only at release serialization boundaries, so acquisition and parsing can later run horizontally
while output remains stable. ZIP and gzip decoding is bounded. Object storage and worker
scheduling are interfaces rather than mandatory distributed infrastructure.

Evaluation metrics a scheduler/operator should watch: fetch duration, records produced, bytes
fetched, unchanged-run rate, parse failures, quarantines per source — see
[docs/testing-and-evaluation.md](testing-and-evaluation.md). Metrics must use source and snapshot
identifiers, never personal names or identifiers.

## System invariants

Enforced by the code listed, checked by `tests/test_architecture_boundary.py` (static,
AST-based — parses real imports and `pyproject.toml`, not a raw grep):

- This repo holds no database or search-index credentials, dependency, or import — it cannot
  activate a release, write to Elasticsearch, or control a production alias even by accident.
- No source file references `screening-current`/`screening-current-entities` by name — there
  is no legitimate reason for this repo to know them.
- Releases are immutable once published — content-addressed release IDs, atomic
  same-filesystem rename, existing release IDs never overwritten
  (`test_release_publication_is_immutable`).
- A published crawl run's `crawl_run.json` sidecar carries `release_manifest_sha256`, computed
  from the real on-disk manifest.json bytes after publication — the mechanism
  `screening-engine`'s ingestion API uses to prove ingested provenance actually belongs to the
  release it claims to (not just a matching release_id string).
- `run_id` is a true `uuid4()` (a process event), never content-derived — unlike every other
  ID in this system, which is deterministic by design.
- A run only ever reaches `PUBLISHED` after `READY`, which only follows a passing statistical
  gate — `QUARANTINED` and the `*_FAILED` states are all terminal; nothing transitions out of
  them except a brand new run.
