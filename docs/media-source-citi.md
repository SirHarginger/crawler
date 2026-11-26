# Media source: Citi Newsroom (`gh_citi_news`)

The fourth live media source (Phase 8C). Connector: `datasets/gh_citi_news/`.
`connector_type: json`, `authority_tier: RELIABLE_MEDIA` (supporting evidence only, never a
canonical PEP/sanctions fact -- `docs/source-registry.md`'s trust model).

## Live audit (2026-09-02)

| Aspect | Finding |
|---|---|
| Canonical domain | `https://www.citinewsroom.com` (apex `citinewsroom.com` serves the same site; the WordPress `link`/`guid` and every `<link rel=canonical>` use the `www.` host). |
| Platform | WordPress (JNews theme), behind Cloudflare (`server: cloudflare`, `cf-ray` on every response). |
| `robots.txt` | **Fully permissive.** Verbatim: `User-agent: *` / `Allow: /` / `Sitemap: https://citinewsroom.com/sitemap.xml`. No `Disallow`, no `Crawl-delay`. |
| llms.txt / ai.txt | `/llms.txt`, `/ai.txt`, `/.well-known/ai.txt` all `404`. No `Content-Signal` response header. No AI-bot-specific `User-agent` block. **NOT blocked.** |
| Cloudflare vs. an identified crawler | A generic fetcher (the WebFetch tool) gets `403` on content URLs; the project's own identified transport (`User-Agent: screening-crawler/<version>`, plain stdlib GET, no stealth) gets **HTTP 200 on every URL** -- `robots.txt`, `/feed/`, `/wp-json/wp/v2/posts`, the homepage, `sitemap.xml`. The connector uses that same transport. No identity spoofing, no WAF evasion. |
| RSS / Atom | **None usable.** `/feed/` and `/?feed=rss2` both `302`-redirect to the homepage (served as HTML). `/comments/feed/` `403`s. Same situation as GNA. |
| WordPress core sitemap | `sitemap.xml` (aliased by the `xml-sitemap-feed` plugin to `wp-sitemap.xml`): a `<sitemapindex>` of 66 `wp-sitemap-posts-post-N.xml` pages (~131k posts archive), a categories sitemap, a users sitemap, **and `sitemap-news.xml`**. |
| Google News sitemap | `sitemap-news.xml` -- 125 recent URLs, each with `<news:publication_date>` and `<news:title>` (no body). Covers ~47 h at fetch time (~2.6 articles/hour). Usable as a cross-check / fallback discovery source; not the connector's primary path. |
| **WordPress REST API** | `GET /wp-json/wp/v2/posts?per_page=40&_embed=1` -> a JSON array of the newest 40 posts, ordered by date desc. **Each post already carries the full body** (`content.rendered`), `date_gmt` + `modified_gmt`, `link` (canonical dated permalink), `_embedded.author[0].name` (real named journalist), `_embedded['wp:term']` (category + `post_tag` names), `_embedded['wp:featuredmedia'][0].source_url` (lead image). `X-WP-Total: 131331`, `per_page` caps at 100 (`101` -> HTTP 400). ~20 KB per embedded post (~815 KB for 40). |
| Article structure (page, for reference) | `<link rel="canonical">` == the REST `link` exactly (trailing slash, `www.`); a slash-less URL `301`s to it. |
| Body chrome | `content.rendered` is clean `<p>` prose plus, on some posts: inline `<img srcset>` (harvested for `image_urls[]`, markup stripped from text), `<p>&nbsp;</p>` (drops to empty), and a trailing `<p><strong>Read Also:</strong></p>` + `<blockquote class="wp-embedded-content">` card + hidden `<iframe class="wp-embedded-content">` + occasional YouTube `<iframe>` -- all removed before text extraction (see "Content normalization"). No `<script>` seen in any sampled body. |
| Timestamps | `date_gmt` and `modified_gmt`, both UTC, always present. `modified_gmt` genuinely differs from `date_gmt` on edited posts (~28% of a 40-post window). **Citi is the first media source with a real source-provided modification time** (GNA derives one from page markup; MyJoy and Graphic expose none). |
| Authors | `_embedded.author[0].name` -- a real named journalist, 100% coverage on the sampled window. Generic house bylines ("Citinewsroom", "Web Manager") are dropped, never stored as a person. Co-Authors-Plus `coauthors` (term ids only) are not resolved. |
| Images | `_embedded['wp:featuredmedia'][0].source_url` (100% coverage) plus any in-body `<img>` under `citinewsroom.com/wp-content/uploads/`. URLs only -- no bytes downloaded, no recognition, no external image search. |
| Anti-bot / rate | Cloudflare, `cf-cache-status: MISS`, `Cache-Control: private, max-age=86400` on the REST endpoint -- **not a reliable conditional-GET (304) target**, so `change_detection: content_hash`. No WAF challenge for the identified transport. |
| Connector strategy | **Single-phase.** One JSON request per run (`per_page=40&_embed=1`). No `prepare_for_run`, no `NewsArticleRef` bootstrap, no `discovery_rank`, no article-page refetch -- the REST response is the complete acquisition. |

## Canonical URL

The WordPress `link` field, which is already the canonical dated-permalink form
(`https://www.citinewsroom.com/YYYY/MM/<slug>/`, trailing slash). `_canonicalize` only
lowercases scheme/host, drops any query/fragment, and re-adds the trailing slash if a variant
lacks it. The slug can contain **percent-escapes** -- WordPress URL-encodes a non-ASCII
character in the title rather than dropping it (e.g. `GH¢` -> `gh%c2%a2`), so the article-URL
pattern allows `%` and hex digits in the slug. The percent-encoded form is kept verbatim (it
is what the publisher's own `<link rel=canonical>` uses and what round-trips to fetch).

## Content normalization

`content.rendered` -> `article_text` is acquisition-level cleanup only, never summarised or
rewritten:

1. remove `<blockquote|iframe class="...wp-embedded-content...">...</...>` (the internal-link
   oEmbed card and its hidden preview iframe);
2. remove any remaining `<iframe>...</iframe>` (YouTube/tweet embeds -- no article prose);
3. cut everything from a `<p>[formatting]Read Also:` marker onward (trailing internal-link promo);
4. `mediaparse.html_to_paragraph_text` (strip markup, drop `script`/`style`/`figure`/
   `figcaption`, decode entities, keep paragraph boundaries, names, dates, money, negation).

A post whose cleaned body is under 120 characters, or which lacks a headline / `date_gmt` / a
dated-article `link`, is skipped (never defaulted). A whole-response failure -- non-JSON, a
non-array JSON object (a WP REST error), zero posts, or a response over 3 MB -- quarantines the
snapshot.

## Incrementality

`change_detection: content_hash`; the shared release-to-release diff keys on
`(record_kind, canonical_url)` + per-record `content_hash`.

- **Run 1** (live, 2026-09-02): `PUBLISHED`, `release-807b21fc…`, 40 discovered / 40 produced,
  **40 `NewsArticle`** (no refs -- single-phase). Body 779–6423 chars; `published_at` 40/40,
  `modified_at` 12/40, `authors` 35/40, `tags` 40/40, `lead_image_url` 40/40.
- **Run 2** (live, same output dir, ~2 min later): fetched fresh (`HTTP 200`), parsed 40, the
  diff computed `previous_record_count=40, added=0, amended=0, removed=0, unchanged=40`
  (Citi had published nothing in the interval), passed the anomaly gate -- then the immutable
  release builder computed the **same content-derived release id** and refused to overwrite it.
  No duplicate explosion; no false deletion.

### Known rough edge (shared run engine, not Citi-specific)

`run.py` sets the terminal `UNCHANGED` state only on an HTTP `304`. A `content_hash` source
whose upstream bytes are genuinely stable between polls (Citi's REST endpoint offers no `304`)
therefore ends an identical re-crawl in `VALIDATION_FAILED` at the "immutable release already
exists" guard, rather than a clean `UNCHANGED`. GNA and Graphic never hit this because their
front-page / feed bytes shift every poll (ordering, timestamps, new items). With the
`every_2_hours` schedule and Citi's ~3 articles/hour weekday rate a poll almost always sees new
content; a quiet overnight window could trip it. **Recommended follow-up:** a "diff is empty ->
`UNCHANGED`, skip the release build" short-circuit in `run.py`, applied to every `content_hash`
source. Out of Phase 8C scope (no run-engine redesign this phase). The deterministic
`test_second_run_incrementality_added_amended_removed_unchanged` covers the diff accounting for
a window that genuinely moves (one post edited, one rolled off, one new).

## Four-source comparison

| | MyJoy (`rss`) | GNA (`html`) | Graphic (`rss`) | **Citi (`json`)** |
|---|---|---|---|---|
| Discovery | RSS feed | Front page HTML | RSS feed | **WP REST `/wp-json/wp/v2/posts`** |
| Body source | Feed `content:encoded` (inline) | Article page | Article page | **REST `content.rendered` (inline)** |
| Acquisition | Single-phase | **Two-phase** (refs -> bodies) | **Two-phase** (refs -> bodies) | **Single-phase** |
| Requests / run | 1 | 1 + up to 20 | 1 + up to 25 | **1** |
| `NewsArticleRef` kind | no | yes | yes | **no** |
| `discovery_rank` | no | yes | yes | **no** |
| `modified_at` | none | derived from page markup | none | **source `modified_gmt` (real)** |
| Canonical URL rule | strip tracking params | force trailing slash | keep `.html` path, strip tracking params | **keep dated permalink, force trailing slash** (percent-escapes allowed) |
| Feed-safety check | `reject_xml_doctype` | n/a (HTML) | `reject_xml_doctype` | **valid non-empty JSON array** |
| Conditional GET | ETag/Last-Modified (real 304 seen) | content_hash | content_hash | content_hash (no reliable 304) |
| Change detection | `etag_last_modified` | `content_hash` | `content_hash` | `content_hash` |
| Authors | `dc:creator` (named) | JSON-LD `author` = "GNA" | `itemprop=author` (named) | `_embedded.author[0].name` (named) |
| Cadence (measured) | ~feed window | ~0.45 art/hour | ~2.4 art/hour | **~3.2 art/hour** |

## Shared helpers (`screening_crawler.mediaparse`)

Citi reuses `html_to_paragraph_text`, `strip_tags`, `iso8601_to_utc_iso` unchanged. It does
**not** use `rfc822_to_utc_iso` (no RSS) or `reject_xml_doctype` (JSON, not XML -- the
equivalent guard is "parses as a non-empty JSON array"). The `Read Also:` / wp-embedded chrome
trim stays local to the connector, the same way Graphic's newsletter-chrome trim does.

GNA and Citi now share the *same* canonical-URL rule (lowercase scheme/host, drop query +
fragment, force trailing slash) -- 4 lines, verbatim. Per the "extract at the third adopter"
bar `mediaparse.py` itself was created under, this is **not** extracted yet (2 adopters).
Noted for connector #5.

## What this source is NOT

- Not a historical archive. `~131k` posts exist; this connector only ever sees the newest 40.
  An article dropping out of that window is **not** a deletion/retraction.
- Not an establisher of canonical facts. `RELIABLE_MEDIA` -> supporting evidence only.
- No image bytes, no face/vision processing, no entity/PEP/sanctions interpretation -- the
  connector stops at a RawRecord-ready `NewsArticle` payload (`docs/architecture.md`'s boundary).
