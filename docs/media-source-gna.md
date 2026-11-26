# Media source: Ghana News Agency (`gh_gna_news`)

The second live media source, after `gh_myjoyonline_news`. Dataset package:
`datasets/gh_gna_news/`.

## Live source audit (2026-09-02)

| Question | Finding |
|---|---|
| Canonical domain | **`https://gna.org.gh/`** (WordPress + LiteSpeed behind Cloudflare, `<link rel="canonical" href="https://gna.org.gh/">`). The domain `www.ghananewsagency.org` is an **unrelated parked GoDaddy for-sale listing** — its `robots.txt`, `llms.txt` and `sitemap.xml` are placeholder content, not GNA. |
| `robots.txt` | Yoast-standard permissive: `User-agent: *` with only `/web/wp-admin/`, `/?s=`, `/page/*/?s=`, `/search/`, `/wp-json/`, `/?rest_route=` disallowed. The front page, dated article pages and the WordPress core sitemap are all **allowed**. No AI-bot-specific `User-agent` block. |
| `llms.txt` / `ai.txt` / Content-Signal | **None.** `/llms.txt`, `/ai.txt`, `/.well-known/ai.txt` all `404`. No `LLM-Policy` directive, no Content-Signal header. |
| RSS / Atom | **Disabled.** `/feed/`, `/feed`, `/?feed=rss2` all `301`-redirect to the home page. |
| Sitemap | WordPress core: `wp-sitemap.xml` → `wp-sitemap-posts-post-1.xml` … (≥ 10 pages, 2000 URLs each). Lists posts **oldest-first**, **no `<lastmod>`** — useless for discovering *recent* news. |
| Discovery used | The publisher's own **front page** (`https://gna.org.gh/`): ~90–95 dated article links per fetch in `<h2/h3/h4 class="entry-title"><a href>` blocks. |
| Article page | Clean and consistent: `<link rel="canonical">` (dated path `…/YYYY/MM/slug/`), Yoast JSON-LD `@type NewsArticle` (`headline`, `datePublished`, `dateModified`, `author` = "GNA", `articleSection`, `inLanguage`), `<div class="entry-content">` full body, `<meta property="og:image">`. |
| Access gate | **NOT blocked.** Discovery and acquisition use only allowed paths; no robots bypass, no anti-bot evasion, no cached search-engine copies. |

## Discovery strategy

