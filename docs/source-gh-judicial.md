# Source: `gh_judicial` — Judiciary of Ghana

`datasets/gh_judicial/` — a deterministic HTML connector for two of the Judiciary of Ghana's own
official pages. Built for screening-engine's Demo D4 (historical Ghana PEP), the second
`pep_official` live-crawl source after `gh_parliament`.

## Verification trail (checked live 2026-09-03)

**`robots.txt`** — `https://judicial.gov.gh/robots.txt` is the stock Joomla default:
`User-agent: *` Disallow's only system folders (`/administrator/`, `/components/`, `/templates/`,
`/modules/`, `/plugins/`, `/cache/`, `/tmp/`, `/images/`, `/includes/`, `/libraries/`,
`/language/`, `/logs/`, `/media/`, `/cli/`, `/installation/`). No AI-bot-specific `User-agent`
block, no `Content-Signal`, no `ai-train`, no `llms.txt`. Both content paths below are
crawl-permitted.

**Page 1 — `/index.php/about-the-judiciary/history/list-of-chief-justices`** — a single
`<table>` (`<tr>`/`<td>`), columns *№ | NAME | PERIOD*. 1 header row + 27 data rows, running
1876 → 2025 (the source itself now carries the 2017–2025 succession the screening-engine repo's
prior coverage note recorded as an open gap). PERIOD cells are year ranges only
(`"1977-1986"`, occasionally spaced or en-dashed) — never a month or day.

**Page 2 — `/index.php/about-the-judiciary/judges-and-magistrates/supremecourt-judges`** — the
current bench as a numbered `<table>`. Row 1 is one cell,
`"1. His Lordship Justice <name> - Chief Justice"`; rows 2–18 are two cells (number, then
`"His/Her Lordship/Ladyship Justice <name>"`). No dates anywhere on this page. 18 justices.

## What the connector emits

`GhJudicialHtmlParserV1` (`parser_version = "gh-judicial-html-v1"`), one `record_kind`
(`occupancy`), three `roster_kind`s:

| `roster_kind` | from | `published_position` | dates | notes |
|---|---|---|---|---|
| `chief_justice_history` | page 1, one per table row | `Chief Justice of the Republic of Ghana` | `valid_from`/`valid_to` = the two years; `precision: year` | historical; 27 records |
| `supreme_court_bench` | page 2, one per justice | `Justice of the Supreme Court of Ghana` | none; `precision: unknown` | current; 18 records |
| `current_chief_justice` | page 2, the row designated "- Chief Justice" | `Chief Justice of the Republic of Ghana` | none; `precision: unknown` | current; 1 record, **same `person_native_key`** as that justice's `supreme_court_bench` record, distinct `position_native_key` |

Native payload fields (all in `fields.yml`): `person_native_key`, `position_native_key`,
`published_name`, `published_position`, `institution` (`"Judiciary of Ghana"`), `roster_kind`,
`precision`, and — history rows only — `valid_from`, `valid_to` (4-digit year strings).

**Name handling:** a leading row number and a leading courtesy honorific
(`Sir` / `His Lordship` / `Her Ladyship` / `Justice` / `Hon.` / `Rt Hon.`) are stripped for a
consistent canonical name; suffixes (`Esq.`, `Prof.`) are kept. Source spelling is otherwise
**verbatim** — the historical table's own typos ("Grififith", "Balley", "Harrangin") are
transcribed as printed, never corrected.

## Acquisition & completeness

`acquisition_requests()` returns exactly the two page URLs. Both must be fetched (HTTP 200) for
a snapshot to be `all_declared_pages_fetched` complete; a missing page → `QuarantineRequired`,
never a half-published release. Run with the orchestrated `crawl` command (not `crawl-dataset`,
which is single-URL):

```
screening-crawler crawl gh_judicial --work <tmp> --output <releases> --retries 4
```

`schedule: monthly`, `anomaly_threshold: 0.5` (the historical table only ever grows by ~1 row
every few years; a large record-count swing is a real anomaly). `validate_source` also fails
the build if the history table parses < 3 rows (selector break) or if the bench page yields ≠ 1
Chief Justice designation.

## Trust

`authority_tier: AUTHORITATIVE`. The Judiciary is the publisher-authority for who has held its
own highest office, and the extraction is a deterministic table parse — the same basis
`gh_parliament` uses, **not** the AI-transcription-plus-human-review intake lifecycle
`gh_article71` / `gh_siga_boards` use. Downstream, screening-engine treats `gh_judicial` as
**not** a complete-current-roster source: absence from a later crawl never ends a position.

## Tests

`tests/test_gh_judicial.py` — synthetic fixtures only (`tests/fixtures/gh_judicial/`,
"Synthetic Justice Alpha" etc., no real person). Covers header-row skipping, year-range parsing
(spaced hyphen / en-dash), honorific stripping, the Chief Justice designation flag, the
two-page completeness contract, an empty-table quarantine, the acquisition plan, and that the
emitted payloads pass the field inventory.
