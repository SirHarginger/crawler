# Media source: Graphic Online (`gh_graphic_news`)

The third live media source, after `gh_myjoyonline_news` and `gh_gna_news`. Dataset package:
`datasets/gh_graphic_news/`.

## Live source audit (2026-09-02)

| Question | Finding |
|---|---|
| Canonical domain | **`https://www.graphic.com.gh`** (Joomla, behind Cloudflare). |
| `robots.txt` | Permissive for `User-agent: *` for content: it disallows Joomla infra dirs (`/administrator/`, `/libraries/`, `/layouts/`, …) plus a handful of legacy/section paths (`/archive/`, `/item/`, `/date/`, `/general-news/`, `/monthlyarchive/`, `/blog/`, `/worldcup/`, `/temp*/`, `/electiondev/`, `/?filter_tag`). The `/news/` section, its sub-sections and the RSS feeds are **allowed**. `ia_archiver` and `archive.org_bot` get `Disallow: /` (Internet Archive bots — not this crawler). `meta-externalagent` (Meta AI) gets explicit `Allow: /`. `bingbot` gets `Crawl-delay: 10`. |
| `llms.txt` / `ai.txt` / Content-Signal | **None.** `/llms.txt`, `/ai.txt`, `/.well-known/ai.txt` all `404`. No generic AI-bot `User-agent` block, no Content-Signal header. |
| RSS / Atom | **Working.** The robots.txt lists several feeds as `Sitemap:` entries. `https://www.graphic.com.gh/news?format=feed&type=rss` returns a populated RSS 2.0 feed (~25 items). Section feeds exist too (`/news/politics.feed?type=rss`, `/business/business-news.feed?type=rss`, `/sports.feed?type=rss`). A feed `<item>` carries `title`, `link`, `guid`, `pubDate`, `<category>` and a `<description>` **excerpt only** — never `content:encoded`. |
| Sitemap | JSitemap: `sitemapindex_xml.xml`, `sitemap_gnews_0.xml` (Google News), `sitemap_xml_0.xml`, etc. Not needed — the RSS feed is the discovery mechanism. |
| Article page | `<link rel="canonical">` (clean `.html` URL); `itemprop="articleBody"` container (full body); `itemprop="author"` byline (a real named journalist, e.g. "Kester Aburam Korankye"; the generic house byline "GraphicOnline" is dropped); `<time datetime>` (ISO 8601 published); `<meta name="og:image">` (mostly `name=`, sometimes `property=`). **No `dateModified` / `article:modified_time`** anywhere. |
| Access gate | **NOT blocked.** Discovery and acquisition use only allowed paths; no robots bypass, no anti-bot evasion, no cached-copy scraping. |

## Discovery strategy

RSS is available and populated (priority 1 in `docs/adding-a-source.md`), but the feed body is
an excerpt, so full text comes from the article pages. `_is_article_url` requires an
`www.graphic.com.gh` (or `graphic.com.gh`) `.html` path with ≥ 2 path segments and none of the
robots-disallowed prefixes.

## Two-phase acquisition (one connector, one `source_key`)

The same pattern `gh_gna_news` and `gh_parliament` use. `acquisition_requests()` cannot fetch —
it is a local-disk read only — so:

- **Run 1 (bootstrap):** the news RSS feed only → one `NewsArticleRef` record per feed item
  (`canonical_url`, `headline`, `discovery_rank`). No bodies. The engine ignores
  `NewsArticleRef`.
- **Run 2+:** `prepare_for_run` reads the previous release, orders records by `discovery_rank`,
  and `acquisition_requests()` returns the feed **plus the newest 25 article pages**. The parser
  emits full `NewsArticle` records for those, `NewsArticleRef` for the rest. The one-time
  refs→bodies transition sets `anomaly_threshold_override = 10.0`.

`_MAX_ARTICLES_PER_RUN = 25` (Graphic's feed window). `request_pacing_seconds: 0.5` — far below
the `bingbot` `Crawl-delay: 10`. Graphic publishes ~2.4 articles/hour; a 2-hourly crawl
fetching 25 bodies keeps up comfortably.

## RawArticle contract

`NewsArticle` payload is the **shared media shape** (`canonical_url`, `discovered_url`,
`source_native_id`, `headline`, `published_at`, `article_text`, `language`, `authors[]`,
`tags[]`, `lead_image_url`, `image_urls[]`) plus `discovery_rank`. **No `modified_at`** —
Graphic exposes none (like MyJoy, unlike GNA). `article_text` is the `itemprop="articleBody"`
container, HTML stripped to paragraph text (shared `mediaparse.html_to_paragraph_text`), with a
Graphic-specific `_trim_trailing_chrome` step that cuts the in-body newsletter CTA / "Read
also:" cross-link / share strip. `published_at` comes from the feed `<pubDate>` (RFC 2822),
falling back to the page's first `<time datetime>` (ISO 8601). Category → `tags[]`.

## MyJoy vs GNA vs Graphic

| Dimension | MyJoy | GNA | Graphic |
|---|---|---|---|
| Discovery | RSS (1 fetch) | front-page HTML | **RSS feed (1 fetch)** |
| Acquisition phases | 1 | 2 | **2** |
| Body source | RSS `content:encoded` | article page `entry-content` | **article page `itemprop=articleBody`** |
| Change detection | HTTP ETag/Last-Modified 304 | content_hash | content_hash |
| Date format | RFC 2822 `pubDate` | JSON-LD ISO 8601 | **RFC 2822 `pubDate`** (+ `<time>` fallback) |
| `modified_at` | absent | present | **absent** |
| Author | `dc:creator` | JSON-LD "GNA" | **`itemprop=author` (named journalist)** |
| Canonical URL | RSS `<link>`, tracking params stripped | page `<link rel=canonical>`, trailing slash | **page `<link rel=canonical>`, `.html` path kept** |
| CMS | WordPress | WordPress | **Joomla** |
| In-body chrome to trim | none | trailing "Edited by / Tags / Share" (minor) | **newsletter CTA + "Read also:" + share strip** |

**Shared abstractions extracted** (`src/screening_crawler/mediaparse.py`) now that three
connectors share the code verbatim: `html_to_paragraph_text`, `strip_tags`, `rfc822_to_utc_iso`,
`iso8601_to_utc_iso`, `reject_xml_doctype`. **NOT extracted:** the two-phase acquisition
(GNA discovers from HTML, Graphic from RSS — a shared base class would obscure that), the
canonical-URL rule (source-specific), the field set. No base connector class, no plugin
framework (`docs/media-crawler-architecture.md`).

## Incrementality

`change_detection: content_hash`. Run 1: 25 `NewsArticleRef`. Run 2: 25 `NewsArticle` (all
fetched). Steady state: 0 added / 0 removed between two runs a minute apart. Graphic's higher
velocity (~2.4/h) is well within the 25/run capacity.

## Failure behaviour

`QuarantineRequired` on: no feed artifact, a feed with zero `<item>`s, a feed declaring a
DOCTYPE/entity (`reject_xml_doctype`), a feed that is not well-formed XML, an article document
over 4 MB, a feed over 2 MB. A single unparseable article page (no `itemprop=articleBody`,
missing headline/date, body < 120 chars) is skipped, not raised. A target URL no longer in the
current feed is dropped (defensive cross-check).

## What this source is not

Not a historical archive. Not authoritative — `RELIABLE_MEDIA` supports a screening-engine
claim, never independently establishes a canonical PEP or sanctions fact. Stops at a
RawRecord-ready payload: no entity linking, no adverse/PEP interpretation, no Yente, no identity
resolution.
