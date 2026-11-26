# Testing and evaluation

## Running the suite

```sh
python -m ruff check .
python -m mypy src datasets
python -m pytest tests -q
python tools/check_public_repo.py
```

All four must be green. Tests run only against committed synthetic fixtures — no network, no real
data. `mypy` is scoped to `src datasets` (not `tests`) — see [docs/versioning.md](versioning.md)
and each dataset's `crawler.py` for why the source tree, not the test tree, is where type
correctness is enforced strictly.

## What each layer's tests cover

| Layer | Test file(s) | Covers |
|---|---|---|
| `SourceConfig` | `test_datasets_registry.py` | Loading, `.validate()`'s enum/range checks, `can_establish_canonical_fact`. |
| Connector parsing | `test_eu_fsf.py`, `test_ofac_sdn.py`, `test_ofac_consolidated.py`, `test_gb_ofsi.py`, `test_gh_parliament.py`, `test_gh_pep_datasets.py` | Per-dataset parser correctness against synthetic fixtures — native payload fields, not projected properties. |
| Field accounting | `test_field_accounting.py` | Quarantine on unknown path/enum, safety-critical drift, coverage findings. |
| Conditional fetch / run engine | `test_run_engine.py` | Full lifecycle against a loopback HTTP server: first-crawl-publishes, ETag-matched `UNCHANGED`, catastrophic-shrink quarantine, duplicate-run lock rejection, fetch-failure terminal state, error-message credential redaction. |
| Connector failure isolation | `test_cli_reference_ops.py::test_crawl_all_isolates_one_sources_unexpected_bug_from_the_rest` | A synthetic bug in one source during `--all` never stops the batch — see [docs/connectors.md](connectors.md). |
| `RawRecord` contract | `test_release.py::test_raw_records_carry_the_release_id_and_native_payload` | Every row carries the release ID and the full untouched native payload. |
| Release construction | `test_release.py` | Contract files present, checksums valid, immutability, tampering rejected, manifest counts match payload, restricted-dataset propagation. |
| `crawl-due` scheduling | `test_cli_crawl.py`, `test_cli_reference_ops.py` | CLI-level crawl/list/inspect/compare round trips against a loopback server. |
| Large-record batching / diff memory | `test_record_diff.py::test_diff_memory_scales_with_unique_key_count_not_payload_size` | `tracemalloc`-based proof that diff memory scales with the number of distinct record keys, not total payload size — see [docs/architecture.md](architecture.md)'s diff-engine section. |
| PEP assertion lifecycle | `test_assertions.py`, `test_gh_parliament.py`, `test_gh_pep_datasets.py` | `DRAFT -> EVIDENCED -> REVIEWED -> PUBLISHED`, self-review rejection, correction history. |
| Architecture boundary | `test_architecture_boundary.py` | Static, AST-based — no database/search-index import or credential anywhere in this repo. |
| Cross-repo schema sync | `test_schema_sync.py` | `release-manifest.schema.json`/`raw-record.schema.json` byte-identical to a sibling `screening-engine` checkout, when present. |
| Public/private boundary | `tools/check_public_repo.py` | No generated data, captured publisher output, or credentials tracked in this repo. |

## Evaluation metrics

This repo does not build a monitoring platform — these are the numbers worth watching from
`crawler list-runs` / `crawler inspect-run` / `crawler source-health` output, and from
`manifest.json`/`crawl_run.json` after a batch:

- **Fetch duration** — `CrawlRun` transition timestamps, `FETCHING` -> `FETCHED`.
- **Records produced** — `CrawlRun.records_produced`, `manifest["datasets"][].record_count`.
- **Bytes fetched** — `CrawlRun.byte_size`.
- **Unchanged-run rate** — fraction of `crawl-due` invocations per source landing in `UNCHANGED`
  (a healthy signal for `etag_last_modified`/`content_hash` sources; a persistently `0%` rate on a
  `conditional_polling` source may mean the publisher isn't honoring conditional GET).
- **Parse failures** — `CrawlRun.state == "PARSE_FAILED"` count per source over time.
- **Quarantines** — `CrawlRun.state == "QUARANTINED"` count, and `field_coverage.ndjson`'s
  `quarantined` findings within an otherwise-published release.

Use source and snapshot identifiers only — never personal names or identifiers — when reporting
any of the above (see [docs/public-private-boundary.md](public-private-boundary.md)).

## Adding a regression fixture

Real captured publisher output must never be committed as-is (`record-fixture` prints this
warning). To add a synthetic fixture: capture the real shape locally, replace every real name/ID
with an obviously synthetic one (e.g. "Synthetic Person Alpha"), and commit only the synthetic
version under `tests/fixtures/`.
