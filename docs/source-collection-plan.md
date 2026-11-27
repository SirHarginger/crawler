# Source collection plan

Every crawler decision taken from 2026-11-10 to 2026-11-26, and the crawler work that follows from
them, in one place. The engine-side plans, including the hosting details, are in the (private) screening-engine
repository: `docs/data-platform-implementation-plan.md`, `docs/entity-resolution-implementation-plan.md`
and `docs/decisions/complete-profile-data.md`.
Each group of work starts only when the owner says go, and stops for review when it is done.
**The delivery order, in phases, is screening-engine's `docs/data-platform-implementation-plan.md`**:
fields we already fetch in phase 5, sanctions parsing in phase 6, stated relationships in phase 8,
new sources in phase 9, the server crawl in phase 10.

**Status (2026-11-26): nothing in this plan is built yet.**

## Decisions

| # | Decision | Who, when |
|---|---|---|
| 1 | **The development database is not moved to the server.** The pipeline is fixed first, then every source is crawled once from empty on the hosting server, and from then on each source runs on its own schedule (`crawl-due`) | Owner, 2026-11-26 |
| 2 | **Capture every field a source publishes**, or skip it on purpose with the reason written in `fields.yml`. The profile template's fields (name parts, aliases, titles, relatives, business roles, assets, documents, structured addresses) decide what to look for | Owner, 2026-11-15 and 2026-11-26 |
| 3 | **Raw bytes are always kept.** A better parser re-reads the stored artifacts and never fetches again, so the server crawl does not wait for every parser to be perfect | Architecture, confirmed 2026-11-26 |
| 4 | **The boundary is unchanged.** The crawler records what was published. Normalizing (countries, dates, names), identity, classes and spelling variants belong to the engine. The empty name placeholders in `datasets/gh_name_library/` were removed (2026-11-26): spelling classes are the engine's reviewed `config/ghana_name_variants.yml`, and name frequencies come from the engine's own data | Architecture, 2026-11-26 |
| 5 | **Sanctions formats.** UN: keep the XML. EU: keep XML 1.1, rebuild the parser so nested elements are kept. OFAC: move SDN and Consolidated to the enhanced XML, run beside the legacy file until each record matches. UK: the FCDO UK Sanctions List (the OFSI list closed on 28 Jan 2026); add the ship identification number field | Audit 2026-11-26; **on hold by the owner** |
| 6 | **Relationships a list states are captured as data:** OFAC "Linked To" and its enhanced-XML relationships, UK parent companies and subsidiaries | Audit 2026-11-26 |
| 7 | **News discovery uses several sources, never GDELT alone.** GDELT is a discovery index, mirrored locally as a Ghana-first slice of its 15-minute files. The publisher's own page is always the evidence. No customer name is ever sent to GDELT | Owner, 2026-11-10 |
| 8 | **ORC bulk company and beneficial-ownership data is on hold** (owner decision pending) | Owner, 2026-11-26 |
| 9 | **What a website refuses is not crawled:** GhaLII and the Gazette archives (robots), the GSE site (robots block our client), Parliament's historical repository (bans automated clients), Judicial Service e-Judgment (login). The alternatives (buy Gazette copies, ask the Judicial Service, read GSE issuers' own sites) are owner decisions | Project precedent, 2026-11-26 |
| 10 | **Never sources of identity:** social media, face recognition. **Not public:** the contents of Act 550 asset declarations. **Leads only, after legal review:** funeral announcements, ICIJ Offshore Leaks | AGENTS.md; owner, 2026-11-26 |
| 11 | **Every new source follows the `add-crawler-source` skill:** a source card first, the URL verified on the publisher's own site, a `traffic.yml` pace, tests from safe fixtures, a reviewed field inventory | 2026-11-26 |
| 12 | **Names say what things are:** dataset keys, files, functions and tests carry no stage, phase or version (`gh_ppa_barred_suppliers`, never `new_source_2`). Versions live in `parser_version` | Owner, 2026-11-26 |

## Work, in order

Each group ends with the same bar:
- `fields.yml` accounts for every path, with no unknown path quarantined;
- the source's tests pass;
- one live crawl has been reviewed;
- its release imports into the engine, and the profile shows the new facts with their source.

