# Operations

Operator reference for the `screening-crawler` CLI. All commands verified against this repo's
actual `--help` output and real command execution, not assumed.

## List registered sources

```sh
screening-crawler list-sources
```

Lists every machine-crawled dataset's registry metadata (`base_url`, `authority_tier`, cadence,
freshness SLO, anomaly threshold, parser version, `live_crawl_enabled`). PEP-shaped datasets (no
`base_url`) are excluded. See [docs/source-registry.md](source-registry.md).

## Run a live crawl

```sh
screening-crawler crawl un_sc_consolidated --work /srv/crawler/work --output /srv/crawler/releases --timeout 60 --retries 3
```

Or every dataset with a confirmed endpoint in one call:

```sh
screening-crawler crawl --all --work /srv/crawler/work --output /srv/crawler/releases
```

Or the scheduler entry point — only sources whose `schedule` says they're due, in priority order
(see [docs/scheduling.md](scheduling.md)):

```sh
screening-crawler crawl-due --work /srv/crawler/work --output /srv/crawler/releases
```

Prints `{"dataset", "release_id", "run_id", "state"}` (per source, for `--all`/`crawl-due`) and
exits with a code a scheduler can branch on: `0` published or unchanged, `3` quarantined, `4`
validation failed, `5` parse failed, `6` fetch failed, `7` a run for that dataset was already in
progress, `8` an unexpected bug in one source (batch continues regardless — see
[docs/connectors.md](connectors.md)'s "Connector isolation"). Suitable for a systemd timer or cron
entry — duplicate-run locking makes concurrent invocations for the same dataset safe.

## Check source health

```sh
screening-crawler source-health --work /srv/crawler/work
```

Reports `HEALTHY`/`FAILED`/`NEVER_RUN` per registered source, from that source's own most recent
run — one source's failure is visible on its own and never masked by another's success.

A run that ends `NAME_NOT_RESOLVED` means our own DNS or network failed: nothing reached the
website, so it is not paused and its robots.txt keeps its last verdict. The next scheduled run
tries again.

## Survey source leads

```sh
pdfdetach -saveall -o <private dir> <reference list>.pdf
.venv/bin/python tools/extract_leads.py <private dir>/<workbook>.xlsx --out <private dir>/leads.csv
screening-crawler survey --leads <private dir>/leads.csv --out <private dir> --work /srv/crawler/work
```

Checks each lead once through the traffic gate (one GET, plus robots.txt once per website) and
writes `results.jsonl` and `survey.csv`: outcome, HTTP status, redirects, format, download links,
feeds and a suggested collector. Rerun the same command to resume; finished leads are skipped.
After 15 failed name lookups in a row it stops (exit 3): our network is down, not the websites.
The reference list is confidential: keep the leads and results outside every repository, and
treat every row as a lead to confirm, never as an endpoint
([decisions/collectors-from-configuration.md](decisions/collectors-from-configuration.md)).

## Inspect crawl runs

```sh
screening-crawler list-runs --work /srv/crawler/work --source un_sc_consolidated
screening-crawler inspect-run --work /srv/crawler/work RUN_ID
```

`inspect-run` shows the full state-transition sequence, HTTP status/ETag/Last-Modified, raw byte
size and SHA-256, records discovered/produced, and (on failure) a sanitized error code/message.
`--source` is optional on `inspect-run` and only speeds up lookup when omitted.

## List and inspect releases

```sh
screening-crawler list-releases --output /srv/crawler/releases --dataset un_sc_consolidated
screening-crawler validate-release /srv/crawler/releases/RELEASE_ID
```

`validate-release` independently re-verifies schema, checksums, and stream counts.

## Compare two releases

```sh
screening-crawler compare-releases /srv/crawler/releases/OLD_RELEASE /srv/crawler/releases/NEW_RELEASE --detail
```

Deterministic `RawRecord`-level diff (added/amended/removed/unchanged), keyed by
`(record_type, source_record_id)`. `--detail` includes the per-record keys for every
added/amended/removed row.

## Offline/synthetic commands (no network, no real data)

```sh
screening-crawler build-fixture-release --work /tmp/w --output /tmp/o
screening-crawler build-pep-release gh_parliament --work /tmp/w --output /tmp/o
screening-crawler validate-dataset datasets/un_sc_consolidated/metadata.yml
```

## Verification

```sh
python -m ruff check .
python -m mypy src datasets
python -m pytest tests -q
python tools/check_public_repo.py
```

All four must be green. Tests run only against committed synthetic fixtures — no live network
access is exercised by the ordinary suite. See
[docs/testing-and-evaluation.md](testing-and-evaluation.md).

## Troubleshooting

| Symptom | Do this |
|---|---|
| Snapshot stuck `INCOMPLETE` | Record explicit completeness evidence; never override the state. |
| Unknown path/enum quarantines | Compare to the previous artifact, classify with compliance, update `fields.yml`, add a regression fixture. [Runbook](runbooks/quarantine-and-recovery.md). |
| Release checksum fails | Bundle is compromised or incomplete — never edit it. Rebuild into a clean output root. |
| Fixture release already exists | Release IDs are content-derived and immutable. Use a clean output root. |
| `crawl`/`crawl-dataset` refuses to run | `base_url` is `null` or unconfirmed in `metadata.yml` — confirm it from a primary source first. |
| `crawl` exits `7` | Another run for that dataset holds the lock. Wait for it or confirm it's actually dead before removing `work/locks/<dataset>.lock`. |
| `crawl --all`/`crawl-due` exits `8` for one dataset | That source hit an unexpected bug (not a typed fetch/parse/quarantine gate) — check `inspect-run` for its sanitized error; other sources in the batch still ran. |
