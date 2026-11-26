# Source: `gh_siga_entities` — SIGA Specified Entities Directory

`datasets/gh_siga_entities/`: an HTML connector for the State Interests and Governance
Authority's directory of the entities it oversees under Act 990 (state-owned enterprises,
joint-venture companies and other state entities), each with the chief executive SIGA names.

## Verification trail (checked live 2026-10-24 and 2026-10-25)

**robots.txt** (`https://siga.gov.gh/robots.txt`) disallows only `/wp-admin/`, allows
`admin-ajax.php`, and points to `wp-sitemap.xml`. It has no AI-bot block and no content-signal
directive.

**Discovery**: `https://siga.gov.gh/wp-sitemap-posts-entity-1.xml` (the `base_url` in
`metadata.yml`), a WordPress sitemap listing 80 `/entity/<slug>/` pages.

**Entity page**: the `<title>` names the entity ("<name> – State Interests …"). Elementor `<h2>`
headings carry `CEO: …`, `Sector: …` and `Entity Type: SOE|JVC|OSE`; a `Website:` link follows.
A field SIGA leaves blank is absent from the record, never padded.

## Two-phase acquisition

| Run | Fetches | Emits |
|---|---|---|
| first | the sitemap | one `specified_entity_ref` per entity |
| every later run | the sitemap, plus each entity page the previous release listed | one `specified_entity` per page with a name, and a `specified_entity_ref` for any page not fetched |

Requests are paced at one per second (`request_pacing_seconds`), so an enriched run takes about
eight minutes. The first enriched run after a discovery-only release changes record kinds by
design, so that one run gets a wider anomaly threshold.

## Validation

- Snapshot without the sitemap: quarantined.
- Sitemap with a DOCTYPE, or an implausibly large sitemap or page: quarantined.
- Fewer than 20 entities: a finding, because the selector has almost certainly broken.
- Fewer than half the planned pages parsed: a finding.
- Most pages without a chief executive: a finding.
- `fields.yml`: `chief_executive`, `sector`, `entity_type` and `website` are optional (cardinality
  0–1). The 2026-10-25 run had 19 of 80 pages naming no CEO. A minimum cardinality of 1 had
  quarantined it; the regression test
  `test_an_entity_page_without_a_chief_executive_still_publishes` covers that case.

## Live result (2026-10-25)

`release-b0e41d4e-74e3-5553-a7c1-6ef99cef6b23`: PUBLISHED, 80 `specified_entity` records, 61
with a chief executive. The engine imported it, giving 61 office holdings.

## What this source is not

- **Not a history.** It gives the current chief executive only, with no appointment or departure
  dates. A name that disappears from a later release is a change SIGA published, not an end date.
- **Not a board register.** Per-entity boards are not published.
- **No PEP decision.** Whether a chief executive's role is a PEP role is decided by the screening
  engine (`public_office/siga.py`, `offices.py`), not here.
