# ADR: Sources defined by configuration, read by reusable collectors

Status: accepted 2026-11-01. Built: the settings schema; the `file` collector (XML, CSV,
Excel, JSON and PDF lists); the `page_index`, `page_table` and `api` collectors; the
Ghana-time scheduler with per-website queues, robots.txt, identity and back-off
([docs/scheduling.md](../scheduling.md)). See "Implementation status" at the end. Supersedes the "no shared base parser yet" note in
[docs/connectors.md](../connectors.md) and, once built, the interval-only model in
[docs/scheduling.md](../scheduling.md).

## Context

Every source today is a `datasets/<key>/` package of three files: `metadata.yml` (settings),
`fields.yml` (the reviewed field inventory) and `crawler.py` (hand-written acquisition and
parsing). The first two scale. The third does not: 22 sources carry 4,816 lines of per-source
code (about 220 each), and most of it repeats the same work — fetch a file or page, split it into
records, pick a key, keep every field. A publisher changing a page layout means editing Python.

The platform now has to cover far more. The owner's compliance reference list (a commercial
provider's source catalogue, kept outside this repository) names 1,895 sanctions, enforcement and
ownership sources across 173 countries, published on 1,482 distinct websites. We cover 22 of
them. Hand-writing a collector per source cannot reach that.

What those sources publish falls into a few shapes, and the shape — not the country — decides how
a source is read:

| Shape | About | Typical delivery |
|---|---|---|
| Sanctions and terrorist designation lists, export-control lists | 240 | XML/CSV/Excel/JSON download, sometimes a web table or PDF |
| Exclusion and debarment lists (development banks, procurement, gaming) | 110 | Download, API or web table |
| Regulator actions, warnings, revoked licences, disqualified directors | 820 | Web tables and news pages |
| Prosecutors, courts, police, anti-corruption bodies | 600 | Press-release and judgment pages |
| Wanted notices | 107 | Web lists, a few APIs |
| Country-level risk lists, ownership-derived lists, vessels/aircraft, gazettes | 20 | Mixed |