RSS is unavailable and the sitemap has no dates, so discovery is the **front page** (priority 3
in `docs/adding-a-source.md`'s ladder). `_ARTICLE_URL_RE` accepts only
`https://gna.org.gh/YYYY/MM/<slug>/`; category pages (`/business/`, `/crime/`, …), the About
page and external links are not articles.

## Two-phase acquisition (one connector, one `source_key`)

The same pattern `gh_parliament` uses for its roster then per-member profile pages
(`docs/media-crawler-architecture.md`). `acquisition_requests()` cannot fetch — it is a
local-disk read only — so:

- **Run 1 (bootstrap):** front page only → one `NewsArticleRef` record per front-page article
  link (`{canonical_url, headline, discovery_rank}`). No article bodies. The screening engine
  ignores `NewsArticleRef` entirely.
- **Run 2+:** `prepare_for_run` reads the previous release off disk, orders its records by
  `discovery_rank`, and `acquisition_requests()` returns the front page **plus the newest 20
  article pages**. The parser emits full `NewsArticle` records for those and `NewsArticleRef`
  for the rest. The one-time refs→articles transition sets `anomaly_threshold_override = 10.0`.

`_MAX_ARTICLES_PER_RUN = 20` — half of `gh_myjoyonline_news`'s ~50-item RSS window on purpose:
GNA needs one HTTP request per article, so the plan is kept small. `request_pacing_seconds:
0.5`. A run that discovers an article one poll before it fetches the body is expected; the
engine keeps every Article it has seen — an article rolling off the front page is **never**
a deletion.

## RawArticle contract

`NewsArticle` payload is **identical in shape to `gh-myjoyonline-fields-v1`** (`canonical_url`,
`discovered_url`, `source_native_id`, `headline`, `published_at`, `article_text`, `language`,
`authors[]`, `tags[]`, `lead_image_url`, `image_urls[]`) plus one field GNA provides that MyJoy's
RSS does not:

- **`modified_at`** — JSON-LD `dateModified` (fallback `<meta property="article:modified_time">`).
- **`discovery_rank`** — 0-based front-page position at fetch time; lets the next run fetch the
  newest bodies first without a live pre-fetch. On both record kinds.

No GNA-only entity schema was invented. `articleSection` (a genuine clean section taxonomy,
unlike MyJoy's mixed `<category>` elements) lands in `tags[]` because that is the field the
engine's `ingest_news_release` consumes.

## MyJoy vs GNA — where they differ (before any shared abstraction)

| Dimension | `gh_myjoyonline_news` | `gh_gna_news` | Same? |
|---|---|---|---|
| Discovery | one RSS fetch | front-page HTML + N article fetches | **different** |
| Acquisition phases | one | two (bootstrap → bodies) | **different** |
| Article body | inline (`content:encoded`) | separate article page (`entry-content`) | **different** |
| Change detection | HTTP `ETag`/`Last-Modified` (single artifact 304) | per-record `content_hash` (multi-artifact) | **different** |
| `modified_at` | absent (RSS has none) | present (JSON-LD `dateModified`) | **different** |
| Canonical URL | RSS `<link>`, normalized (tracking params stripped) | page `<link rel=canonical>`, dated path, trailing slash | different rule, same intent |
| Date format | RFC 2822 (`pubDate`) | ISO 8601 (JSON-LD) | different, both → UTC ISO 8601 |
| Body normalization | strip HTML → paragraph text, drop script/style | **same** (strip HTML → paragraph text, drop script/style/figcaption) | **same** |
| `NewsArticle` payload keys | shared set | shared set + `modified_at` + `discovery_rank` | ~same |
| Authority tier | `RELIABLE_MEDIA` | `RELIABLE_MEDIA` | same |
| XML/entity hardening | `_reject_dangerous_xml` (feed is XML) | n/a (HTML via `html.parser`, no XXE surface); 4 MB size cap instead | different, both bounded |

**Shared-abstraction review:** only two things are genuinely duplicated and stable — the
`_html.parser`-based "strip HTML to paragraph text" extractor, and the "parse a date string →
UTC ISO 8601, timespec seconds, `Z`" helper. Everything else (discovery, acquisition phasing,
change detection, canonical-URL rule, field set) is source-specific. **No shared media
framework is extracted from two connectors** — extracting the two small helpers would trade a
~15-line duplication for a new shared module and its versioning surface, which is not yet
worth it. Revisit at connector #3 (`docs/media-crawler-architecture.md`'s rule).

## Incrementality

`change_detection: content_hash`. First run: 94 `NewsArticleRef`. Second run: 20 `NewsArticle`
+ 74 `NewsArticleRef` (the refs→bodies transition). Steady state: the newest 20 bodies each
run; the release-to-release diff keys on `(record_kind, canonical_url)` and per-record
`content_hash`. A high-volume wire like GNA legitimately turns over most of the top-20 window
between two-hourly polls — that shows as `added`/`removed` in the diff, never mass duplication,
and the engine retains every Article.

## Failure behaviour

A snapshot with no front-page artifact, or a front page that yields zero article links, or a
document over 4 MB → `QuarantineRequired` (visible failure, never an empty "successful"
release). A single unparseable article page (missing JSON-LD, missing canonical, body < 120
chars) is skipped, not raised. A target URL the *current* front page no longer links is dropped
(defensive cross-check, mirroring `gh_parliament`).

## What this source is not

Not a historical archive. Not authoritative — `RELIABLE_MEDIA` can only ever *support* a
screening-engine claim, never independently establish a canonical PEP or sanctions fact. The
connector stops at a RawRecord-ready payload: no entity linking, no adverse/PEP/sanctions
interpretation, no Yente, no identity resolution.
