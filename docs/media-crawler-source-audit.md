# Media crawler source audit (Priority 2 groundwork)

Real, direct-fetch findings only — no assumed URLs or structures. This is the scaffolding-stops-
here deliverable for this session's media-crawler priority: a verified source audit and an
architecture recommendation, not yet a built/tested connector. Building the first real connector
is the next concrete step, not attempted this session per the user's own "stop there if
necessary" direction once Priority 1 (Ghana historical PEP coverage) was complete.

## Publishers checked (of the task's named initial five)

| Publisher | Reachable | robots.txt | RSS | Sitemap | Verdict |
|---|---|---|---|---|---|
| **MyJoyOnline** (`myjoyonline.com`) | 200 | Permissive (`Disallow: /wp-admin/` only; explicit `Mediapartners-Google: Allow: /`) | **Real, working** `/feed/` -- standard WordPress RSS 2.0, verified live: title, link, `dc:creator` (author), `pubDate`, multiple `category` tags, `description`, and **`content:encoded` with the full article HTML body inline** (no separate article-page fetch needed for text) | **Real, working** `news-sitemap.xml` -- Google News Sitemap format (`news:publication`, `news:publication_date`, `news:title` per URL) -- a second, complementary discovery mechanism | **Strongest candidate for the first real connector.** Both discovery mechanisms work, full content is in the feed itself, no AI-bot block found. |
| **Ghana News Agency** (`gna.org.gh`) | 200 | Permissive (WordPress default + Yoast SEO block; only admin/search paths disallowed), real `wp-sitemap.xml` | `/feed/` redirects (301) to the homepage, not a working feed at that path -- the WordPress install may live under a different path (robots.txt references `/web/wp-admin/`, suggesting a `/web/` prefix, but `/web/feed/` also 404'd); `/?feed=rss2` also redirects without landing on a confirmed feed this session | `wp-sitemap.xml` exists (not yet inspected for structure) | Real, permissive source, but the actual feed/discovery path needs more investigation before a connector can be written -- not resolved this session. |
| **Graphic Online** (`graphic.com.gh`) | 200 | Requires a real User-Agent (bare `curl` gets HTTP 406); Joomla-based, not WordPress. General `Allow` rules for static assets, explicit `bingbot` allowance with `Crawl-delay: 10`, several `Disallow` paths (`/archive/`, `/item/`, admin paths) | Guessed `/feed/` path 404'd -- Joomla's actual feed convention (if any) wasn't identified this session | Not checked | More bot-sensitive than the WordPress sites (406 on a generic UA); real feed/discovery mechanism unidentified. Needs its own investigation before a connector. |
| **Citi Newsroom** (`citinewsroom.com`) | 200 (identified crawler; a generic fetcher gets Cloudflare `403`) | **Fully permissive** -- `User-agent: * / Allow: /`, no `Disallow`, no `Crawl-delay`; no llms.txt/ai.txt/Content-Signal | None usable (`/feed` `302` -> home) | `wp-sitemap.xml` + `sitemap-news.xml` (Google News, dated) | **Built (Phase 8C), `connector_type: json`.** WordPress REST `/wp-json/wp/v2/posts?_embed=1` returns the full body + `date_gmt`/`modified_gmt` + byline + tags + image in one response -> single-phase connector, no article-page refetch. See `docs/media-source-citi.md`. |
| **3News** (`3news.com`, Media General Ghana) | 200 (identified crawler; named AI/crawler bots get Cloudflare `403`) | `User-agent: *` -> `Allow: /` (only `/api/`, `/admin/`, `/_next/`, auth routes disallowed) + a Cloudflare-managed `Content-Signal: search=yes,ai-train=no,use=reference` reservation | **Working** `/feed.xml` (RSS 2.0, ~50 items, **excerpt-only** -- no `content:encoded`) | `sitemap.xml` is a `<sitemapindex>`; `news-sitemap.xml` was served empty at audit | **Built (Phase 8D), `connector_type: rss`, two-phase.** WP REST disabled; the article body is extracted from the Next.js RSC stream. Real `article:modified_time`. See `docs/media-source-3news.md`. |
| **Ghanaian Times** (`ghanaiantimes.com.gh`, New Times Corporation) | 200 (identified crawler) | The plainest of the six: standard Yoast `User-agent: * / Disallow:` (allow-all), only declaring the sitemap. No llms.txt / ai.txt / Content-Signal / TDM directive / crawl-delay. | **Working full-content** `/feed/` (RSS 2.0, `content:encoded`, only 10 items) | `sitemap_index.xml` (Yoast); `news-sitemap.xml` -> 404 | **Built (Phase 8E), `connector_type: json`, single-phase.** WordPress with both a full-content feed and a working WP REST API; the connector uses the REST API's 40-item window. Byline from the trailing "By: <name>" body paragraph (`_embedded.author` is always "Admin1"). See `docs/media-source-ghanaian-times.md`. |
| others | no further Ghana media publisher is scoped | — | — | — | A seventh publisher is a future phase, if the `media_dedup_v2` readiness re-check ever needs more hard negatives. |

## Recommendation

Build the **first real connector for MyJoyOnline**, using its RSS feed as primary discovery
(complete article text already included, no second fetch needed for the body) and the
`news-sitemap.xml` as a secondary/cross-check discovery path. This is the smallest, most
reliable first step toward Gate 2 ("the first publishers reliably produce normalized RawArticle
releases") — a single well-tested connector, not partial coverage of three.

GNA and Graphic Online are real, permissive, and worth pursuing next, but each needs its own
short discovery-mechanism investigation (GNA's actual feed path; Graphic's Joomla-native
mechanism, if one exists, or a sitemap/category-archive fallback) before a connector can be
written to the same standard as `gh_parliament`'s existing real connector.

## Architecture recommendation: HTTP client for media sources

The crawler's existing `urllib`-only policy (`transport.py`) was a deliberate choice for a
handful of known, low-frequency, mostly-XML government sources. A broader, more heterogeneous
media source set benefits from connection pooling, HTTP/2, and more robust redirect/charset
handling. Recommendation: introduce `httpx` **scoped to media-category sources only** (it is
already a pinned dependency on the screening-engine side, so no new supply-chain surface for the
project overall) -- existing government-source connectors keep using `urllib` unchanged. This is
a real architectural decision, written down here rather than made silently; not implemented this
session (no connector code was written yet to need it).

## Contract sketch (not implemented)

Following the existing `RawRecord`/`ParsedRecord` pattern (`raw_record.py`, `source.py`), a news
article's `native` payload would carry, where each publisher's feed actually provides it (never
padded with nulls the source doesn't assert):

```
headline, subtitle, authors[], published_at, modified_at, section, tags[],
article_text, language, lead_image_url, canonical_url, discovered_url,
content_hash
```

`record_kind` would be a new value (e.g. `"NewsArticle"`) distinct from the existing
`"PepOccupancyAssertion"`/roster kinds -- the crawler produces this raw shape only; classification,
deduplication, and entity association all remain screening-engine's job per the existing
crawler/engine boundary (`docs/decisions/crawler-engine-boundary.md`), unchanged and unbuilt this
session (Workstreams C-F were explicitly deferred).

## Robots/rate-limit discipline confirmed

No `Disallow` on article content and no AI-specific bot exclusion was found for any of the three
publishers checked -- a materially different, more permissive signal than the two Gazette
archives investigated for Ghana PEP coverage (see `docs/ghana-pep-coverage.md`, screening-engine
repo), which explicitly opt out. A future connector should still set a real, identifying
User-Agent, honor any `Crawl-delay` (Graphic Online states 10s for `bingbot`; applying the same
to a new connector by default is the conservative choice), and use `request_pacing_seconds`
(already a real `SourceConfig` field) rather than assuming absence of an explicit rule means no
pacing is needed.