Traffic matters at this scale: some websites carry many sources (justice.gov 95, one Chinese
procuratorate portal 31, Canada's foreign ministry 20, the FBI 17). The current scheduler runs
sources one after another on fixed intervals, with no time-of-day awareness, no per-website budget,
and robots.txt checked only by the research and image fetchers.

## Decision

1. **A source is a settings file, not code.** `metadata.yml` gains an `acquire` section (which
   collector, which URLs, how to page) and an `extract` section (what one record is, which fields
   form the publisher's key). `fields.yml` stays exactly as it is.
2. **Five collectors, written and tested once**, replace per-source `crawler.py`:
   `file`, `api`, `page_table`, `page_index`, `pdf_table`.
3. **`collector: custom` remains** for the rare site no collector can read; it keeps today's
   `crawler.py` contract unchanged, so the 22 existing sources keep running while they migrate.
4. **Scheduling runs on Ghana time** (`Africa/Accra`, UTC+0 all year, no daylight saving), with a
   per-website request budget, robots.txt for every source, an honest crawler identity, and
   time windows for heavy work.
5. **Nothing downstream changes.** Raw bytes, snapshots, field accounting, the diff gate, the
   immutable release and the `RawRecord` contract are untouched. `screening-engine` needs no
   change to receive sources onboarded this way.

## The source file

```yaml
key: ca_sema
name: Canada – Consolidated Autonomous Sanctions List
publisher: Global Affairs Canada
jurisdiction: ca
category: sanctions
authority_tier: AUTHORITATIVE
official: true
legal_basis: binding
distribution_restriction: public
redistribution_basis: ...            # recorded after the owner's terms review
dataset_scope: ...
enabled: false                       # a source starts disabled until its endpoint is confirmed
parser_version: ca-sema-file-v1
anomaly_threshold: 0.15

schedule:
  check_every: 2h                    # how often a cheap "has it changed?" check may run
  ready_by: "07:00"                  # Ghana time: fresh before the working day
  heavy_window: publisher_night      # full downloads only in the publisher's night
  freshness_slo_hours: 12

acquire:
  collector: file
  format: xml
  url: https://...                   # confirmed from the publisher, never guessed
  change_detection: etag_last_modified

extract:
  record: record                     # element (XML), row (CSV/Excel) or JSON path of one entry
  key: [Country, Item]               # fields forming the publisher's own key
  kind: designation                  # record_type carried on the RawRecord
  repeated: [Name, Alias]            # elements allowed to repeat (kept as lists)
```

A press-release source:

```yaml
acquire:
  collector: page_index
  index_url: https://...
  article_link: "h2.entry-title a"   # CSS selector for links to items
  next_page: "a.next"
  max_new_items_per_run: 20          # only new items; old articles are never re-fetched
extract:
  kind: announcement
  key: url                           # the item's canonical URL is its native key
  fields:
    title: "h1"
    published: "meta[property='article:published_time']@content"
    body: "div.entry-content"
```

The settings are checked against a JSON Schema when loaded. A typo or a missing key is rejected
before any network request, and only that source is affected.

## Collectors

| Collector | Reads | Produces per record | Completeness evidence |
|---|---|---|---|
| `file` | XML, CSV, Excel, JSON downloads (zip/gzip bounded) | every element/column/key, under its publisher name | one complete artifact; HTTP length and parse to end |
| `api` | JSON APIs with offset, page or cursor paging | every key of each item | the API's own total or end-of-results signal |
| `page_table` | tables or repeated blocks on web pages, with pagination | every cell/field, labelled by the configured column names | last page reached, item count against any total shown |
| `page_index` | an index of links, then each item page | configured fields plus the page's full text | index page captured; each new item captured whole |
| `pdf_table` | lists published as PDF | every cell, with page and row position | every page of the document read |

Rules every collector follows, so a configured source keeps the guarantees a hand-written one has
today:

- **Lossless native record.** Every field the publisher sent is kept under its own name. Unknown
  fields are kept, not filtered, so field accounting sees them and quarantines until reviewed.
- **Declared repetition.** Elements listed in `extract.repeated` are always lists; anything else
  that repeats becomes an array-shaped path and is caught as structural drift — the single-versus-
  list ambiguity the UK and OFAC parsers fixed by hand is handled once, here.
- **Publisher keys.** The record key comes only from the configured publisher fields (or the item
  URL); a duplicate or conflicting key fails the run, as today.
- **No interpretation.** Collectors never map fields to entities, classify anything or merge
  records. That remains `screening-engine`'s job.
- **Original bytes retained.** Each fetched body is an artifact in the blob store before parsing;
  improved extraction can always be re-run over it.

## Scheduling and traffic

The crawler stays a batch process started by a timer (every 15 minutes, for example). Each start,
the planner decides what may run now:

1. **Ghana time.** All schedule times are `Africa/Accra`. `ready_by` sets when a source must be
   fresh; the planner works backwards from it.
2. **Cheap checks often, heavy work at night.** A conditional request that returns "not modified"
   is one small request and may run whenever `check_every` allows — sanctions lists change during
   New York's working day, which is Ghana's afternoon and evening. Full downloads, pagination and
   archive backfills run in a window: Ghana's night (00:00–05:00) for Ghanaian sites, the
   publisher's own night for foreign sites (`heavy_window: publisher_night`, using the source's
   country time zone), always finishing before `ready_by`.
3. **One queue per website.** Every source on the same host shares one queue and one pace
   (default: one request every 5 seconds, configurable per host). Different hosts run in
   parallel, up to a global limit. A host budget is persisted in the work directory so separate
   timer starts respect it too.
4. **robots.txt for every source**, fetched once a day per host and honoured before any request.
5. **Honest identity**: a crawler name with a contact URL or address in every request.
6. **Back-off**: `429`/`503` and `Retry-After` slow the host down; repeated refusals pause the host
   and the source is reported as not reachable — never as unchanged, and never as a delisting.
7. **Change detection per request**, not only for single-file sources: each URL keeps its own
   ETag/Last-Modified, and index sources fetch only items not already captured.

## Flow

```
settings files (schema-checked)
  -> planner: what is due now, in Ghana time, within windows
  -> per-website queue: pace, robots.txt, back-off, pause
  -> collector: fetch, store original bytes, split into records
  -> field accounting against fields.yml (quarantine on drift)
  -> diff against the previous release, statistical gate
  -> immutable release -> screening-engine (unchanged contract)
```

## Migration and evaluation

1. **Parity first.** Move `un_sc_consolidated`, `eu_fsf`, `gb_ofsi`, `us_ofac_sdn` and
   `us_ofac_consolidated` (all XML files) onto the `file` collector. On the same captured artifact,
   the configured source must produce the same records as the current hand-written parser —
   compared record by record, by key and content hash — or the difference is explained and
   reviewed. Their `crawler.py` files are removed only after that.
2. **New sources by configuration only.** Next: further sanctions lists published as files,
   then Ghana's enforcement sources (Bank of Ghana, EOCO, Office of the Special Prosecutor, SEC,
   Ghana Police Service and its most-wanted list) with `page_table` and `page_index`.
