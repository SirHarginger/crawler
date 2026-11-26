# Source registry

Every source is a `datasets/<key>/` package with a `metadata.yml` that `SourceConfig.from_path`
(`src/screening_crawler/connectors.py`) loads into a frozen `SourceConfig`. There is no separate
database or config service — the registry *is* the set of `metadata.yml` files, discovered by
`_iter_machine_dataset_keys` (any `datasets/<key>/` directory with a `metadata.yml`). Adding a
source never means editing a central list.

## Fields

| Field | Meaning |
|---|---|
| `key` | Stable identifier, matches the `datasets/<key>/` directory name and `RawRecord.source_key`. |
| `name` | Human-readable source name. |
| `publisher` | The organization that issues the data (e.g. "UN Security Council"). |
| `jurisdiction` | ISO country code or region the source covers. |
| `category` | One of `sanctions`, `pep_official`, `government_release`, `regulatory`, `news`, `foreign_pep`. |
| `legal_basis` | `binding`, `contractual`, or `informational` — why this repo is allowed to acquire and redistribute the data. |
| `distribution_restriction` | `public` or `restricted` — propagates to every artifact and the release manifest. |
| `redistribution_basis` | The legal/contractual basis for handing the acquired data to `screening-engine`. |
| `dataset_scope` | Free-text description of what the source actually covers (e.g. "consolidated list, individuals and entities"). |
| `connector_type` | `xml`, `html`, `rss`, `json`, `csv`, `pdf`, or `custom` — see [docs/connectors.md](connectors.md). |
| `schedule` | `conditional_polling`, `every_2_hours`, `every_6_hours`, `daily`, or `weekly` — see [docs/scheduling.md](scheduling.md). |
| `priority` | Lower runs first when multiple sources are due at once (`crawl-due`). |
| `enabled` | A disabled source is invisible to `crawl-due`/`crawl --all` without deleting its config. |
| `authority_tier` | `AUTHORITATIVE`, `RELIABLE_MEDIA`, `OPEN_DATA`, or `UNVERIFIED` — the trust model, below. |
| `official` | Whether the publisher is the legal issuer of record (distinct from, but usually aligned with, `authority_tier`). |
| `change_detection` | `etag_last_modified`, `content_hash`, or `manual` — see [docs/scheduling.md](scheduling.md). |
| `freshness_slo_hours` | How stale a successful crawl is allowed to get before it's an operational concern. |
| `anomaly_threshold` | Fraction of record-count shrink (0–1) that triggers `CatastrophicChangeDetected` — see [docs/architecture.md](architecture.md)'s diff-engine section. |
| `parser_version` | The connector's parser version, carried onto every `RawRecord.parser_version` it produces. |
| `base_url` | The confirmed live endpoint, or `null` if not yet confirmed / not applicable (PEP-shaped sources). Never a guessed URL — see [docs/adding-a-source.md](adding-a-source.md). |
| `expected_content_type` | The MIME type the connector expects back; a mismatch is a signal the publisher changed format. |

`SourceConfig.validate()` enforces the enumerations above and that `anomaly_threshold` is between
0 and 1; `screening-crawler validate-dataset datasets/<key>/metadata.yml` runs it standalone.

## The source trust model

`authority_tier` is the one deterministic rule this repository hands across the boundary to
`screening-engine`'s PEP/sanctions classification policy
([docs/decisions/pep-sanctions-separation.md](decisions/pep-sanctions-separation.md) on that side):

- **AUTHORITATIVE** — the publisher itself is the legal authority for the fact (a government
  gazette, a sanctions authority, a parliament's own register). Only an `AUTHORITATIVE` source can
  independently establish a canonical PEP or sanctions fact —
  `SourceConfig.can_establish_canonical_fact` returns `True` only for this tier.
  `un_sc_consolidated`, `us_ofac_sdn`, `us_ofac_consolidated`, `eu_fsf`, `gb_ofsi`, and all four
  Ghana PEP sources are `AUTHORITATIVE`.
- **RELIABLE_MEDIA** — a reputable news outlet. Can support or corroborate a claim (adverse-media
  evidence, in `screening-engine`'s Evidence domain) but never establishes a canonical fact on its
  own.
- **OPEN_DATA** — a secondary aggregator or open dataset, not the original issuing authority.
- **UNVERIFIED** — anything not yet reviewed against the tiers above; the conservative default for
  a newly configured source that hasn't had its trust classification confirmed.

This repository only *carries* the tier on every record it produces (via the release manifest and
each dataset's `authority_tier`); it does not itself decide what a PEP or sanctions fact is —
that's `screening-engine`'s job, reading this field rather than re-deriving trust from a publisher
name string.

## Planned but not yet built

The registry model supports configuring additional Ghana sources beyond the ten already shipped
(Parliament, Article 71, MMDCEs, SIGA boards, MyJoyOnline — see
[docs/media-source-myjoyonline.md](media-source-myjoyonline.md) — Ghana News Agency
(`gh_gna_news`, HTML front-page, see [docs/media-source-gna.md](media-source-gna.md)),
Graphic Online (`gh_graphic_news`, RSS + article pages, see
[docs/media-source-graphic.md](media-source-graphic.md)), Citi Newsroom
(`gh_citi_news`, `connector_type: json` — the WordPress REST API, single-phase, see
[docs/media-source-citi.md](media-source-citi.md)), 3News (`gh_3news_news`,
`connector_type: rss`, two-phase — RSS feed + Next.js RSC-stream article bodies, see
[docs/media-source-3news.md](media-source-3news.md)) and now Ghanaian Times
(`gh_ghanaian_times_news`, `connector_type: json`, single-phase — the WordPress REST API, see
[docs/media-source-ghanaian-times.md](media-source-ghanaian-times.md)) — e.g. the Presidency,
Judiciary. None of these has a
`datasets/<key>/` package yet,
and none should be added with a guessed `base_url`: per
[docs/adding-a-source.md](adding-a-source.md), a source is only onboarded once its actual
publisher endpoint and format have been confirmed from a primary source. Listing a source here as
"planned" is not the same as it being live-crawlable.
