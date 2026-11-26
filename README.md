# Screening reference-data crawler

Acquires sanctions/PEP/debarment source material, preserves it byte-for-byte, and publishes an
immutable, checksummed **release bundle** of `RawRecord`s. That bundle is the only thing this
repo produces or exports — it never touches a database, Elasticsearch, or Yente, never classifies
PEP status or interprets sanctions, and holds no production credentials (that's the private
`screening-engine` repo's job; see [docs/decisions/crawler-engine-boundary.md](docs/decisions/crawler-engine-boundary.md)).

## Architecture

```text
official source -> acquisition -> raw artifact -> parser -> field accounting ->
validation -> diff -> immutable release bundle (RawRecord -> Release)
```

This repo answers exactly one question: *what did a source publish, and when.* It stops at
`RawRecord`s — no entity resolution, no FollowTheMoney projection, no PEP/sanctions
interpretation. See [docs/architecture.md](docs/architecture.md) for the full implementation of
every stage.

## Development

Requires Python 3.11+.

```sh
python -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -e '.[dev]'
pre-commit install && chmod +x .githooks/pre-commit && git config core.hooksPath .githooks
```

## Running

```sh
screening-crawler build-fixture-release --work /tmp/w --output /tmp/o
screening-crawler crawl un_sc_consolidated --work /tmp/w --output /tmp/o
screening-crawler crawl-due --work /tmp/w --output /tmp/o
```

Health of every source (last run, state, error, freshness):

```sh
screening-crawler source-health --work /tmp/w
screening-crawler list-runs --work /tmp/w
```

`crawl-due` fetches each source only when its own schedule says so; run it from cron, a systemd
timer, or the Risk360 Compose `crawler` service, which loops it.

### Source configuration

Each source is a directory under `datasets/` with a `metadata.yml`. It holds the source's identity,
authority tier, schedule, pacing, change detection and anomaly threshold, plus its endpoints:
`base_url`, and an `endpoints:` map when a connector reads more than one URL. Connectors read
their URLs from that file, never from code; `tests/test_source_configuration.py` fails if a
connector hard-codes one. `fields.yml` declares every field a record may carry. A snapshot that
breaks it is quarantined, never published. To disable a source, set `enabled: false`.

### Delivering releases to the screening engine

The crawler writes release bundles and a per-source pointer under `--output`. It never writes to
the engine's database. The engine imports each published release over its own ingestion API
(`../screening-engine/scripts/sync_sources.sh`; see that repository's
`docs/source-synchronisation.md`). A release ID is a content hash, so importing it twice is a no-op.

### Container

```sh
docker build --build-arg CRAWLER_REVISION=$(git rev-parse HEAD) -t risk360/crawler:local .
```

Every release records the commit it was built from. Inside the image, with no `.git`, it comes
from `CRAWLER_REVISION`. The image is run by `../screening-engine/deployment/risk360`.

Full command reference: [docs/operations.md](docs/operations.md). Scheduling model:
[docs/scheduling.md](docs/scheduling.md). Adding a new source:
[docs/adding-a-source.md](docs/adding-a-source.md).

## Testing

```sh
python -m ruff check .
python -m mypy src datasets
python -m pytest tests -q
python tools/check_public_repo.py
```

All four must be green. Tests run only against committed synthetic fixtures — no network, no
real data. See [docs/testing-and-evaluation.md](docs/testing-and-evaluation.md) for what each
layer's tests actually cover and the evaluation metrics a scheduler/operator should watch.

## Documentation

- [Architecture and decisions](docs/architecture.md)
- [Source registry (`SourceConfig`, trust tiers)](docs/source-registry.md)
- [Connectors](docs/connectors.md)
- [RawRecord contract](docs/raw-record-contract.md)
- [Scheduling](docs/scheduling.md)
- [Releases and provenance](docs/releases-and-provenance.md)
- [Testing and evaluation](docs/testing-and-evaluation.md)
- [Adding a source](docs/adding-a-source.md)
- [Operations (CLI reference)](docs/operations.md)
- Sources: [Judiciary of Ghana](docs/source-gh-judicial.md) · [SIGA Specified Entities Directory](docs/source-gh-siga-entities.md) · news: `docs/media-source-*.md`
- [Field inventory format](docs/field-inventory.md) · [Versioning](docs/versioning.md)
- [Public/private data boundary](docs/public-private-boundary.md)
- [Quarantine and recovery runbook](docs/runbooks/quarantine-and-recovery.md)
- [Architecture decision records](docs/decisions/)
- [Progress: what's done, verified vs. placeholder, what's left](PROGRESS.md)