3. **Endpoint survey.** Every address in the reference list is a lead, not a confirmed endpoint
   ([docs/adding-a-source.md](../adding-a-source.md)). A survey run through the same per-website
   queues records, per address: whether it answers, its format, any download link, and what
   robots.txt allows. A source is enabled only after its endpoint is confirmed and the owner's
   terms review records its `redistribution_basis`.

Evaluation metrics, per source and per host: records produced, field-coverage findings, unchanged
rate, fetch failures, pauses, requests per host per day, time ready versus `ready_by`. Metrics
never contain personal names or identifiers.

## Dependencies (approved by the owner, 2026-11-01)

Before this, the crawler depended only on `jsonschema` and `PyYAML`. The collectors add (with
`cssselect` for CSS selectors in lxml):

- `lxml` — XML streaming for large files and CSS/XPath selection for HTML pages;
- `openpyxl` — Excel lists;
- `pdfplumber` — table extraction from PDF lists.

None is a framework; each is a parser library.

## Implementation status (2026-11-01)

Built: `src/screening_crawler/collectors/` — `settings.schema.json` and `settings.py` (the
`acquire`/`extract` sections, schema-checked when `SourceConfig.from_path` loads a source),
`xml_records.py` and `table_records.py` (XML, CSV, Excel, JSON; gzip and zip within limits),
`file_collector.py` (the `SourceParser`), `connector.py` (a `Connector` built from settings) and
`parity.py` (the migration comparison). `connectors.load_connector` returns a configured
connector for any dataset with a non-`custom` collector and no `crawler.py`; a `crawler.py`, when
present, always wins. The URL stays in `base_url` (one confirmed endpoint, as before); the
example above showing `acquire.url` describes the later multi-request collectors.

XML settings, as built:

| Setting | Effect |
|---|---|
| `records` | element names that are one record each (outermost only) |
| `structure` | container -> allowed children; anything else quarantines |
| `kind` | `{from_tag: true}`, `{field, allowed}` (else quarantine) or `{value}` |
| `key`, `key_separator`, `locator` | the publisher key (one field or several) and locator template |
| `shape.attributes` | the element's attributes become fields |
| `shape.text` | text children; one value, or a list when the publisher repeats it |
| `shape.lists` | wrapper -> item, always a list; an undeclared child quarantines |
| `shape.repeated` | repeated direct children, always a list |
| `shape.sections` | `path` (`Item` or `Wrapper/Item`) shaped by its own rules, always a list |
| `shape.copy` | `Child@attribute` also exposed under another field name |
| `shape.keep_empty_items` | keep empty list items so the publisher's count is preserved |

Every child no rule names is kept as found (attributes, children and `#text`).

Parity on the real captured artifacts of 1 November 2026
(`tools/compare_configured_parser.py`; also run on every fixture by `tests/test_collectors.py`):

| Dataset | Records | Result |
|---|---|---|
| `un_sc_consolidated` | 1,007 | identical |
| `gb_ofsi` | 6,420 | identical |
| `us_ofac_sdn` | 19,484 | identical |
| `us_ofac_consolidated` | 486 | identical |
| `eu_fsf` | 6,269 | everything kept, plus data the hand-written parser dropped |

