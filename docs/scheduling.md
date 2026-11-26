# Scheduling and traffic

This repository is batch-oriented, not an always-on daemon: `crawler crawl-due` is meant to be
invoked periodically by cron or a systemd timer (every 15 minutes is enough), decide what's due,
run it, and exit. There is no long-running process that holds sources in memory between crawls.

All schedule times are **Ghana time** (`Africa/Accra`: UTC+0 all year, no daylight saving), the
time the platform's users work in. See
[docs/decisions/collectors-from-configuration.md](decisions/collectors-from-configuration.md).

## `crawl-due`

`cli.py::_crawl_due` (`screening-crawler crawl-due --work <dir> --output <dir>`):

1. Loads every source's `SourceConfig` from its `metadata.yml` (`_iter_machine_dataset_keys`).
2. Keeps only sources that are `enabled`, have a confirmed `base_url`, and are due (below).
3. Sorts the due sources by `priority` ascending (lower runs first).
4. Groups them by website (the `base_url` host). Sources on one website run one after another;
   different websites run in parallel, up to `traffic.yml`'s `max_parallel_hosts` (default 4).
   Every request goes through the traffic gate (below). One source's failure never stops the
   rest (see [docs/connectors.md](connectors.md)'s "Connector isolation").
5. Prints a `{"due_count", "results"}` JSON summary in priority order and exits with the worst
   per-source outcome. A fetch that did not happen says why in `error_code` (`HOST_PAUSED`,
   `ROBOTS_DISALLOWED`, `ROBOTS_UNREACHABLE`, or `FETCH_FAILED`).

`screening-crawler crawl-plan --work <dir> [--at <ISO time>]` shows the same decision for every
source, with its reason, without fetching anything. `screening-crawler traffic-status --work
<dir>` shows each website's pause, failures and robots.txt state, and the User-Agent we send.

## When a source is due (`scheduling.py`)

`schedule` in `metadata.yml` is either one of the original names or a mapping:

| Name | Interval |
|---|---|
| `conditional_polling`, `every_2_hours` | 2 hours |
| `every_6_hours` | 6 hours |
| `daily` | 24 hours |
| `weekly` | 7 days |
| `monthly` | 30 days |

```yaml
schedule:
  check_every: 2h               # required: m, h or d
  ready_by: "07:00"             # optional: checked successfully in the lead hours before this
  ready_lead: 3h                # optional, default 3h
  window: "00:00-05:00"         # optional: only fetched inside this window (may cross midnight)
  window_timezone: Africa/Accra # optional; a foreign website can use its own night
```

In order, a source is:

1. **not due** outside its `window`, whatever else is true;
2. **due** if it has never run;
3. **due** inside the `ready_lead` before `ready_by` if it has not been checked successfully
   (published or unchanged) since that lead began — a failed attempt does not count as fresh;
4. **due** once `check_every` has passed since its last run of any outcome, so a failing
   website is not retried every timer tick.

An unrecognised name is still treated as due (fail toward crawling a misconfigured source rather
than silently starving it). `gh_judicial` declared `monthly` before that name existed and was
therefore attempted every 15 minutes; `monthly` is now a known name.

Current use: the five sanctions lists check every 2 hours and must be fresh by 07:00 (OFAC and the
UN publish during New York's working day, which is Ghana's afternoon and evening; a check that
finds nothing new is one small conditional request). Sources that make hundreds of requests a run
(Parliament, SIGA entities, the two Wikidata sources) and the Judiciary run only between 00:00
and 05:00 Ghana time. News sources check every 2 hours.

## Traffic (`traffic.py`, `robots.py`, `traffic.yml`)

- **One pace per website**, shared by every source on it and by every process: state and an
  exclusive lock live in `<work>/hosts/`. Default one request every 5 seconds; `traffic.yml`
  can set a different pace per website, never under 1 second. A larger robots.txt
  `Crawl-delay` wins.
- **robots.txt for every website**, read at most once a day and honoured per RFC 9309 (longest
  match, `*` and `$`, our own group or else `*`). A 4xx robots.txt means no rules; a 5xx or no
  answer means do not crawl, retried hourly, unless a good copy is already held.
- **Back-off**: `429`/`503` with `Retry-After` pause the website for that long. Three
  consecutive refusals or failures (any 4xx except 404/410, 5xx, timeouts) pause it for an hour,
  doubling each further failure up to a day. A paused website is reported as not reachable —
  never as unchanged, never as a delisting.
- **Identity**: every request's User-Agent is `screening-crawler/<version> (compliance
  screening; +<contact>)`. Set the contact in `traffic.yml` or `SCREENING_CRAWLER_CONTACT`.
- Loopback addresses are exempt (local fixtures and tests). `--no-traffic-gate` on `crawl` and
  `crawl-due` turns the gate off for local fixture runs only.

## Change detection

Before any expensive parse/diff work, `run_source` uses `SourceConfig.change_detection` to decide
whether to even ask for a fresh body:

- **`etag_last_modified`** — the run engine seeds `If-None-Match`/`If-Modified-Since` from the
  previous successful run's `etag`/`last_modified` (`CrawlRun.etag`, `.last_modified`). A `304`
  response short-circuits straight to the `UNCHANGED` terminal state without touching the parser,
  field accounting, or the diff engine at all.
- **`content_hash`** — the fetch always happens, but a hash of the freshly fetched body is compared
  before any parsing; used for sources whose publisher doesn't reliably return conditional-GET
  headers.
- **`manual`** — no automated fetch; used for PEP-shaped intake sources whose "artifact" is a
  human-reviewed file, not an HTTP response (see [docs/adding-a-source.md](adding-a-source.md)).

## Not a daemon

There is deliberately no `crawler serve`/always-on process. A batch invocation model means: no
in-memory state to leak across sources, no long-lived connections to manage, and the operational
unit of failure is one `crawl-due` invocation, inspectable afterward via `crawler list-runs` /
`crawler inspect-run` / `crawler source-health` / `crawler traffic-status` (see
[docs/operations.md](operations.md)).
