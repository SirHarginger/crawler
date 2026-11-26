# Media source: 3News (`gh_3news_news`)

The fifth live media source (Phase 8D). Connector: `datasets/gh_3news_news/`.
`connector_type: rss`, two-phase, `authority_tier: RELIABLE_MEDIA` (supporting evidence only,
never a canonical PEP/sanctions fact -- `docs/source-registry.md`'s trust model).

## Live audit (2026-09-02)

| Aspect | Finding |
|---|---|
| Canonical domain | `https://3news.com` (Media General Ghana). `www.3news.com` also serves (no redirect); the RSS `<link>` and every `<link rel=canonical>` use the apex `3news.com`. Article images are on `media.3news.com`. |
| Platform | A **Next.js App Router** front end (robots disallows `/_next/`, `/callback`, `/sign-in`, `/my-account`, `/api/`) behind Cloudflare. The WordPress REST API is **disabled** (`/wp-json/wp/v2/posts` returns an HTML page, not JSON). The RSS feed is served by a custom "3News RSS Generator". |
| `robots.txt` | Two blocks. The Cloudflare-managed block: `User-agent: *` -> `Content-Signal: search=yes,ai-train=no,use=reference` + `Allow: /`, then `Disallow: /` for a list of named crawlers. 3News's own block: `User-agent: *` -> `Allow: /` with `Disallow` only on `/api/`, `/admin/`, `/_next/`, `/callback`, `/sign-in`, `/my-account`, then another `Disallow: /` list of named AI-training crawlers. **The RSS feed (`/feed.xml`), the `/<section>/<slug>` article pages and the sitemap index are all `Allow`ed for `*`.** |
| Blocked crawler names | ClaudeBot, anthropic-ai, Claude-Web, GPTBot, ChatGPT-User, CCBot, Bytespider, Diffbot, Amazonbot, Applebot-Extended, Google-Extended, meta-externalagent, CloudflareBrowserRenderingCrawler. **This connector's User-Agent is `screening-crawler/<version>`** -- not any of those, not spoofed, and it falls under `User-agent: *` -> `Allow: /`. **NOT blocked.** |
| Content-Signal | `search=yes, ai-train=no, use=reference` -- an Article 4 EU DSM Directive text-and-data-mining reservation. The screening engine's use is consistent with it: content is **indexed for retrieval** (`search=yes`), stored as **reference evidence** surfaced as headline + link + short summary against a canonical entity (`use=reference`), and **no model is trained or fine-tuned on it** (`ai-train=no` -- Phase 6 media classification has no approved model runtime and runs a deterministic path). A future model-runtime phase that trains on, or fully reproduces, 3News content would breach this signal and must re-audit first. Recorded in `metadata.yml`'s `redistribution_basis`. |
| RSS / Atom | **Working** `https://3news.com/feed.xml` (`/feed/` and `/feed` `30x`-redirect to it). RSS 2.0, ~50 `<item>`s across the news, business, sports, football, showbiz and world sections. `<lastBuildDate>`, `<ttl>60`. |
| Feed item fields | `<title>` (CDATA), `<link>` = the canonical `https://3news.com/<section>/<slug>` (no trailing slash, no `.html`, no date in path), `<description>` = **one-sentence excerpt only** (never `content:encoded`), `<pubDate>` (RFC 2822), `<author>` = `"email (Name)"` (a real journalist, or the generic house byline `"editorial@3news.com (3News Editorial Team)"`), `<guid isPermaLink="true">` = the link, `<category>` (CDATA, e.g. "News"), `<enclosure url="…" type="image/jpeg">` on `media.3news.com`. |
| Sitemaps | `sitemap.xml` is a `<sitemapindex>` (child sitemaps back to 2012 + `news-sitemap.xml`, `author-sitemap.xml`, `section-sitemap.xml`, `video-sitemap.xml`). `news-sitemap.xml` was served **empty** (`<urlset></urlset>`) at audit time -- not usable. Discovery is the RSS feed. |
| Article structure | `<link rel="canonical">` == the feed `<link>` exactly. `<meta property="article:published_time">` and `<meta property="article:modified_time">` (ISO 8601, millisecond precision, `Z`). A JSON-LD `NewsArticle` node (`headline`, `description`, `datePublished`, `dateModified`, `author.name`, `image.url`) -- **but no `articleBody`**. |
| Article body | The page is React-server-rendered; the article body is embedded as a **length-prefixed text blob in the RSC stream**: `self.__next_f.push([1,"…<ref>:T<hexlen>,<html>…"])`. This connector reconstructs the stream from the `__next_f.push` calls and takes the longest `T`-blob whose payload starts with a block tag -- clean `<p>` prose, no in-page chrome (the "Stay informed" newsletter block and the author bio are separate plain-HTML `<p>`s, not in the blob). |
| Timestamps | `article:published_time` + `article:modified_time`, both always present. **3News is the third media source with a real source-provided modification time** (with GNA and Citi; MyJoy and Graphic expose none). |
| Authors | The `"(Name)"` part of the feed `<author>`, falling back to the JSON-LD `author.name`. Generic house bylines ("3News Editorial Team", "Publishing Desk") are dropped, never stored as a person. ~68% of a live window carried a named byline. |
| Images | The feed `<enclosure>` URL (on `media.3news.com`), falling back to `<meta property="og:image">` or the JSON-LD `image.url`. URLs only -- no bytes downloaded, no recognition, no external image search. Some URLs contain unencoded spaces (e.g. `…/WhatsApp Image 2026-09-02 at 16.46.58.jpg`) -- kept verbatim (the publisher's own asserted value; metadata only, never fetched). |
| Anti-bot / rate | Cloudflare; no WAF challenge for the identified transport. `change_detection: content_hash`. |
| Connector strategy | **Two-phase** (the `gh_gna_news` / `gh_graphic_news` pattern): the bootstrap run fetches the feed only and emits `NewsArticleRef` records; every run after that fetches the feed + the newest 25 article pages the previous run named (by `discovery_rank`), emitting full `NewsArticle` records. `prepare_for_run` reads the previous release off local disk (never a live pre-fetch) via the shared `mediaparse.rank_prior_release_targets`. |

## Canonical URL

The page's `<link rel="canonical">` (== the feed `<link>`): `https://3news.com/<section>/<slug>`
-- **no trailing slash, no `.html`, no date segment**. `_canonicalize` lowercases scheme/host,
maps `www.3news.com` -> `3news.com`, drops any query/fragment, and **strips a trailing slash**
(the opposite of `gh_gna_news` / `gh_citi_news`, which force one -- so this rule stays
per-connector, not shared).

## Content normalization

`_rsc_article_body(html)` -> `article_text`:

1. Reconstruct the RSC stream: JSON-decode every `self.__next_f.push([1,"…"])` argument and
   concatenate.
2. Find every length-prefixed text blob: a newline, a hex ref, `:T`, a hex **byte**-length, a
   comma, then that many UTF-8 bytes.
3. Take the longest blob whose payload begins with a block tag (`<p`, `<h`, `<div`, `<ul`,
   `<ol`, `<blockquote`) -- this excludes the JSON-LD blob (`{…`) and SVG-path blobs (`M12…`).
4. `mediaparse.html_to_paragraph_text` (strip markup, drop `script`/`style`/`figure`/
   `figcaption`, decode entities, keep paragraph boundaries, names, dates, money, negation).

A page whose cleaned body is under 120 characters, or which has no RSC body blob, or lacks a
headline / publication date / dated-article canonical URL, is **skipped** (never defaulted). A
whole-feed failure -- not well-formed XML, a declared DOCTYPE/entity
(`mediaparse.reject_xml_doctype`), zero `<item>`s, a feed over 2 MB, or a snapshot with no feed
artifact -- quarantines. An article document over 5 MB is refused before parsing.

> Acquisition-level cleanup only. The publisher's text is captured verbatim, including obvious
> editorial typos in the source (one live article's own RSC blob read "Students at year. Senior
> High School…" where the school name should be -- the connector faithfully reproduces the
> publisher's body, it does not correct it).

## Incrementality

`change_detection: content_hash`; the shared release-to-release diff keys on
`(record_kind, canonical_url)` + per-record `content_hash`.

- **Run 1** (live, 2026-09-02): `PUBLISHED`, `release-c115bc7c…`, 50 discovered / 50 produced,
  **50 `NewsArticleRef`** (bootstrap), ~1.8 s, 1 request.
- **Run 2** (enriched): `PUBLISHED`, `release-1421c0dc…`, ~80 s (feed + 25 article pages at
  0.5 s pacing). **25 `NewsArticle` + 25 `NewsArticleRef`**; diff `added 25, removed 25,
  unchanged 25` -- the 25 URLs that gained a body flip from `(NewsArticleRef, url)` to
  `(NewsArticle, url)`; the total record count is unchanged (50), so the anomaly gate is a
  no-op (the one-time `anomaly_threshold_override = 10.0` is belt-and-braces). Body 1189-7822
  chars; `modified_at` 25/25, `authors` 17/25, `tags` 25/25, `lead_image_url` 25/25.
- **Run 3** (steady state, ~1 min later, feed byte-stable): **`UNCHANGED`** -- diff
  `unchanged 50, added 0, removed 0`, no third Release built, `previous_release_id` retained.
  This is the Gate 8C.1 remediation working on a second `content_hash` source: before it, an
  identical re-crawl of a `content_hash` source ended in `VALIDATION_FAILED` at the
  immutable-release guard.

## Five-source comparison

| | MyJoy | GNA | Graphic | Citi | **3News** |
|---|---|---|---|---|---|
| `connector_type` | rss | html | rss | json | **rss** |
| Discovery | RSS feed | front-page HTML | RSS feed | WP REST | **RSS feed** |
| Body source | feed `content:encoded` | article page (`entry-content`) | article page (`itemprop=articleBody`) | REST `content.rendered` | **article page (Next.js RSC blob)** |
| Acquisition | single-phase | two-phase | two-phase | single-phase | **two-phase** |
| Requests / run | 1 | 1 + ≤20 | 1 + ≤25 | 1 | **1 + ≤25** |
| `NewsArticleRef` kind | no | yes | yes | no | **yes** |
| `discovery_rank` | no | yes | yes | no | **yes** |
| `modified_at` | none | page markup | none | REST `modified_gmt` | **`article:modified_time` (real)** |
| Canonical URL rule | strip tracking params | force trailing slash | keep `.html`, strip tracking params | force trailing slash (percent-escapes ok) | **strip trailing slash, `/<section>/<slug>`** |
| Feed-safety check | `reject_xml_doctype` | n/a (HTML) | `reject_xml_doctype` | non-empty JSON array | **`reject_xml_doctype`** |
| Change detection | `etag_last_modified` (real 304) | `content_hash` | `content_hash` | `content_hash` | **`content_hash`** |
| Named byline | `dc:creator` | JSON-LD `author` = "GNA" | `itemprop=author` | `_embedded.author` | **feed `<author>` "(Name)" + JSON-LD** |
| robots access signal | permissive | permissive | permissive | permissive | **`Allow: /` + Content-Signal `ai-train=no, use=reference`** |
| Cadence (measured) | ~feed window | ~0.45 art/hr | ~2.4 art/hr | ~3.2 art/hr | **~3.5 art/hr** |

## Shared helpers (`screening_crawler.mediaparse`)

3News reuses `html_to_paragraph_text`, `strip_tags`, `rfc822_to_utc_iso`, `iso8601_to_utc_iso`,
`reject_xml_doctype` unchanged. It is the **third adopter** of the two-phase `prepare_for_run`
body, so that logic was extracted this phase to `mediaparse.rank_prior_release_targets`
(read the prior release off disk, collect distinct article URLs by `discovery_rank`, return the
newest N + whether the release already carried bodies) and `gh_gna_news` / `gh_graphic_news` /
`gh_3news_news` now all call it. The RSC-blob body extraction stays local to this connector
(like Graphic's chrome trim, GNA's Yoast-LD parse). **Still no base connector class, no plugin
framework.**

## What this source is NOT

- Not a historical archive. ~50 items in the feed at a time; older items roll off. An article
  dropping out of the feed is **not** a deletion/retraction.
- Not an establisher of canonical facts. `RELIABLE_MEDIA` -> supporting evidence only.
- No image bytes, no face/vision processing, no entity/PEP/sanctions interpretation -- the
  connector stops at a RawRecord-ready `NewsArticle` payload (`docs/architecture.md`'s boundary).
