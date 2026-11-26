# Adding a source

## Authority and legal review

- Confirm the primary publisher, authority, jurisdiction, legal basis, and redistribution basis.
- Confirm the current official endpoint, format, redirect behavior, cadence, and publication-date
  semantics **from a primary source**. Never guess or invent a URL — an unverified source stays
  `base_url: null` and undocumented as anything more than "planned" until confirmed.
- Classify distribution as `public` or `restricted` (`SourceConfig.distribution_restriction`).
  Tenant entitlement requirements are recorded outside this public repository.
- Choose an `authority_tier` (`AUTHORITATIVE`/`RELIABLE_MEDIA`/`OPEN_DATA`/`UNVERIFIED`) — see
  [docs/source-registry.md](source-registry.md)'s trust model. Default to `UNVERIFIED` until the
  tier has actually been reviewed against that model's criteria.
- Define `freshness_slo_hours`, `anomaly_threshold`, and a `schedule`
  ([docs/scheduling.md](scheduling.md)).

## `metadata.yml`

Create `datasets/<key>/metadata.yml` with every `SourceConfig` field
([docs/source-registry.md](source-registry.md) has the full list). `screening-crawler
validate-dataset datasets/<key>/metadata.yml` checks it standalone before writing any connector
code.

## Settings first (2026-11-01)

Most sources need no code. Give `metadata.yml` an `acquire` section (collector `file`,
`page_index`, `page_table` or `api`) and an `extract` section, as described in
[docs/decisions/collectors-from-configuration.md](decisions/collectors-from-configuration.md);
the schema (`src/screening_crawler/collectors/settings.schema.json`) rejects a mistake when the
source loads. Start `fields.yml` empty (everything quarantines), run
`tools/draft_fields.py <key> --work <dir>` for a draft from one live collection, review every
path, then rename it. Register the source in screening-engine's `db/seed_sources.sql`, or its
releases cannot be imported. Write a `crawler.py` only when no collector can read the site.

## Acquisition and parsing (hand-written connectors)

- Decide `connector_type` (`xml`/`html`/`rss`/`json`/`csv`/`pdf`/`custom`) — see
  [docs/connectors.md](connectors.md) for the current state of per-type reuse (there is no shared
  base parser yet; each connector implements `SourceParser` directly).
- Retain raw bytes exactly — no reserialization, no premature decoding.
- Implement a versioned, `SourceParser`-conforming parser with stable native keys and locators,
  preserving unexpected fields so field accounting can quarantine them rather than silently drop
  them.
- Add `fields.yml` covering every path, type, cardinality, enumeration, disposition, and coverage
  expectation ([docs/field-inventory.md](field-inventory.md)).
- Build the module-level `connector = ...` object implementing `Connector`
  (`connectors.py`) — or `PepConnector` (`pep.py`) for a human-assembled, dual-reviewed source
  (see [docs/architecture.md](architecture.md)'s "PEP-shaped sources" section).

## What the connector must NOT do

Per [docs/architecture.md](architecture.md)'s responsibility boundary: no entity schema, no
FollowTheMoney projection, no PEP-status or sanctions-programme interpretation, no database or
search-index client. The parser's job ends at a `RawRecord`-ready native `payload`
([docs/raw-record-contract.md](raw-record-contract.md)) — everything semantic happens in
`screening-engine`.

## Test and release

- Use only synthetic or legally safe fixtures — see
  [docs/testing-and-evaluation.md](testing-and-evaluation.md).
- Cover single-file/paginated/incomplete acquisition, duplicate/conflicting native keys, unknown
  path/enum drift, provenance, regeneration determinism, restriction propagation, checksums,
  atomicity, and schema validation — the existing datasets' test files are the pattern to follow.
- Build a non-active release with `build-fixture-release` and review the manifest, field coverage,
  raw records, validation report, and checksum inventory before wiring live acquisition.

## Current operational status

`un_sc_consolidated` has a full, real live crawl confirmed against
`https://scsanctions.un.org/resources/xml/en/consolidated.xml`, verified end to end. Every other
machine-published dataset (`us_ofac_sdn`, `us_ofac_consolidated`, `eu_fsf`, `gb_ofsi`) ships with a
`base_url` but has not had the same live-crawl verification pass yet, and relies on its synthetic
fixture for day-to-day development. The four Ghana PEP-shaped datasets
(`gh_parliament`, `gh_article71`, `gh_mmdce`, `gh_siga_boards`) each ship with a deliberately empty
`intake/current.yml` placeholder — no real Ghana PEP data has been provided to this repository.

**MyJoyOnline** (`gh_myjoyonline_news`) is now a live, real, RSS-shaped connector — the first
media source onboarded (this session) — see [docs/media-source-myjoyonline.md](media-source-myjoyonline.md)
and [docs/media-crawler-architecture.md](media-crawler-architecture.md).

**Planned but not configured**: additional Ghana sources (Presidency, Judiciary, GNA, Citi
Newsroom, Graphic Online, and similar) have no `datasets/<key>/` package. Per
[docs/source-registry.md](source-registry.md), these should only be onboarded once their actual
publisher endpoints and formats are confirmed — never with a guessed URL.
[docs/media-crawler-source-audit.md](media-crawler-source-audit.md) records what's already known
about GNA and Graphic Online for whenever that work resumes.

A live HTTP transport (`screening_crawler.transport.HttpFetchTransport`) and the `crawl-dataset`
CLI command exist for a single ad-hoc live fetch. **For any source with a confirmed `base_url`,
the standard operational entrypoint is the common run engine**
(`screening_crawler.run.run_source`, invoked via `crawler crawl <key>`, `crawler crawl --all`, or
`crawler crawl-due`) — see [docs/architecture.md](architecture.md) and
[docs/scheduling.md](scheduling.md). `crawl-dataset` remains available underneath as the
lower-level one-shot primitive `run_source` itself is built on.
