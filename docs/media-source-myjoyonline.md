# Media source: MyJoyOnline (`gh_myjoyonline_news`)

The first live media acquisition vertical slice this repository ships: real discovery, real
HTTP acquisition, a real `RawRecord` per article, a real published release, and a real second
run proving incremental behavior. `datasets/gh_myjoyonline_news/` -- `metadata.yml`, `fields.yml`,
`crawler.py`.

## Re-verification (2026-09-01, this session)

The prior session's source audit (`docs/media-crawler-source-audit.md`) was re-checked directly,
not assumed:

| Check | Result |
|---|---|
| `robots.txt` | Still permissive: `Disallow: /wp-admin/` only for all agents, explicit `Mediapartners-Google: Allow: /`. No AI-bot-specific rule, no `Content-Signal` directive of any kind (contrast with the Ghana gazette archives in `docs/ghana-pep-coverage.md`, which explicitly opt out). |
| `https://www.myjoyonline.com/feed/` | `HTTP/2 200`, `content-type: application/rss+xml; charset=UTF-8`, real `ETag` and `Last-Modified` response headers, `content-length: 304534`. |
| Feed structure | Standard WordPress RSS 2.0. 50 `<item>`s in the live document, every one carrying `title`, `link`, `dc:creator`, `pubDate`, at least one `category`, `guid` (`isPermaLink="false"`, a stable `?p=<id>` reference), `description`, and full article HTML inline via `content:encoded`. One `<media:content>` (a lead image URL) was present on most items checked. Zero duplicate `<link>` values across the 50 items. |
| `news-sitemap.xml` | Also live and well-formed (Google News Sitemap format: `loc`/`news:publication_date`/`news:title`) -- title+date+URL only, no article body. Confirmed as a real secondary discovery mechanism, not implemented this session (see "Discovery strategy" below). |

## Live crawl results (this session, real production feed)

Three real `screening-crawler crawl gh_myjoyonline_news` runs against the live feed, in sequence:

