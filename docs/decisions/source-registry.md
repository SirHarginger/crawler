# ADR: Source registry as config, not a database

## Context

Adding a new source used to mean touching whatever central list of dataset keys the CLI and run
engine dispatched from. As the number of sources grows (five machine-published, four PEP-shaped
today, more Ghana sources planned), a hard-coded dispatch table becomes a bottleneck and a place
for keys to silently drift out of sync with the actual `datasets/` packages.

## Decision

Every source is a `datasets/<key>/` package with a `metadata.yml`, loaded into a frozen
`SourceConfig` (`connectors.py::SourceConfig.from_path`). The registry *is* the set of
`metadata.yml` files on disk, discovered by `_iter_machine_dataset_keys` — any directory with a
`metadata.yml` is a registered source. `load_connector(key)` and `load_pep_connector(key)` are the
only two lookups every entry point routes through.

## Why

- Config-driven discovery means adding source #10 never requires editing a shared list — only a
  new `datasets/<key>/` package, per [docs/adding-a-source.md](../adding-a-source.md).
- A frozen dataclass with `.validate()` gives fail-fast, in-process validation of every source's
  configuration (enum membership, threshold ranges) without needing a database round-trip or a
  separate config-linting tool.
- `authority_tier` on `SourceConfig` is the one deterministic trust signal this repository hands
  across the crawler/engine boundary — see [docs/source-registry.md](../source-registry.md)'s
  trust model and `screening-engine`'s `docs/decisions/pep-sanctions-separation.md`.

## Alternatives considered

- **A real database-backed registry service.** Rejected: this repository holds no database
  credentials by design (see [crawler-engine-boundary.md](crawler-engine-boundary.md)), and a
  registry service would need one. File-based config is sufficient at this source count and keeps
  the registry inspectable via plain `git diff`.
- **One giant `sources.yml` for every dataset.** Rejected: co-locating each source's config with
  its own connector package (`datasets/<key>/metadata.yml` next to `datasets/<key>/crawler.py`)
  keeps a source's full definition — config, parser, fixtures, field inventory — in one place,
  which matters more as the source count grows toward the ~15+ Ghana sources this model is meant
  to eventually support.

## Consequences

- `SourceConfig` fields are a hard contract every `metadata.yml` must satisfy exactly — a typo in
  a required field fails loudly at `validate()`, not silently at first use.
- A planned-but-unconfirmed source has no `datasets/<key>/` package at all, by design — see
  [docs/source-registry.md](../source-registry.md)'s "Planned but not yet built". There is
  deliberately no lighter-weight "half-registered" state for a source whose endpoint hasn't been
  confirmed.
