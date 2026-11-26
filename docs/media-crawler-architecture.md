# Media crawler architecture

What this milestone actually built, and the operational decisions behind it. See
`docs/media-source-myjoyonline.md` for the MyJoyOnline connector's own detail; this document is
the reusable-vs-not-yet-reusable picture.

## What's reused, unchanged

Everything a machine-crawled source already needed: `SourceConfig`/`connectors.py`,
`HttpFetchTransport`, `run_source`/`crawl-due` scheduling, `SnapshotAssembler`/
`CompletenessEvidence`, `extract_source_records`'s duplicate-key guard, the release-to-release
diff engine (`record_diff.py`), `FieldInventory`'s coverage/drift gates, and the
`Connector` Protocol itself. A media source with one confirmed feed URL is, deliberately, not a
different kind of thing to this engine than `un_sc_consolidated`'s single XML endpoint --
`connector_type: rss` was already an anticipated enum value (`connectors.py`) before this
session; it needed no new plumbing to become real.

## What's new

- `datasets/gh_myjoyonline_news/` -- the first `news`-category, `RELIABLE_MEDIA`-tier source
  package.
- `record_kind: "NewsArticle"` -- the first non-PEP, non-sanctions record shape this repository
  emits (see `docs/media-source-myjoyonline.md`'s contract table).
- `_reject_dangerous_xml` (`crawler.py`) -- a connector-scoped XML-entity-expansion hardening,
  not applied repo-wide (see that function's docstring for why).
- `screening_crawler.review_package` + `generate-pep-review-package` CLI command -- unrelated to
  media acquisition itself, but built in the same session for Workstream A; see
  `docs/pep-review-governance.md`.

## Gate 8C.1 -- content_hash unchanged-run remediation (run engine)

A generic `run.py` defect, surfaced by `gh_citi_news` in Phase 8C: a `content_hash` source
never sends a conditional request, so a byte-stable upstream always answers `200` with the
full body. `run.py` reached the terminal `UNCHANGED` state **only** on an HTTP `304`, so the
identical body was parsed, diffed to "nothing changed", then handed to `ReleaseBuilder.build`,
which computed the same content-derived release id and raised `FileExistsError` -- caught by
the last-resort handler as `VALIDATION_FAILED`. HTTP-304 sources never hit this (they
terminate before a body is diffed).

**Fix** (generic, not Citi-specific): after the diff, before the anomaly gate -- if a previous
release exists **and** the diff is empty (`not added and not amended and not removed`) **and**
`unchanged_count > 0` -- transition to `UNCHANGED`, record `previous_release_id`, and return
without building a Release. The `unchanged_count > 0` guard keeps a source that returned
nothing / collapsed in volume on its existing path (it produces `removed` entries, or is
caught earlier by `validate_source` / the field inventory / `evaluate_statistical_gate`). The
HTTP-304 short-circuit is untouched; MyJoy's conditional-GET behaviour is unchanged. Covered
by `tests/test_run_engine.py` (identical HTTP-200 rerun -> `UNCHANGED`, no second Release;
changed rerun -> `PUBLISHED`; malformed second source -> fails safely) and proven live on
`gh_citi_news` and `gh_3news_news`.

## Phase 8E -- sixth media connector (single-phase WP REST)

- `datasets/gh_ghanaian_times_news/` -- Ghanaian Times (`ghanaiantimes.com.gh`, New Times
  Corporation), `news` / `RELIABLE_MEDIA`, `connector_type: json`, **single-phase** -- the same
  shape as `gh_citi_news` (one WP REST request per run). `robots.txt` is the plainest of the
  six (`User-agent: * / Disallow:` -- allow-all -- with no Content-Signal / TDM directive).
  Two source-specific wrinkles handled locally: (1) the WordPress `_embedded.author` is always
  the generic account "Admin1", so the byline is read from the trailing "By: <name>" body
  paragraph; (2) `content.rendered` ends with a "GTimeslogo" chrome image and a
  "#TimesNewsPlus" / "Read More" cross-promo (teaser posts truncate the body there). 17
  crawler tests. Full audit + a six-source difference table in
  `docs/media-source-ghanaian-times.md`.
- **`mediaparse.py` unchanged.** The sixth-connector duplication review found no new
  genuinely-verbatim repetition worth extracting: Ghanaian Times and Citi share the WP-REST
  parse *shape* but differ in the byline source, the URL pattern and the chrome markers.
  Still no base connector class, no plugin framework -- six readable source-specific connectors
  plus the small shared `mediaparse` helpers.

## Phase 8D -- fifth media connector (two-phase RSS, Next.js RSC body)

- `datasets/gh_3news_news/` -- 3News (`3news.com`, Media General Ghana), `news` /
  `RELIABLE_MEDIA`, `connector_type: rss`, **two-phase**. Working RSS feed but excerpt-only, so
  discovery is the feed and article bodies come from each article page's **Next.js React Server
  Components stream** (a length-prefixed `<ref>:T<hexlen>,<html>` text blob inside
  `self.__next_f.push(...)`). Real `article:modified_time`. robots `Allow: /` for `*`; the
  Cloudflare-managed `Content-Signal: search=yes,ai-train=no,use=reference` is honoured by the
  deterministic, non-training pipeline (documented in the connector metadata). 14 crawler
  tests. Full audit + a five-source difference table in `docs/media-source-3news.md`.
- **`mediaparse.rank_prior_release_targets`** -- with 3News the **third** two-phase connector
  (`gh_gna_news`, `gh_graphic_news`) to copy its `prepare_for_run` body character-for-character,
  that logic is now extracted: read the prior release off local disk, collect distinct article
  URLs ordered by `discovery_rank`, return the newest N + whether that release already carried
  `NewsArticle` bodies. Still a stateless function, still no base class / framework -- discovery
  mechanism, canonical-URL rule, body extraction and field set stay per-connector (3News even
  *strips* the trailing slash the GNA/Citi rule *forces*).

## Phase 8C -- fourth media connector (single-phase JSON)

- `datasets/gh_citi_news/` -- Citi Newsroom (`citinewsroom.com`, WordPress), `news` /
  `RELIABLE_MEDIA`, `connector_type: json`. No usable RSS (all `/feed` URLs `302` -> home, like
  GNA), but the **WordPress core REST API** (`GET /wp-json/wp/v2/posts?per_page=40&_embed=1`)
  returns the full body (`content.rendered`), `date_gmt` + `modified_gmt`, byline, tags and
  featured image in one JSON response. So this connector is **single-phase**: one request per
  run, no `NewsArticleRef` bootstrap, no `discovery_rank`, no article-page refetch -- the first
  real departure from the two-phase `prepare_for_run` / `acquisition_requests` pattern
  gh_gna_news and gh_graphic_news share. First media source with a real source-provided
  `modified_at` (`modified_gmt`). 18 crawler tests (synthetic fixtures). Full audit + a
  four-source difference table in `docs/media-source-citi.md`.
- **`mediaparse.py` unchanged.** Citi reuses `html_to_paragraph_text` / `strip_tags` /
  `iso8601_to_utc_iso`; its JSON feed-safety check (non-empty JSON array) replaces
  `reject_xml_doctype`, and its `Read Also:` / wp-embedded chrome trim stays local (like
  Graphic's newsletter trim). GNA and Citi now share a verbatim 4-line canonical-URL rule
  (force trailing slash) -- **not** extracted (2 adopters; the bar is 3, the one `mediaparse.py`
  itself was created under).
- **Known shared-run-engine gap surfaced, not fixed** (out of scope -- no run-engine redesign
  this phase): `run.py` only reaches the terminal `UNCHANGED` state on an HTTP `304`. A
  `content_hash` source with byte-stable upstream (Citi's REST endpoint offers no `304`) ends
  an identical re-crawl in `VALIDATION_FAILED` at the immutable-release guard instead. See
  `docs/media-source-citi.md`'s "Known rough edge" for the recommended follow-up (empty diff ->
  `UNCHANGED`, skip release build).

## Phase 8B -- third media connector + shared helpers

- `datasets/gh_graphic_news/` -- Graphic Online (`www.graphic.com.gh`, Joomla), `news` /
  `RELIABLE_MEDIA`, `connector_type: rss`. Has a working news RSS feed, but the feed body is an
  excerpt, so this is the same **two-phase acquisition** (feed -> `NewsArticleRef` bootstrap ->
  newest 25 article bodies) `gh_gna_news` uses. No `modified_at` (Graphic exposes none). Full
  audit + a MyJoy-vs-GNA-vs-Graphic difference table in `docs/media-source-graphic.md`.
- **`src/screening_crawler/mediaparse.py`** -- with three media connectors, the genuinely
  duplicated code is now extracted: `html_to_paragraph_text`, `strip_tags`, `rfc822_to_utc_iso`,
  `iso8601_to_utc_iso`, `reject_xml_doctype`. Small stateless functions, not a base class:
  discovery, acquisition phasing, canonical-URL rules and field sets stay per-connector.

## Phase 8A -- second media connector

- `datasets/gh_gna_news/` -- Ghana News Agency (`gna.org.gh`), `news` / `RELIABLE_MEDIA`,
  `connector_type: html`. GNA has **no usable RSS** (all feeds `301` -> home) and a dateless
  sitemap, so discovery is the publisher's **front page** and bodies come from individual
  article pages. **Two-phase acquisition** (front page -> `NewsArticleRef` bootstrap; next run
  fetches the newest 20 article bodies) -- the exact `prepare_for_run` / `acquisition_requests`
  pattern `gh_parliament` already uses. Adds `modified_at` and `discovery_rank` to the shared
  `NewsArticle` payload; a new `NewsArticleRef` record kind the screening engine ignores. Full
  live audit + a MyJoy-vs-GNA difference table in `docs/media-source-gna.md`.
- **Still no shared media abstraction.** With two real connectors the genuine duplication is
  two small helpers (HTML -> paragraph-text extraction; date-string -> UTC ISO 8601).
  Everything else -- discovery, acquisition phasing, change detection, canonical-URL rule,
  field set -- is source-specific. Extracting the helpers now trades ~15 lines of duplication
  for a new versioned surface; deferred to connector #3.

## What's deliberately NOT built yet (per this session's own stop gates)

- A **seventh** media connector. `docs/media-crawler-source-audit.md` records what's known about
  the remaining candidates.
- Image byte acquisition, canonical `Article`/dedup/entity-association/classification, or
  anything past the crawler's own `RawRecord` boundary -- screening-engine's job, next milestone
  (`docs/decisions/crawler-engine-boundary.md`).
- `httpx` or any other new HTTP dependency -- stdlib `urllib` served this connector's one feed
  fetch with zero issues; the question is real (see `docs/media-crawler-source-audit.md`) but
  premature to decide from a sample size of one source.
- `news-sitemap.xml` as a second discovery path -- confirmed live and real, not wired in (see
  `docs/media-source-myjoyonline.md`'s "Known limitations").

## Operational cadence

`schedule: every_2_hours`, `priority: 150` -- lower priority than every authoritative PEP/
sanctions source (`priority: 10-100` across the rest of the registry), so within a single
`crawl-due` invocation the sources whose correctness the screening pipeline depends on most
directly always run first. `crawl-due`'s existing due-ness/staggering logic
(`docs/scheduling.md`) needed no change to accommodate this.

## Operator runbook

```bash
# One-off manual run (real live acquisition -- respects robots/rate policy, do not loop this)
screening-crawler crawl gh_myjoyonline_news --work <workdir> --output <outputdir>

# Check whether it's due under its own schedule, alongside every other enabled source
screening-crawler crawl-due --work <workdir> --output <outputdir>

# Inspect the most recent run for this source
screening-crawler source-health --work <workdir>
screening-crawler list-runs --work <workdir> --source gh_myjoyonline_news
screening-crawler inspect-run <run_id> --work <workdir> --source gh_myjoyonline_news

# Validate the metadata standalone (no network)
screening-crawler validate-dataset datasets/gh_myjoyonline_news/metadata.yml
```

A live run makes exactly one HTTP request (the feed URL). Re-running immediately after a
successful run is expected to come back `UNCHANGED` (a real `304`) unless the publisher has
actually updated the feed in the interim -- see `docs/media-source-myjoyonline.md`'s live-crawl
results for a real example of both outcomes observed this session.

## Demo D2 -- media-image acquisition layer

`src/screening_crawler/media_image.py` + `src/screening_crawler/imagevalidate.py` add the
crawler side of the screening engine's closed-corpus face retrieval
(`screening-engine/docs/media-face-retrieval.md`).

`MediaImageAcquirer.acquire(url, *, source_key, article_canonical_url)` fetches ONE
publisher-hosted image URL that the engine already recorded on a NewsArticle -- it discovers
nothing -- and returns a content-addressed `MediaImageAsset` or an `ImageAcquisitionFailure`
(never raises). Stdlib-only, like the rest of this crawler.

Safety (all in `ImageAcquisitionPolicy`): scheme in {http,https}; host in the six verified
publisher image hosts (`PUBLISHER_IMAGE_HOSTS`); an IP-literal private/loopback/link-local host
refused before the socket opens; a redirect that leaves the allowlist blocked *during*
`urllib` redirect resolution (and the realised chain re-validated); 15 MB streamed response
cap; MIME allowlist {jpeg,png,webp} plus magic-byte sniff (HTML-as-image rejected); stdlib
dimension parsing bounded 16-12000 px (decompression-bomb guard); literal spaces / non-ASCII
in the path percent-encoded (3News stores files with spaces). Bytes land content-addressed in
a `LocalBlobStore` as `media-images/<sha[:2]>/<sha>.<ext>`.

`imagevalidate.py` is the shared, dependency-free image sniff + dimension + host-chain check,
generalised from `datasets/gh_parliament/portrait.py` (which keeps its own portrait-specific
byte bounds and error type and now delegates the decoding work here would be a follow-up --
for now the two carry parallel copies).

The crawler does NO face detection, embedding, recognition or entity association -- it stops at
"immutable image bytes + provenance". Everything visual is the engine's job, and the engine
never imports this package (it is driven by `screening-engine/scripts/build_media_face_corpus.py`).