The EU parser read only the attributes of `nameAlias`, `address`, `birthdate`, `citizenship`,
`identification` and `regulation`, so it dropped what is nested in them. The configured
collector keeps it: the regulation each alias, address, document, birth date and citizenship was
listed under (`regulationSummary`, about 44,000 items, with publication links), every
regulation's `publicationUrl`, notes on those items, address contact details, and a second
record-level note in 3 records. Before `eu_fsf` switches, its `fields.yml` needs these paths
reviewed, and `remark` becomes a list on every record.

Switching a dataset to its settings means removing its `crawler.py` once its current state is
committed (so the hand-written version stays recoverable), then a live crawl and release review.
Until then, `acquire.replaces_crawler_py: true` runs a source from its settings while leaving
its `crawler.py` on disk, unused.

### Multi-request collectors (built 2026-11-01)

`run.py` calls a collector's `acquire(fetch, work=...)` so it can fetch in several steps inside
one run, through the gated transport, and `after_publish(records, work=...)` once its release
is published (`collectors/pages.py`, `collectors/connector.py`).

- `page_index` — an HTML index (CSS `item_links`, optional `next_page`), or an RSS/Atom feed
  (`index_format`); `item_url_pattern` decides what is an item; `url_rules` (query, trailing
  slash, host aliases) gives one key per item. Every link becomes a reference record; up to
  `max_new_items_per_run` items not yet collected are fetched and become full records. An item
  that is gone is skipped and noted; a paused or robots-refused website stops the run. Published
  items are remembered in `<work>/collected/<key>.json`, so an old item is never fetched again.
- `page_table` — one record per table row (header cells name the fields, links kept as
  `<column> link`) or per repeated block with `fields`; follows `next_page`.
- `api` — JSON pages by `page`, `offset` or `cursor`, until an empty or short page, the declared
  total, or no next cursor; never publishes a partial list (`max_pages` reached quarantines).
- `file` gained `format: pdf` (pdfplumber tables; repeated header rows skipped; `pdf_page` kept).

Fields on an HTML page (`collectors/html_fields.py`) come from a CSS selector or attribute, the
page's JSON-LD article, the item's own index entry (`{index: title}`), a Next.js page's streamed
HTML (`{rsc: html}`), the fetched address, another field, or a fixed value; options list
fallbacks in order and can drop page furniture (`exclude`), cut trailing text (`cut_at`), keep a
regex group (`pattern`) and ignore placeholders (`reject`).

`tools/draft_fields.py <key> --work <dir>` drafts a source's `fields.yml` from one live
collection, for review.

First use, on real sites:

| Source | Collector | Result |
|---|---|---|
| `gh_gna_news` | `page_index` (HTML front page) | article fields identical to crawler.py on a live page; 19 new articles + 73 links in one run. crawler.py had published nothing since 26 Oct (it chose articles from an old release, then discarded them for having left the front page). |
| `gh_graphic_news` | `page_index` (RSS) | identical on all 11 fields; 25 new articles in one run (it had the same stall) |
| `gh_3news_news` | `page_index` (RSS, Next.js body) | identical apart from all authors now kept; 20 new articles + 37 links (it had failed on one article that returned 404) |
| `gh_eoco_news` | `page_index` (RSS) | new: 11 releases; EOCO publishes each release as an image, so the image addresses and heading text are kept |
| `gh_sec_notices` | `page_index` (RSS) | new: 10 notices with text and documents |
| `gh_bog_notices` | `api` (WordPress REST) | new: all 539 Bank of Ghana news items in 6 requests, every API field kept |
| `gh_police_wanted` | `page_table` | new: 5 wanted persons (name, profile, photo address) |

## Consequences

- Adding a source is a reviewed settings change plus a field inventory and a saved sample, not new
  code. Most layout changes on a publisher's site become a selector edit.
- `category` needs new values for the shapes above (for example `enforcement`, `debarment`,
  `wanted`, `jurisdiction_risk`); `screening-engine` must accept them before such releases are
  ingested.
- `schedule` changes from a string to a structure; the five existing strings are read as
  `check_every` values during migration.
- Interpretation of the new shapes (who a press release is about, how a debarment attaches to a
  company) stays in `screening-engine` and is designed there.