### Fields we already fetch

Small changes that fill profile fields from sources we already crawl.

| Source | Change |
|---|---|
| `gh_wikidata_offices` | **Done 2026-11-26.** `queries/biography_education.rq` (P69 with start, end and degree) and `queries/biography_facts.rq` (occupation P106, birthplace P19, awards P166, memberships P463, party P102); the kinship detail on relatives (P1039) and relatives with no English label in `relations_family.rq` |
| `gh_parliament` | Check the profile pages for anything still left behind. Party is captured, and the engine now stores it |
| Every dataset | **Done 2026-11-26** for the two known cases: UN `NAME_ORIGINAL_SCRIPT` is retained, not mapped; EU `designationDate` is populated on most records |

### Sanctions parsing (on hold by the owner)

| Source | Change |
|---|---|
| `eu_fsf` | Parser keeps nested elements and every remark: regulation summaries, contact details, the EUR-Lex link, identity-document flags. New `parser_version`; stored artifacts re-read |
| `us_ofac_sdn`, `us_ofac_consolidated` | Enhanced XML collected beside the legacy file; a parity report per record before switching. Port the SDN shape fixes to Consolidated |
| `gb_ofsi` | Add the ship identification number to `fields.yml`; capture parent companies and subsidiaries as relationships |
| New lists, in order | `gh_fic_sanctions_notices` (watch the FIC pages for a Ghanaian domestic list), `fatf_high_risk_jurisdictions`, `worldbank_debarred_firms`, `afdb_debarred_entities`, `ng_nigsac_sanctions`, `ca_sema_sanctions`, `ch_seco_sanctions`, `au_dfat_sanctions`, `us_consolidated_screening_list` |

### Free official Ghana sources

| Dataset key | Publisher | Gives |
|---|---|---|
| `gh_ppa_barred_suppliers` | Public Procurement Authority | Firms and people barred, with the reason and the dates |
| `gh_sec_licence_revocations` | SEC Ghana | Licence suspensions and revocations. Its "enforcement actions" page holds template data and is not read |
| `gh_ghaneps_contract_awards` | GHANEPS | Supplier, buying body, date and amount of each award |
| `gh_bog_licensed_institutions` | Bank of Ghana | The register of licensed institutions |
| `gh_orc_companies_bulletin` | Registrar of Companies | Struck-off and renamed companies (free PDFs) |
| `gh_gheiti_ownership_disclosures` | GHEITI | Beneficial owners in mining, oil and gas |
| `gleif_lei_relationships` | GLEIF | LEIs and parent companies (CC0) |

### News discovery

`gdelt_ghana_news_discovery`: the Ghana-first slice of the GDELT knowledge-graph files, one
config-defined source using the existing `api` collector, two-phase like `gh_gna_news`, paced by
`traffic.yml`. Unreviewed publishers get the lowest trust tier and can raise only a possible
adverse item for review.

### Sources waiting for a legal answer (Act 843)

`gh_chraj_decisions` (CHRAJ findings), `gh_osp_reports` (Special Prosecutor reports, extracted
findings reviewed by a person), `gb_companies_house_psc` (UK companies' significant controllers,
filtered to Ghanaian nationality or residence, so no customer data leaves).

### Sources waiting for payment or permission (owner)

ORC company and beneficial-ownership data (on hold), Ghana Gazette copies, court judgments, GSE
issuers' annual reports from each issuer's own site.

### Server first crawl

- The crawler runs as the `crawler` service of the `risk360` Compose project on the hosting
  server, the only service with internet access.
- Every enabled source is crawled once from empty; the engine imports each release.
- `traffic.yml` needs a contact (`identity.contact`, now `null`) before the server crawls, so a
  website owner can reach us instead of blocking us. **Owner to supply.**

## Open owner decisions

1. When the sanctions parsing group may start.
2. The contact for the crawler's User-Agent.
3. ORC, Gazette, court judgments, GSE: approach, buy, or skip.
4. The legal answers for CHRAJ, OSP and UK Companies House.
