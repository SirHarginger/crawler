# Media source: Ghanaian Times (`gh_ghanaian_times_news`)

The sixth live media source (Phase 8E). Connector: `datasets/gh_ghanaian_times_news/`.
`connector_type: json`, single-phase, `authority_tier: RELIABLE_MEDIA` (supporting evidence
only, never a canonical PEP/sanctions fact -- `docs/source-registry.md`'s trust model).

## Live audit (2026-09-03)

| Aspect | Finding |
|---|---|
| Canonical domain | `https://ghanaiantimes.com.gh` (New Times Corporation, Ghana's state-owned daily). `www.` 301-redirects to the apex. WordPress. Images on `ghanaiantimes.com.gh/wp-content/uploads/`. Server header `hcdn` (a CDN, not Cloudflare). |
| `robots.txt` | The plainest of all six media sources -- a standard Yoast block: `User-agent: *` / `Disallow:` (an empty `Disallow` value = allow everything) / `Sitemap: https://ghanaiantimes.com.gh/sitemap_index.xml`. **No llms.txt, no ai.txt, no Content-Signal response header, no AI/TDM reservation, no crawl-delay, no bot-specific User-agent block.** The RSS feed, the `/<slug>/` article pages, the WP REST API and the sitemap index are all allowed. **NOT blocked.** |
| RSS / Atom | **Working full-content feed** at `/feed/`: RSS 2.0, `<sy:updatePeriod>hourly</sy:updatePeriod>`, only **10 `<item>`s** deep, but each carries `<content:encoded>` with the complete article HTML body. |
| WordPress REST API | **Works** -- `GET /wp-json/wp/v2/posts?per_page=40&_embed=1` returns the newest 40 posts (`per_page` caps at 100), each with the full `content.rendered`, `date_gmt` / `modified_gmt`, `_embedded` author/media/terms. **This connector uses the REST API for the larger 40-item window** (vs 10 in the feed). |
| Discovery choice | The WP REST API. Single request per run, `connector_type: json`, single-phase -- the same shape as `gh_citi_news`, no `NewsArticleRef` bootstrap and no article-page refetch. |
| Sitemaps | `sitemap.xml` 301-redirects to `sitemap_index.xml` (Yoast). `news-sitemap.xml` -> 404. Not used. |
| Article structure | `link` = `https://ghanaiantimes.com.gh/<slug>/` -- **a single slug segment with a trailing slash; no date, no section**. `date_gmt` + `modified_gmt` always present (`modified_gmt` is bumped ~1 second past `date_gmt` on publish, so it differs on nearly every post -- a CMS artifact, retained verbatim as provenance). |
| Authors | The WordPress `_embedded.author` is **always the generic posting account "Admin1"** -- useless. The real journalist byline is a trailing paragraph the newsroom appends to staff-written bodies: `<p class="wp-block-paragraph">By: Jacob Aggrey</p>`, also `By KWAME SYNTHETIC &amp; BINTA MAHAMA` (caps, a second name after `&`/`&amp;`, a trailing comma). ~50% of a live window carried one; wire copy (`-AFP` / `- Reuters`) has none. |
| Body chrome | `content.rendered` ends with: a `<figure>` holding a `GTimeslogo` placeholder image; then the byline `<p>`; then a `<p>...#TimesNewsPlus</p>` digital-edition promo + a `<p>Follow our WhatsApp Channel now! ...</p>` line; and on **teaser / premium posts** the body is truncated after the lead with an inline `<a href="…timesnewsplus…">Read More</a>`. All removed at acquisition level. |
| Images | `_embedded['wp:featuredmedia'][0].source_url` plus in-body `<img>` under `.../wp-content/uploads/`, **excluding the "GTimeslogo" placeholder**. ~90% lead-image coverage on the live window. |
| Tags | Ghanaian Times posts carry WordPress *categories* ("News", "Hot!") but **no `post_tag` terms**, so `tags[]` is empty for every article (the field is optional). |
| Cadence (measured) | ~4.2 articles/hour weekday -- the fastest of the six sources (40 posts spanning 9.6 h in the live window). 40/run has ample headroom for a 2-hourly poll. |
| Anti-bot / rate | No WAF challenge for the identified transport. `change_detection: content_hash`. |

## Canonical URL

The WordPress `link` field -- already the canonical single-slug permalink with a trailing
slash. `_canonicalize` lowercases scheme/host, maps `www.ghanaiantimes.com.gh` -> the apex,
drops any query/fragment, and re-adds the trailing slash if a variant lacks it. The slug also
allows percent-escapes (WordPress URL-encodes a non-ASCII title character rather than dropping
it). The article-URL pattern is `^https://(?:www\.)?ghanaiantimes\.com\.gh/[a-z0-9%][a-z0-9%-]*/$`
-- **exactly one path segment**, which is what distinguishes an article from `/category/…/`,
`/author/…/` and other multi-segment routes.

## Content normalization

`_byline_and_body(content.rendered)` -> `(authors, article_text)`, acquisition-level only,
never summarised or rewritten:

1. remove the trailing `GTimeslogo` `<figure>`; remove `<iframe>` and `wp-embedded-content`
   blocks;
2. remove a bare `<p>Read More</p>` and any inline `<a …>Read More</a>` (the teaser-post
   truncation marker);
3. truncate at the first `<p>` (or block element) carrying a cross-promo marker
   (`You can now read the…`, `#TimesNewsPlus`, `TimesNewsPlus`, `Follow our WhatsApp Channel`,
   `ALSO READ`, `READ ALSO`, `RELATED STOR…`);
4. pull the last `<p>By: <name></p>` into `authors` -- splitting only on ` & ` / ` and `
   into at most two names, Title-casing an all-caps name, dropping house bylines
   ("Times Reporter", "Admin1"); cut that paragraph;
5. `mediaparse.html_to_paragraph_text` (strip markup, drop `script`/`style`/`figure`/
   `figcaption`, decode entities, keep paragraphs / names / dates / money / negation).

A post whose cleaned body is under 120 characters, or which lacks a headline / `date_gmt` / a
single-slug canonical URL, is **skipped**. A whole-response failure -- non-JSON, a non-array
JSON object, zero posts, or a response over 4 MB -- quarantines the snapshot.

> **Teaser / premium posts.** For a minority of articles the REST API returns only the lead
> paragraph(s) followed by a "Read More" link into the paid TimesNewsPlus edition. This
> connector keeps that lead verbatim (it is the publisher's real content for that URL; ~264-400
> chars on the live window) and removes the "Read More" + promo chrome. Such a truncated lead
> is genuine but short -- the engine's own `article_fingerprint` 200-char floor still governs
> whether it is eligible for dedup grouping.

## Incrementality

`change_detection: content_hash`; the shared release-to-release diff keys on
`(record_kind, canonical_url)` + per-record `content_hash`.

- **Run 1** (live, 2026-09-03): `PUBLISHED`, `release-3ed5603c…`, ~6 s, 1 request, **40
  `NewsArticle`**, 0 skipped. Body 264-12818 chars (median 2654); `modified_at` 40/40,
  `authors` 20/40, `tags` 0/40, `lead_image_url` 36/40. Coverage across politics/government
  (nine-board dissolution, NAM address, Chief Imam / optional Arabic), business, court, police
  (New Winneba mob attack).
- **Run 2** (byte-stable window): **`UNCHANGED`** -- diff `unchanged 40, added 0, removed 0`,
  no second Release, `previous_release_id` retained. The Gate 8C.1 remediation working on the
  third `content_hash` source (with Citi and 3News): before it an identical re-crawl of a
  `content_hash` source ended `VALIDATION_FAILED` at the immutable-release guard.

## Six-source comparison

| | MyJoy | GNA | Graphic | Citi | 3News | **Ghanaian Times** |
|---|---|---|---|---|---|---|
| `connector_type` | rss | html | rss | json | rss | **json** |
| Discovery | RSS feed | front-page HTML | RSS feed | WP REST | RSS feed | **WP REST** |
| Body source | feed `content:encoded` | article page | article page | REST `content.rendered` | article page (RSC blob) | **REST `content.rendered`** |
| Acquisition | single-phase | two-phase | two-phase | single-phase | two-phase | **single-phase** |
| Requests / run | 1 | 1 + ≤20 | 1 + ≤25 | 1 | 1 + ≤25 | **1** |
| `NewsArticleRef` kind | no | yes | yes | no | yes | **no** |
| `modified_at` | none | page markup | none | REST `modified_gmt` | `article:modified_time` | **REST `modified_gmt` (≈+1 s CMS bump)** |
| Byline source | `dc:creator` | JSON-LD = "GNA" | `itemprop=author` | `_embedded.author` | feed `<author>` "(Name)" | **trailing "By: <name>" body paragraph** (`_embedded.author` is always "Admin1") |
| Tags | `<category>` | JSON-LD `articleSection` | `<category>` | `post_tag` terms | `<category>` | **none (no `post_tag` terms)** |
| Canonical URL rule | strip tracking params | force trailing slash | keep `.html`, strip params | force trailing slash | strip trailing slash, `/<section>/<slug>` | **force trailing slash, single `/<slug>/`** |
| Feed-safety check | `reject_xml_doctype` | n/a (HTML) | `reject_xml_doctype` | non-empty JSON array | `reject_xml_doctype` | **non-empty JSON array** |
| Change detection | `etag_last_modified` (real 304) | `content_hash` | `content_hash` | `content_hash` | `content_hash` | **`content_hash`** |
| robots access signal | permissive | permissive | permissive | permissive | `Allow: /` + Content-Signal `ai-train=no` | **`Disallow:` (allow all), no directives** |
| Cadence (measured) | ~feed window | ~0.45 art/hr | ~2.4 art/hr | ~3.2 art/hr | ~3.5 art/hr | **~4.2 art/hr** |

## Shared helpers (`screening_crawler.mediaparse`)

Ghanaian Times reuses `html_to_paragraph_text`, `strip_tags`, `iso8601_to_utc_iso` unchanged.
It does not use `rfc822_to_utc_iso` / `reject_xml_doctype` (JSON, not XML -- the equivalent
guard is "non-empty JSON array") or `rank_prior_release_targets` (single-phase, no
`prepare_for_run`). The trailing-byline extraction and the "TimesNewsPlus" / "Read More" /
"GTimeslogo" chrome handling stay local to the connector (as Citi's Read-Also trim and
Graphic's newsletter trim do). Ghanaian Times and Citi now share the WP-REST parse shape
almost line for line, but the two differ in the byline source, the URL pattern and the chrome
markers -- **still no base connector class, no plugin framework**; the sixth-connector review
found no new genuinely-verbatim duplication worth extracting.

## What this source is NOT

- Not a historical archive. ~40 posts per REST window; older posts roll off. An article
  dropping out of the window is **not** a deletion/retraction.
- Not an establisher of canonical facts. `RELIABLE_MEDIA` -> supporting evidence only, even
  though the publisher (New Times Corporation) is state-owned.
- No image bytes, no face/vision processing, no entity/PEP/sanctions interpretation -- the
  connector stops at a RawRecord-ready `NewsArticle` payload (`docs/architecture.md`'s boundary).