| Run | Result | Detail |
|---|---|---|
| 1 (first ever) | `PUBLISHED` | 50 discovered, 50 produced, 0 field-coverage quarantine findings. `diff_summary`: 50 added (no previous release to compare against), 0 removed/amended/unchanged. |
| 2 (immediate rerun, same feed content) | `UNCHANGED` | Real HTTP `304` via `ETag`/`If-None-Match` -- zero parsing, zero new release, proving the conditional-GET short circuit works. |
| 3 (after the live feed actually changed -- observed by polling `ETag` until it changed) | `PUBLISHED` | `diff_summary`: **50 unchanged in the window, 45 unchanged, 3 amended, 2 added, 2 removed, net `percentage_delta: 0.0`** -- exactly the expected shape for a rolling ~50-item window: two articles were newly published, two older ones rolled off the window (not deleted -- see `dataset_scope`'s explicit warning against that inference), and three already-known articles had minor content changes the diff engine correctly flagged as `amended` rather than silently ignored or double-counted. No duplicate explosion; `anomaly_threshold: 0.9` was nowhere close to being tripped (`percentage_delta: 0.0`). |

Representative real article text was inspected directly from `raw_records.ndjson` in run 1's
published release (not just record counts) -- clean, paragraph-joined, no leaked HTML/script
markup, real bylines (e.g. "Mishael Quaynor"), real Ghana-specific content (Asante Kotoko/Ghana
Premier League, GIIF/SIGA state-ownership reporting).

## Discovery strategy

**RSS is the sole discovery+acquisition mechanism in this v1 connector.** Decision, not an
oversight:

- `content:encoded` already carries the complete article HTML body inline -- no second fetch of
  the canonical article page is needed to get full text, unlike a feed that publishes only a
  summary.
- `news-sitemap.xml` was re-verified as real and complementary (broader/faster-updating URL
  discovery, no body text) but is **not** wired in this session -- one well-tested discovery path
  is the smaller, more defensible first step than two partially-integrated ones; adding it later
  is a real, scoped enhancement (see "Known limitations" below), not a redesign.
- Fetching each canonical article page in addition to the feed was considered (it would recover
  `modified_at` and possibly richer metadata) and deliberately deferred: it roughly doubles
  request volume against the publisher for marginal gain in v1, and this feed's `content:encoded`
  already satisfies the article-text requirement completely. Documented here as a real trade-off,
  not silently skipped.

## HTTP client

Unchanged: `screening_crawler.transport.HttpFetchTransport` (stdlib `urllib`, bounded reads,
retry/backoff on transient statuses, redirect recording). No new HTTP dependency was introduced
this session. `docs/media-crawler-source-audit.md`'s prior recommendation to evaluate `httpx`
scoped to media sources remains a real, undecided architectural question for a future session
with more than one media connector to weigh it against -- premature to add for a single source
that stdlib already serves correctly (real 200 OK, real conditional-GET headers observed).

## Rate limiting / politeness

One request per crawl (`base_url` is the feed URL itself; no per-article fetch plan). `schedule:
every_2_hours` in `metadata.yml` is the actual pacing control -- see
[docs/scheduling.md](scheduling.md). No `Crawl-delay` was found in MyJoy's `robots.txt`, so no
`request_pacing_seconds` override was set (it defaults to `0.0`, meaning "no extra jitter for a
single-request source" -- unlike `gh_parliament`'s per-member fetch plan, this connector never
places more than one HTTP request per run).

## Article `RawRecord` contract

`record_kind: "NewsArticle"`. Full field-by-field rationale lives in `fields.yml`'s own
version-header comment and per-field `reason`; summarized:

| Field | Source |
|---|---|
| `canonical_url` | `<link>`, tracking query params stripped, scheme/host lowercased -- see "Canonical URL" below. Doubles as `publisher_native_key` (the article's identity/dedup key). |
| `discovered_url` | `<link>` exactly as published, unmodified, retained for provenance. |
| `source_native_id` | `<guid>` verbatim. |
| `headline` | `<title>` verbatim. |
| `authors` | `<dc:creator>`, zero or one value -- see fields.yml on why no multi-author splitting is attempted. |
| `published_at` | `<pubDate>` (RFC 2822), parsed to UTC ISO 8601. `SourceRecord.precision = "exact"`. |
| `tags` | Every `<category>` value, unfiltered -- see "Known limitations" on why there is no separate `section`. |
| `article_text` | `<content:encoded>` reduced to plain, paragraph-joined text (script/style dropped, entities decoded, no summarization). |
| `language` | The RSS `<channel>`'s own `<language>`, applied per item. |
| `lead_image_url` / `image_urls` | `<media:content>` `url` attribute(s), metadata only -- see "Article images" below. |

Deliberately absent from the native payload (not padded with a null): `modified_at` (this feed
never publishes one), `section` (see "Known limitations"), and a redundant in-payload content
hash (every dataset in this repository already gets `SourceRecord.content_sha256` /
`RawRecord.content_hash` for free, computed over the whole native payload -- see fields.yml's
header comment).

## Canonical URL

`_normalize_canonical_url` (`crawler.py`): strips a fixed set of known tracking query parameters
(`utm_*`, `fbclid`, `gclid`), lowercases scheme and host, and collapses a trailing slash to a
canonical no-trailing-slash form. MyJoy's own links have never carried a query string or needed
this collapsing this session (verified against all 50 live items and the synthetic fixture) --
the normalizer exists as a documented, tested safety margin (`tests/test_gh_myjoyonline_news.py`)
for the day a shared/decorated link does appear, not because it fires today.

## Content hashing / change detection

Two layers, both inherited from the existing engine rather than invented for this connector:

1. **Whole-feed level**: `change_detection: etag_last_modified` in `metadata.yml`. The live feed
   returns both headers, so an unchanged feed short-circuits to a `304`/`UNCHANGED` run with zero
   parsing -- proven live this session (see "Second live crawl" below).
2. **Per-article level**: `SourceRecord.content_sha256` (`sha256_json` over the whole native
   payload) is what the existing release-to-release diff engine (`record_diff.py`) already keys
   on. An article whose text/headline/author changes between two runs shows up as `amended`; one
   whose feed presence is unchanged shows up as `unchanged`. Nothing myjoy-specific was added
   here.

## Article images

Metadata only (`lead_image_url`, `image_urls`) -- **no image bytes are downloaded** in this v1
connector. This is a deliberate, documented scope decision (this session's task explicitly draws
the line at the crawler's `RawRecord` contract; binary media acquisition/storage wiring is real
future work, not silently dropped) rather than a limitation discovered after the fact.
`gh_parliament`'s existing portrait-download subsystem (`datasets/gh_parliament/portrait.py`) is
a real, working pattern to reuse when that work is picked up -- not rebuilt from scratch.

## Security review

- **XML entity expansion / DTD**: `_reject_dangerous_xml` refuses any feed body containing a
  `<!DOCTYPE` or `<!ENTITY` declaration *before* it reaches `xml.etree.ElementTree.fromstring` --
  a real, well-formed RSS 2.0 document never declares either. Tested
  (`test_feed_declaring_a_doctype_is_rejected_before_parsing`). Scoped to this connector only;
  existing government XML connectors are unchanged (see the function's own docstring for why).
- **Oversized response**: covered by the existing, unmodified
  `HttpFetchTransport.max_response_bytes` cap (200 MB default) -- the live feed is ~300 KB, three
  orders of magnitude under that cap.
- **Malformed XML / missing `<channel>` / zero `<item>`s**: all raise `QuarantineRequired`,
  tested directly.
- **Per-item malformation** (missing title/link/guid/pubDate/body, unparseable date): the
  individual `<item>` is skipped, not the whole feed -- tested
  (`test_valid_items_are_extracted_and_malformed_item_is_skipped_not_quarantined`).
- **HTML/script injection in `article_text`**: `_ArticleTextExtractor` discards `<script>`/
  `<style>` element content entirely and only ever emits decoded plain text (never re-emits
  markup) -- tested directly against a fixture item containing a `<script>` tag.
  Screening-engine's future consumer of this text still owns its own render-time
  escaping/sanitization if it ever displays it as HTML; this connector never hands out raw
  markup for it to need to.
- **Redirects**: unchanged `HttpFetchTransport` behavior (bounded, recorded, no silent
  cross-scheme downgrade).
- **Log injection**: `run.sanitize_error` (unchanged) redacts token/secret-shaped query
  parameters and bounds message length before any fetch error reaches a run record.

## Known limitations (real, not hidden)

1. **`modified_at` is never populated.** The RSS feed doesn't publish one; recovering it would
   require fetching the canonical article page per article (rejected for v1, see "Discovery
   strategy").
2. **No `section` field** -- WordPress's `<category>` mixes genuine section taxonomy with
   free-form tags with no reliable way to tell them apart from the feed alone; everything lands
   in `tags[]` rather than guessing which category is "the" section.
3. **No image bytes acquired** -- metadata (`lead_image_url`/`image_urls`) only, by deliberate
   scope decision (see "Article images").
4. **`news-sitemap.xml` is not wired in** -- confirmed live and real, a genuine future
   enhancement for faster/broader discovery, not built this session.
5. **The feed window is not a historical archive.** ~50 most-recent articles per fetch; an older
   article rolling off the window between two runs is normal turnover, never evidence the
   publisher deleted or retracted it -- reflected in `metadata.yml`'s `anomaly_threshold: 0.9`
   and `dataset_scope` text.
