# Progress

Working log for bringing this repository from foundation (`un_sc_consolidated` only) toward
the full crawler roadmap described in the system documentation. Read this before starting new
work here — it says what's done, what's verified vs. placeholder, and exactly what's left.

**Last updated:** 2026-08-07
**Verification status as of last update:** `python -m pytest tests -q` (158 passed) all green,
`ruff`/`mypy` clean. A **real live crawl** against the actual UN Security Council Consolidated
List endpoint was executed end-to-end and independently verified against `screening-engine`'s
actual, unmodified `importer/verifier.py::ReleaseVerifier` — passed (1011 entities, 1011 source
records, 14621 projection statements). See "Phase 8" below.

---

## 0. Orientation

- This is the **crawler** repo (public, reference-data acquisition/projection/release-bundle).
  It is *not* `screening-engine` (private, application plane — Postgres, API, yente, alerts).
  As of 2026-08-07, `screening-engine` **does** exist as a sibling checkout at
  `/home/eddy/projects/screening-engine` (it didn't in earlier sessions) — see Phase 7.
- Git history is effectively empty (one commit, `LICENSE` only) — everything described below is
  currently **untracked on disk**. Committing is deliberately left to the repo owner; nothing in
  this session has run `git add`/`git commit`. See the end of this file for the exact commit
  command to run once reviewed.
- The original gap analysis and phase plan live in the plan file this session started from
  (`this-repo-is-the-gentle-eclipse.md` in the Claude Code plan history) — this document
  supersedes it as the source of truth for *current* status through Phase 6. Phase 7 came from a
  separate plan run from the `screening-engine` side
  (`this-repo-is-the-hashed-kahan.md`), once that repo's own gaps were closed and the two repos'
  release-bundle contract was checked directly against each other for the first time.

---

## 1. What's done

### Phase 0 — quick fixes
- `docs/architecture.md`: added a decision note on the `zavod` vs. bespoke-toolkit divergence
  (system docs say `zavod`; this repo has no such dependency, by design — flagged for
  compliance/engineering sign-off, not resolved unilaterally).
- `.github/CODEOWNERS` **still has placeholder team names** (`@compliance-lead @eng-lead`) —
  not fixed, because real GitHub handles weren't available and fabricating them would be the
  same mistake this whole effort has tried to avoid. **Action needed from a human:** replace
  with real team/user handles before branch protection is enabled.

### Phase 1 — live fetch transport
- `src/screening_crawler/transport.py`: `HttpFetchTransport`, a stdlib-only `FetchTransport`
  implementation (conditional GET via `If-None-Match`/`If-Modified-Since`, redirect-chain
  capture, bounded reads, retry/backoff). This is the "one safe first deployment" for fetching,
  same role `LocalBlobStore` plays for storage.
- New CLI commands: `crawl-dataset <key>` (live fetch + publish a release; refuses to run
  without a confirmed `source_endpoint`) and `record-fixture <key>` (capture a live response to
  disk for local fixture development; explicitly labelled "not a publishable fixture").
- `un_sc_consolidated/metadata.yml`: `source_endpoint` is now set and **verified live**
  (`https://scsanctions.un.org/resources/xml/en/consolidated.xml`, confirmed via a real fetch
  this session — root element, field names, and `dateGenerated` all checked against the live
  file). Caveat recorded in that file: only `INDIVIDUALS` records were confirmed, not
  `ENTITIES`.
- Fixed a batch of pre-existing, never-actually-run lint/type issues repo-wide (nothing had
  ever been committed, so CI had never executed) — this is why `ruff`/`mypy` are clean now.

### Phase 2 — list-breadth datasets
Four fully onboarded (parser, projection, Layer 1.5 domain interpreter, `fields.yml`, synthetic
fixture, tests), one genuinely blocked:

| Dataset | Endpoint status | Schema verification |
|---|---|---|
| `us_ofac_sdn` | live-confirmed (redirects to signed S3 export) | endpoint live; field names **not** independently re-verified (file too large to fetch this session) |
| `us_ofac_consolidated` | live-confirmed | same pipeline/schema as `us_ofac_sdn`, so higher confidence |
| `eu_fsf` | live-confirmed (hit fetch tool's 10 MB cap, i.e. real data) | endpoint live; schema unconfirmed |
| `gb_ofsi` | live-confirmed | **publisher itself changed mid-session**: the old OFSI Consolidated List closed 28 Jan 2026, replaced by FCDO's "UK Sanctions List" — this is reflected in the dataset's title/metadata |
| `wb_debarred` | **blocked** | No documented public export; underlying API returns `401 Unauthorized`. Only a `metadata.yml` stub exists — **no** `crawler.py`/`fields.yml`/fixture, since building a parser against a schema never actually seen would be fabrication. Needs either World Bank API credentials or a confirmed unauthenticated bulk-export path. |

Every onboarded dataset's `metadata.yml` states plainly what was and wasn't verified this
session — read the `source_format` field before treating any of them as production-ready.

### Phase 3 — Ghana name library (placeholder plumbing)
- `src/screening_crawler/name_library.py`: `GivenNameFrequencyTable` and
  `OrthographyVariantTable`, loading versioned YAML artifacts from `datasets/gh_name_library/`.
- `normalization.py`'s `GhanaianNameRule` is now genuinely data-driven (was a hardcoded no-op).
- **Both shipped artifacts are still empty** (`gh-name-frequency-v0-placeholder`,
  `gh-orthography-v0-placeholder`) — no reviewed Ghanaian name corpus was available. Behaviour
  today is byte-for-byte identical to before this machinery existed (confirmed: same release ID
  from `build-fixture-release` before and after this change).
- `tests/test_name_library.py` includes a regression guard that fails if either shipped file
  ever stops being empty without someone also updating the test — a deliberate tripwire so
  populating real data is a visible, reviewed act, not a silent edit.
- **Action needed from a human:** a reviewed, source-cited Ghanaian name corpus. Until then, do
  not populate these files from general knowledge or guesswork — see the warning headers in
  both YAML files for exactly what's needed.

### Phase 4 — Ghana PEP register
This phase surfaced a real architecture gap before any dataset work started: `assertions.py`
(`PepAssertion` lifecycle) and `pep.py` (`PepOccupancyProjector`) existed and were well-tested
in isolation, but neither was wired into the actual dataset pipeline — `pep_assertions.ndjson`
didn't exist as a release file (despite `schemas/pep-assertion.schema.json` already existing,
orphaned), and `PepOccupancyProjector` produces three entities per record (Person, Position,
Occupancy) where the generic `Projector` produces one, so it couldn't just be dropped into
`DatasetAdapter.projection_profile`.

**What was built** (see `docs/architecture.md`'s "PEP-shaped sources get their own adapter
contract" section for the full rationale):
- `release.py`/`validation.py`/`schemas/release-manifest.schema.json` extended to support
  `pep_assertions.ndjson`: schema-validated, cross-checked for `state: PUBLISHED`, an
  independent reviewer, and traceability to a Layer 1 source record. Fully additive — no
  existing release output changed shape.
- `pep.py`: new `PepSourceAdapter` Protocol (deliberately distinct from `DatasetAdapter`),
  `load_pep_adapter()`, and `assertion_from_parsed()` (reconstructs a `PepAssertion` from a
  `SourceRecord` for serialization).
- `pipeline.py`: new `process_pep_snapshot()`, a parallel pipeline alongside the untouched
  `process_snapshot()` — zero risk to the five already-shipped machine-published datasets.
- New CLI command `build-pep-release <key>`: there's no live crawl for these sources — the
  artifact *is* a reviewed intake file (`datasets/<key>/intake/current.yml`), maintained by an
  external dual-review process, not fetched over HTTP.
- Four datasets built end-to-end: `gh_parliament`, `gh_article71`, `gh_mmdce`,
  `gh_siga_boards`. Each has its own `metadata.yml` (correct publisher/legal framing per
  authority — e.g. `gh_article71` correctly notes it spans multiple constitutional bodies, not
  one publisher), an intake parser that replays and enforces the full
  `DRAFT -> EVIDENCED -> REVIEWED -> PUBLISHED` lifecycle (rejecting self-review), and
  `fields.yml`.
- **Every intake file ships empty.** No real Ghanaian officials' names, positions, or dates
  appear anywhere in this repository — fabricating them would be exactly the defamation risk
  the system documentation warns about (§4.7: "an assertion we cannot evidence is a defamation
  claim we cannot defend"). All tests use obviously synthetic names ("Synthetic Person Alpha").
- Verified two ways: internal test suite (`tests/test_gh_parliament.py`,
  `tests/test_gh_pep_datasets.py`, 33 tests total), *and* two live CLI runs
  (`build-pep-release gh_parliament` and `build-pep-release gh_mmdce` against synthetic intake
  files, followed by `validate-release` on the output) — not just unit-tested in isolation.
- **Action needed from a human:** reviewed, cited, dual-transcribed data for each register. See
  the warning header and worked example in each `datasets/gh_*/intake/current.yml`.

### Phase 7 — release-bundle contract reconciled against screening-engine, for real

Until this phase, this repo's release-manifest schema and screening-engine's had **silently
diverged** — different field names throughout (`release_status`/lowercase vs. `status`/
`PUBLISHED`, `generation_timestamp` vs. `generated_at`, per-dataset version maps vs. singular
strings, `projection_id` vs. `id`, `source_key`/`publisher_native_key` vs. `dataset_key`/
`source_record_key`), no `datasets[]`/`snapshots[]`/`files[]` arrays in the shape
screening-engine's importer requires, single-JSON-document files where screening-engine expects
NDJSON. A bundle built by this repo would have failed screening-engine's import outright. Neither
repo's test suite could catch this alone, because each only validated itself against its own
copy of the schema.

**screening-engine's shape was taken as canonical** (its importer — independent per-file
re-hashing, a checksum-ledger cross-check, per-dataset count verification, hard rejection on any
`quarantined` field — was already built, tested, and re-verified against a live-Postgres-free
harness before this phase started). What changed here to match it:

- `schemas/release-manifest.schema.json`: replaced with screening-engine's copy verbatim (plus
  one addition screening-engine's side needed too: a `pep_assertions` file role, so this repo's
  already-built PEP release support from Phase 4 has somewhere to land in the canonical schema).
- `schemas/source-record.schema.json`, `schemas/projection-statement.schema.json` (this repo's
  own internal per-record schemas, not shared with screening-engine): renamed fields to match —
  `source_key`→`dataset_key`, `publisher_native_key`→`source_record_key`,
  `projection_id`→`id` (+ added `dataset_key`). The Python dataclass field names themselves
  (`SourceRecord.source_key`, `ProjectionStatement.projection_id`, etc.) were deliberately **not**
  renamed — they're used internally as identity/sort keys throughout `pep.py`/`projection.py`/
  `release.py`; only the serialized dict *output* going into the release bundle changes shape.
- `projection.py`: `ProjectedEntity` gained `dataset_key` and a computed `caption` property
  (screening-engine's entity schema requires both a singular `dataset_key` and a `datasets`
  array, plus a caption — this repo's entities previously had neither).
- `release.py` and `validation.py`: substantially rewritten around the new shape — NDJSON output
  for every per-record file, an embedded (not file-per-snapshot) `snapshots[]` array, a
  `files[]` array with per-file role/checksum/size metadata, a `_require_consistent_versions()`
  guard (screening-engine's schema has one `mapping_version`/`normalization_version` per release,
  not per dataset — this repo's CLI only ever builds single-dataset releases today, so this fails
  loudly rather than silently picking one if that's ever violated). Layer 1.5 (`domain_objects`)
  deliberately **not** written into the bundle — no matching role exists in screening-engine's
  schema yet, and Layer 1 retains everything so nothing is lost at the authoritative layer.
- Found by testing a real bundle against screening-engine's real verifier, not by
  inspection: `source_record_extents` had been treated as an *optional* role here (only written
  when a dataset actually uses extents), but screening-engine's importer hard-requires the role
  to be present on every release (an empty NDJSON file satisfies it). Now always written.
- New `tests/test_schema_sync.py`, mirrored in screening-engine as
  `tests/unit/test_schema_sync.py`: asserts the two repos' `release-manifest.schema.json` are
  byte-identical whenever a sibling checkout of the other repo is present locally. Skips
  gracefully otherwise (neither repo's CI checks out the other), so it's a local drift guard, not
  a CI dependency between the two repos.

**Proof this actually closes the gap**, not just that the two schema files match:
`build-fixture-release` (this repo's own CLI, fully offline) produced a real release bundle,
which was then loaded with screening-engine's `importer.store.LocalReleaseStore` and verified
with its actual, unmodified `importer.verifier.ReleaseVerifier` — the same class that gates a
real import into the Postgres reference registry. Result: `VERIFIED OK`, counts
`{'un_sc_consolidated': {'entities': 2, 'source_records': 2, 'projection_statements': 13}}`
matching the bundle exactly.

**What Phase 7 did not close:** the next link in the chain, `importer.service.ReleaseImporter
.import_release()`, requires a live `psycopg` connection to a real Postgres — no live Postgres
has been available in either repo's sandbox this whole engagement. The file-contract layer (the
part that was actually broken) is proven; the DB-load step is unexercised but unchanged by this
phase, and was already a known, pre-existing gap on screening-engine's side.

---

## 2. What's left

### Phase 5 — restricted-distribution sources (`gh_nsc_advisory`)
**Not started, and blocked on something outside this repo's control**, not on effort: the
system documentation itself lists "may restricted-distribution advisory content be
redistributed to accountable institutions" as an open legal question requiring an answer from
the issuing authority (Appendix C, item 2). Building `gh_nsc_advisory` now would mean designing
against an unresolved legal question. When that answer exists:
- Reuse `ManualReceipt` (already in `model.py`) for the chain-of-custody envelope.
- Model OCR as a versioned parser (per doc §13.5) with mandatory dual review — same
  `AssertionState` machinery already built for the Ghana PEP register in Phase 4 likely applies
  directly.
- Keep `gh_nsc_advisory` excluded from any tenant-facing collection until redistribution is
  cleared — this is a hard requirement, not a nice-to-have.

### Phase 6 — scheduled polling infrastructure
**Crawler-side primitives are now done (Phase 8); only the OS-level trigger is left.** The
common run engine (`crawler crawl --all`, Phase 8 below) already owns everything that used to
be listed here as a prerequisite: per-source cadence is respected via conditional HTTP against
each source's last-known ETag/Last-Modified (a source with nothing new returns `UNCHANGED` at
effectively no cost, so polling more often than a source's actual cadence is cheap, not
wasteful), duplicate-run locking prevents overlap, and deterministic exit codes let a caller
distinguish success/unchanged/quarantine/failure. What remains is purely infrastructure/
deployment: wire `crawler crawl --all` into a systemd timer, cron entry, or scheduled CI
workflow at whatever cadence matches the doc's §6.1 table (binding/contractual: e.g. hourly;
PEP: daily/weekly; debarment: daily) — no new crawler-side code should be needed for this.

### Smaller open items, not phase-blocking
- `importer.service.ReleaseImporter.import_release()` (screening-engine side) has never been
  exercised against a real bundle produced by this repo, because it needs a live Postgres — the
  file-contract layer is now proven (Phase 7); the actual COPY-into-database step is not. Needs
  a real (or CI-ephemeral) Postgres in either repo's sandbox to close.
- `.github/CODEOWNERS` placeholders (see Phase 0 above).
- `us_ofac_sdn`/`us_ofac_consolidated`/`eu_fsf`/`gb_ofsi` all need a `record-fixture` capture +
  review against real live content before a first production crawl — endpoints are confirmed
  live, field-level schemas are not.
- `wb_debarred` needs either API credentials or a confirmed unauthenticated export path before
  any dataset code can be written for it at all.

---

## 3. How to verify the repo at any point

```sh
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy src datasets
.venv/bin/python -m pytest tests -q
.venv/bin/python tools/check_public_repo.py
```

All four must stay green. If any is red on pickup, something regressed since this document was
written — don't assume it's pre-existing without checking history first.

Useful one-off checks:

```sh
# Any dataset's metadata is well-formed:
.venv/bin/screening-crawler validate-dataset datasets/<key>/metadata.yml

# Offline synthetic UN release (no network needed):
.venv/bin/screening-crawler build-fixture-release --work /tmp/w --output /tmp/o

# Live crawl (only for datasets with a confirmed source_endpoint):
.venv/bin/screening-crawler crawl-dataset <key> --work /tmp/w --output /tmp/o

# PEP-shaped dataset release from a (real or synthetic) intake file:
.venv/bin/screening-crawler build-pep-release <key> --intake path/to/intake.yml --work /tmp/w --output /tmp/o
```

---

## 4. File map of what changed this session

```text
src/screening_crawler/
  transport.py            new — HttpFetchTransport
  name_library.py         new — GivenNameFrequencyTable, OrthographyVariantTable
  normalization.py        GhanaianNameRule made data-driven (was hardcoded no-op)
  cli.py                  + crawl-dataset, record-fixture, build-pep-release
  datasets.py             + load_adapter() (generic dataset lookup)
  pep.py                  + PepSourceAdapter, load_pep_adapter(), assertion_from_parsed()
  pipeline.py             + process_pep_snapshot() (parallel to process_snapshot, untouched)
  release.py              + pep_assertions support in ReleaseInput/ReleaseBuilder
  validation.py           + pep_assertions.ndjson validation
  errors.py                + FetchError

schemas/
  release-manifest.schema.json   + optional pep_assertion_counts

datasets/
  us_ofac_sdn/, us_ofac_consolidated/, eu_fsf/, gb_ofsi/     new, full datasets
  wb_debarred/                                                metadata.yml stub only (blocked)
  gh_name_library/                                            new — placeholder name artifacts
  gh_parliament/, gh_article71/, gh_mmdce/, gh_siga_boards/   new, full PEP datasets

tests/
  test_transport.py, test_datasets_registry.py, test_cli_crawl.py
  test_ofac_sdn.py, test_eu_fsf.py, test_gb_ofsi.py, test_ofac_consolidated.py
  test_name_library.py
  test_gh_parliament.py, test_gh_pep_datasets.py

docs/
  architecture.md          + zavod divergence note, + PEP adapter contract rationale
  release-contract.md      + pep_assertions.ndjson in the bundle layout
  source-onboarding.md     + note on live transport now existing
  versioning.md            + note on name-library plumbing status

README.md                  + Live acquisition, Name library, Ghana PEP register sections
```

---

## 5. If you're picking this up fresh

1. Run the verification sweep in section 3. If it's not green, stop and figure out why before
   adding anything.
2. Read this file's "What's left" section — Phases 5 and 6 are both externally blocked, not
   just unstarted. Don't try to force them without the missing input (legal answer / real
   deployment).
3. If you have real data for any placeholder (Ghana name corpus, a Ghana PEP register, World
   Bank API access, `gh_nsc_advisory` redistribution clearance), that unblocks real forward
   progress — populate the relevant file(s) following the warning headers already in place, and
   the existing regression-guard tests will tell you if you missed a step.
4. If asked to onboard another machine-published sanctions/debarment source: follow the
   `us_ofac_consolidated` pattern (near-mechanical duplication of `us_ofac_sdn`) if the schema
   is well-documented and stable, or the `eu_fsf`/`gb_ofsi` pattern (build from general
   knowledge, flag verification tier honestly in `metadata.yml`) if it's a source I don't have
   strong prior knowledge of. Always try to verify the live endpoint first; never guess one.
5. If a sibling `screening-engine` checkout is present, run `test_schema_sync.py` on both sides
   before touching either repo's `release-manifest.schema.json` — it'll tell you immediately if
   someone already let them drift again since Phase 7.

---

## 6. File map — Phase 7 (release-bundle contract reconciliation)

```text
schemas/
  release-manifest.schema.json      replaced verbatim with screening-engine's copy
  source-record.schema.json         source_key->dataset_key, publisher_native_key->source_record_key
  projection-statement.schema.json  projection_id->id, + dataset_key

src/screening_crawler/
  projection.py    ProjectedEntity + dataset_key field, + caption property
  pep.py           3 ProjectedEntity(...) call sites updated for the new dataset_key arg
  release.py       rewritten: NDJSON everywhere, files[]/snapshots[]/datasets[] arrays,
                    _require_consistent_versions() guard, source_record_extents now
                    unconditionally written, record/statement rows renamed (not duplicated)
  validation.py    rewritten around REQUIRED_ROLES (incl. source_record_extents) and the
                    new per-role NDJSON shape
  cli.py           + _git_revision(), ReleaseVersions now takes crawler_revision (required)

tests/
  test_release.py       rewritten for the new manifest/row shapes
  test_schema_sync.py   new — cross-repo schema byte-identity guard (skips without a sibling)

(mirrored in screening-engine: schemas/release-manifest.schema.json got the pep_assertions
role added; tests/unit/test_schema_sync.py added as the other half of the drift guard.)
```

Verified end-to-end at the file-contract layer: a real `build-fixture-release` bundle passed
screening-engine's actual `ReleaseVerifier` unmodified. Not yet exercised: the Postgres
COPY-in step (`ReleaseImporter.import_release`), which needs a live database neither repo's
sandbox has had this whole engagement.

**Not committed.** Everything in this repo is still untracked except the original `LICENSE`
commit. To commit everything reviewed above in one commit, from this repo's root:

```sh
git add -A && git commit -m "Reconcile release-bundle contract with screening-engine; full crawler build-out"
```

Review `git status`/`git diff` first if you want to split this into smaller commits instead —
nothing here requires a single commit, that's just the minimum needed to stop being untracked.

---

## 7. File map — Phase 8 ("Live Reference Data Platform v1")

The task this phase implements: build a production-quality common live-crawler run engine on
top of everything Phase 0-7 already established, execute a genuine first live crawl of
`un_sc_consolidated` end to end, and give `screening-engine` a way to see crawl-run provenance
and release-to-release diffs without ever handing the crawler database credentials. Full detail
in `docs/architecture.md`'s "Live crawler run engine" / "Release-to-release diff engine" /
"The `crawl_run.json` sidecar" sections (added this phase) — this is the file map and honesty
record.

```text
src/screening_crawler/
  diff.py         new — ChangeType/PropertyChange/EntityChange/ReleaseDiff, diff_releases(),
                  evaluate_statistical_gate() (raises CatastrophicChangeDetected)
  locking.py      new — fcntl-based run_lock()/RunAlreadyInProgress
  release_reader.py  new — read_manifest/read_role_rows/read_entities/dataset_entry, used by
                  both run.py (previous-release lookup) and cli.py's compare-releases
  run.py          new — the common run engine: RunState machine, CrawlRun/CrawlRunStore,
                  exit codes, sanitize_error() (redacts query-string credentials before any
                  error ever reaches a run record), run_source()/_run_pipeline()
  cli.py          + list-sources, crawl (now --all-capable), list-runs, inspect-run,
                  list-releases, compare-releases -- every pre-existing command unchanged

datasets/un_sc_consolidated/
  crawler.py      real-data-driven fixes: INDIVIDUAL_DOCUMENT/INDIVIDUAL_PLACE_OF_BIRTH were
                  silently collapsing multi-valued fields to their last occurrence (real bug,
                  found against real data, e.g. DATAID 112138's 14 documents); topics="sanction"
                  now unconditionally set (previously UN SC entities never got Yente's target
                  flag at all); ~15 new property mappings; parser/mapping versions bumped v1->v2
  fields.yml      rewritten against real observed live data (not invented) -- real committee
                  codes, real alias cardinality (max 23 observed, 30 configured), the genuinely
                  different ENTITY_ALIAS vs INDIVIDUAL_ALIAS quality vocabularies
  metadata.yml    parser/mapping versions bumped; source_format note records the real
                  2026-08-07 live verification (736 individuals / 275 entities, zero quarantine)

tests/
  test_diff.py            new, 12 tests -- includes the doc's own worked example
                           (previous=700, new=12 must quarantine)
  test_run_engine.py      new, 7 tests -- loopback-server only, never live
  test_cli_reference_ops.py  new, 4 tests -- loopback-server only; caught and fixed a real
                           monkeypatch-target bug during authoring (see below)
  test_field_accounting.py, test_projection.py  updated for the real-data-corrected fixture
  tests/fixtures/un_sc_consolidated/synthetic.xml  enriched with previously-unobserved fields
```

**Real live crawl, actually executed** (not fixture-simulated): `crawler crawl
un_sc_consolidated` against `https://scsanctions.un.org/resources/xml/en/consolidated.xml`
produced `release-27704443-c2f9-59b8-9fc8-2fcf71b8588a`, state `PUBLISHED`, 1011 entities /
1011 source records / 14621 projection statements, real SHA-256 `e1650b35...c2ca8c`, real ETag
`"0x8DEF40ECBA4A45D"`. A second immediate `crawl` correctly returned `UNCHANGED` via real 304
conditional HTTP -- no duplicate release. The resulting bundle passed `validate-release` and,
independently, `screening-engine`'s real, unmodified `ReleaseVerifier`.

**A real bug was found and fixed during test authoring, not before**:
`tests/test_cli_reference_ops.py` initially monkeypatched `cli_module.load_adapter`, but
`_crawl()` delegates to `run_source()` in `run.py`, which imports `load_adapter` into its own
module namespace -- patching the wrong module silently left the *real* adapter (and its real
live endpoint) in effect during what was supposed to be an offline test. Caught by an anomalous
entity count (1011 instead of the fixture's 2) and a 56-second runtime instead of ~2 seconds;
fixed by patching `run_module.load_adapter` instead. Recorded here as the same "patch where
it's used, not where it's defined" pitfall it always is.

**Not exercised this phase** (same boundary as Phase 7, still true): the Postgres COPY-in step
on the `screening-engine` side (`ReleaseImporter.import_release`) against this phase's actual
live UN release bundle -- neither sandbox has had a live Postgres this whole engagement. The
crawler-side half (produce a real, checksummed, independently-verifiable bundle) is proven;
the database-write half is not.

## 8. File map — Phase 9 ("Core Architecture Refactor": crawler/engine boundary)

The task this phase implements: enforce, in code, that this repository never does entity
resolution, PEP classification, or sanctions interpretation -- it stops at `RawRecord ->
Release`. Full rationale in `docs/decisions/crawler-engine-boundary.md` (new this phase); this
is the file map and honesty record.

```text
src/screening_crawler/
  raw_record.py     new -- RawRecord dataclass + from_source_record()/to_dict()
  record_diff.py     new -- replaces diff.py; diff_raw_records() keyed on
                     (record_type, source_record_id) -> content_hash only, never retains
                     payload (tracemalloc-proven in test_record_diff.py)
  connectors.py      new -- replaces datasets.py; SourceConfig (was DatasetMetadata),
                     Connector Protocol (was DatasetAdapter), load_connector()
  diff.py, datasets.py, projection.py, normalization.py, name_library.py   deleted --
                     FollowTheMoney projection and its supporting modules; the projection
                     *step* was removed, not relocated as code (see the ADR for why)
  pipeline.py, release.py, validation.py, pep.py, run.py, cli.py, release_reader.py, ids.py
                     rewritten to produce/consume RawRecord and record_diff instead of
                     entities/projection_statements; adapter -> connector renamed throughout
  cli.py             + crawl-due (priority-ordered, schedule-driven), source-health;
                     _crawl/_crawl_due now isolate one source's unexpected bug from the rest
                     of a --all/crawl-due batch (previously such a bug could abort the batch)

schemas/
  raw-record.schema.json      new
  release-manifest.schema.json  v2 -- raw_records role replaces entities/projection_statements;
                     no more ftm_schema_version/mapping_version/normalization_version

datasets/*/metadata.yml (all 9)  rewritten to the new SourceConfig field set, including
                     authority_tier (AUTHORITATIVE/RELIABLE_MEDIA/OPEN_DATA/UNVERIFIED) --
                     the source trust model docs/source-registry.md documents

docs/               README + architecture.md rewritten; source-registry.md, connectors.md,
                     raw-record-contract.md, scheduling.md, releases-and-provenance.md,
                     testing-and-evaluation.md, adding-a-source.md, decisions/ all new;
                     release-contract.md and source-onboarding.md retired in favor of the new
                     files above; operations.md/versioning.md/public-private-boundary.md/
                     field-inventory.md/the quarantine runbook updated in place

tests/              test_record_diff.py replaces test_diff.py; test_diff.py/test_projection.py/
                     test_name_library.py deleted; every dataset's test file rewritten to
                     assert native payload fields instead of projected properties;
                     test_run_engine.py/test_cli_crawl.py/test_cli_reference_ops.py updated
                     for the connector/base_url renames; one new isolation regression test
```

**Known, explicitly tracked limitation**: only `un_sc_consolidated` and `gh_parliament` have an
engine-side normalizer wired up in `screening-engine` as of this phase (see that repo's own
progress notes). Every other dataset here produces valid, schema-conformant `RawRecord`s with no
consumer yet built for them -- this is a scope decision, not an oversight, and is the same
limitation `docs/decisions/crawler-engine-boundary.md` names directly.

**Verification**: `pytest tests -q` -- 137 passed, 1 known failure
(`test_schema_sync.py::test_release_manifest_schema_matches_screening_engine_sibling_repo`,
expected until the mirrored schema is copied into `screening-engine` as part of this same
refactor); `ruff check .` and `mypy src datasets` both clean;
`tools/check_public_repo.py` passes.

## Live source verification (2026-08-24, screening-engine's sanctions-completion task)

All five sanctions sources' real, live URLs were reachable and fetched successfully. Three
published cleanly: `un_sc_consolidated` (1,011 records), `us_ofac_consolidated` (481, after
fixing `datasets/us_ofac_consolidated/fields.yml` -- 14 real field paths observed live but not
yet reviewed, `akaList`/`idList` cardinality caps raised from 20 to 40 after real records with up
to 28/32 entries), `eu_fsf` (6,234, after the same class of fix -- 45 field paths,
`nameAlias`/`address` caps raised from 20 to 200/40 after real records with up to 145/27
entries). Both corrections are exactly what each dataset's own `metadata.yml` already flagged as
needing live confirmation before a production crawl -- now confirmed, not still open.

Two sources did **not** publish, and neither was patched over:

- `us_ofac_sdn`: the real list is 19,249 records, 1,876 of them (9.7%) `sdnType=Vessel`/
  `Aircraft` -- kinds this connector deliberately doesn't model (`QuarantineRequired` rather than
  guessing at an unmodeled schema). Modeling them needs a real entity-type decision on the engine
  side too (today: person/organization only); out of scope for a "smallest correction."
- `gb_ofsi`: the real, current UK Sanctions List (published by FCDO, not the historical OFSI
  `ConList.xml`) uses a different XML schema entirely -- `<Designations><Designation>` with
  `Names`/`NameType` and `IndividualEntityShip`, not the modeled `<ConsolidatedList>
  <FinancialSanctionsTarget>` with positional `Name1..Name6` and `GroupTypeDescription`. Zero
  records parsed. This is exactly what the dataset's own "least-verified dataset onboarded so
  far" note anticipated; a real parser rewrite is needed and was not attempted here.

One incidental fix: `src/screening_crawler/field_inventory.py` had a pre-existing
`ruff check .` finding (`UP038`, unrelated to any of the above) fixed to keep that gate clean.

## Ghana historical PEP coverage + media-crawler source audit

Populated `datasets/gh_article71/intake/current.yml` (25 entries: 7 historical Chief Justices,
1980-2017-overlapping succession, plus the current 18-seat Supreme Court bench) and
`datasets/gh_siga_boards/intake/current.yml` (9 entries: SIGA's own governing board) with real,
cited data -- both were empty placeholders before. Every entry was sourced from
`judicial.gov.gh`/`siga.gov.gh` pages fetched and verified byte-for-byte (not read through a
summarizing tool) before transcription, and every entry is staged at `state: EVIDENCED`, **never
`PUBLISHED`** -- the parser's `reviewed_by != asserted_by` dual-review gate cannot honestly be
satisfied by a single AI session pretending to be two people, so nothing here reaches a release
or the live database until an actual second person reviews it against the cited URL. Verified:
`build-pep-release` for both correctly quarantines with "no PUBLISHED assertions" against the
populated files. Full source audit (what's covered, what's genuinely blocked and why -- two
government-gazette archives were found and rejected as sources because their own `robots.txt`
explicitly disallows AI-crawling) is `docs/ghana-pep-coverage.md` in the screening-engine repo,
since it documents cross-repo coverage state, not just this repo's data.

`tests/test_gh_pep_datasets.py` updated: `gh_mmdce`/`gh_siga_boards`'s "still an empty
placeholder" test now only covers `gh_mmdce` (genuinely still empty -- the ministry's MMDCE
appointments are scattered across individual news posts, not a structured directory, a larger
research effort not attempted this session); a new parametrized test covers `gh_article71`/
`gh_siga_boards` instead, asserting the actual safety invariant (nothing published, every entry
cited, dual-review still pending) rather than "empty".

Separately, a real source audit for the live media-crawler milestone (Ghana News Agency,
MyJoyOnline, Graphic Online -- the task's first three named publishers) is
`docs/media-crawler-source-audit.md`: MyJoyOnline has a working RSS feed with full article text
inline plus a Google News Sitemap, no AI-bot exclusion found, and is recommended as the first
real connector target; GNA and Graphic Online are real and permissive but their actual feed/
discovery paths weren't resolved this session. No connector code was written -- scaffolding
stops at the documented audit, per this session's own priority order (Ghana PEP coverage first).

Validation this session: `pytest` 158 passed (1 pre-existing, unrelated failure deselected --
`test_no_generated_data_is_present_in_repository_tree`, caused by already-committed `releases/`
bundles predating this session, not by anything above), `ruff check src datasets tests` clean,
`mypy src datasets` clean (the project's own documented command; `tests/` is intentionally not
mypy-strict per README).

## Ghana PEP review-package governance + the first live media connector (MyJoyOnline)

Two-objective session, per explicit user scoping: (A) move the 34 `EVIDENCED` Ghana PEP entries
toward legitimate publication if independent review was genuinely available, else build a real
review package and stop; (B) one complete, production-quality live media vertical slice.

**Objective A**: no independent reviewer was available (still a single AI session) --
`docs/pep-review-governance.md` (new) documents the check and the decision not to self-publish in
full. Built `screening_crawler.review_package` + `screening-crawler
generate-pep-review-package <key>` (new CLI command, read-only w.r.t. the intake file) and
generated `docs/reviews/gh_article71-review-package.md` (25 entries) and
`docs/reviews/gh_siga_boards-review-package.md` (9 entries) -- deterministic, regeneratable
Markdown a human reviewer can actually work from. Re-ran `build-pep-release` for both: still
correctly quarantines with "produced no PUBLISHED assertions". **Zero entries published, zero
intake-file edits, zero engine ingestion this session** -- governance was not bypassed.

**Objective B**: `datasets/gh_myjoyonline_news/` -- the first real `news`/`RELIABLE_MEDIA` source.
Re-verified the live source directly before coding (robots.txt still permissive, feed still real
with `content:encoded` full-text, `ETag`/`Last-Modified` both present). RSS-only discovery
(`content:encoded` already carries the full article body -- no second canonical-page fetch
needed for text; `news-sitemap.xml` confirmed real but deliberately not wired in v1). New
`record_kind: "NewsArticle"` `RawRecord` contract (`docs/media-source-myjoyonline.md` has the
full field table and every scope decision -- what's captured, what's deliberately not: no
`modified_at`, no `section`, no image bytes). XML-entity-expansion hardening
(`_reject_dangerous_xml`) scoped to this connector only, existing gov-source XML parsers
untouched. No new HTTP dependency -- stdlib `urllib` (`HttpFetchTransport`, unchanged) handled
the feed fine.

Real live proof, this session, three sequential runs against the actual production feed: (1)
first crawl published a release with 50/50 articles extracted, zero field-coverage quarantine
findings, clean human-readable `article_text` (script tags correctly stripped, verified by
reading raw `raw_records.ndjson` output directly); (2) an immediate second crawl came back
`UNCHANGED` (real HTTP 304 via the feed's own `ETag`) -- no duplicate release; (3) after polling
until the live feed's `ETag` actually changed (a real background `Monitor` task, not a fixed
sleep), a third crawl published again with `diff_summary`: 45 unchanged, 3 amended, 2 added, 2
removed, net `percentage_delta: 0.0` -- exactly the expected shape for a rolling ~50-item window
turning over normally, no duplicate explosion, `anomaly_threshold: 0.9` nowhere close to
tripping. Full detail in `docs/media-source-myjoyonline.md`'s "Live crawl results".
13 new connector tests (`tests/test_gh_myjoyonline_news.py`) plus 4 for the review-package
renderer (`tests/test_review_package.py`) cover: valid extraction, per-item malformation being
skipped (not quarantining the whole feed), script-tag stripping, tracking-parameter
canonicalization, author/tag/image conditional capture, UTC date parsing, regeneration
determinism, zero-item/malformed-XML/DOCTYPE quarantine, and duplicate-canonical-URL rejection.

`docs/media-crawler-architecture.md` (new) records what's reused vs. genuinely new vs.
deliberately not built yet (no second connector, no shared discovery abstraction from a sample
size of one, no image-byte acquisition, no `httpx` decision forced from one source).
`docs/adding-a-source.md`/`docs/source-registry.md` updated to move MyJoyOnline from "planned" to
shipped.

Validation: `pytest tests/` 175 passed, same 1 pre-existing unrelated failure
(`test_no_generated_data_is_present_in_repository_tree`, confirmed via `git status --short
releases/` showing zero changes attributable to this session). `ruff check src datasets tests`
clean. `mypy src datasets` clean.

---

## SESSION -- PHASE 8A: GHANA NEWS AGENCY (second media source)

**Live source audit.** Canonical site is `https://gna.org.gh/` (WordPress). The domain
`www.ghananewsagency.org` is an **unrelated parked GoDaddy for-sale listing**, not GNA. GNA
`robots.txt` is Yoast-standard permissive (only wp-admin/search/wp-json disallowed); **no
`llms.txt` / `ai.txt` / Content-Signal / AI-bot block**. **NOT blocked.** No usable RSS/Atom
(all `/feed` URLs `301` -> home); WordPress core sitemap lists posts oldest-first with no
`<lastmod>`. Discovery therefore = the publisher's own **front page** (~90-95 dated article
links); bodies from individual article pages (Yoast JSON-LD `NewsArticle` + `entry-content`
div). Full audit: `docs/media-source-gna.md`.

**Connector** (`datasets/gh_gna_news/`, `connector_type: html`, `change_detection:
content_hash`, `request_pacing_seconds: 0.5`, parser `gh-gna-news-html-v1`). **Two-phase
acquisition**, the `gh_parliament` pattern: `acquisition_requests()` returns the front page
plus (once a prior release exists on disk) the newest 20 article URLs, ranked by
`discovery_rank`. Emits `NewsArticleRef` (front-page link: `canonical_url`, `headline`,
`discovery_rank`) on the bootstrap run and for unfetched links; `NewsArticle` (the shared
media payload + `modified_at` + `discovery_rank`) for fetched article pages. `articleSection`
-> `tags[]`. Defensive cross-check drops a target URL the current front page no longer links.
Quarantines on: no front-page artifact, zero article links, a document > 4 MB. Skips (never
raises) a single unparseable article page. No GNA-only schema invented.

**Live crawl.** Run 1 (bootstrap): 94 `NewsArticleRef`, PUBLISHED. Run 2 (enriched): 20
`NewsArticle` (ranks 0-19, text 638-7297 chars, `published_at` 20/20, `modified_at` 20/20,
`authors` 20/20, `lead_image_url` 11/20) + 74 `NewsArticleRef`, PUBLISHED, ~13-29 s. Run 3
(steady state): 20 fresh bodies, diff `added/removed` from real wire velocity, no mass
duplication -- the engine retains every Article.

**MyJoy vs GNA.** Different: discovery (RSS vs front-page HTML + N fetches), acquisition phases
(1 vs 2), body source (inline vs article page), change detection (HTTP 304 vs content_hash),
`modified_at` (absent vs present), date format (RFC 2822 vs ISO 8601). Same: authority tier,
`RELIABLE_MEDIA` trust rule, body normalization (strip HTML -> paragraph text), `NewsArticle`
payload shape. **Shared-abstraction review: no shared media framework extracted from two
connectors** -- the only genuine duplication is two ~15-line helpers (HTML->text, date->ISO);
deferred to connector #3.

**Tests.** `tests/test_gh_gna_news.py` (12): front-page discovery order/filtering, article
payload extraction, unusable-page skip, two-phase bootstrap vs enriched, stale-target drop,
no-front-page quarantine, zero-links quarantine, oversized-document refusal, metadata
validity. All synthetic fixtures ("Faketown", "Synthetic Minister", 2099 dates). `ruff check`
+ `mypy src datasets` clean. `pytest`: `test_gh_gna_news.py` 12/12, registry/field/pipeline
suites green; the one pre-existing failure
(`test_no_generated_data_is_present_in_repository_tree`) is local `releases/` artifacts from
Aug 24-27, gitignored, unrelated to this session.

Docs: `docs/media-source-gna.md` (new), `docs/media-crawler-architecture.md`. No Git writes.

---

## SESSION -- PHASE 8B: GRAPHIC ONLINE (third media source) + shared media helpers

**Live audit.** `www.graphic.com.gh` (Joomla behind Cloudflare). robots.txt permissive for
content (disallows Joomla infra + `/archive/`, `/item/`, `/date/`, `/general-news/`, `/blog/`,
...); blocks `ia_archiver` / `archive.org_bot` only; explicitly allows `meta-externalagent`;
**no llms.txt / ai.txt / Content-Signal / AI-bot block -- NOT blocked**. Has a **working news
RSS feed** (`/news?format=feed&type=rss`, ~25 items) but the item `<description>` is an excerpt
only -- full body from article pages (`itemprop="articleBody"`). Named journalist bylines
(`itemprop="author"`; house byline "GraphicOnline" dropped). **No `dateModified`** anywhere.
Full audit: `docs/media-source-graphic.md`.

**Connector** (`datasets/gh_graphic_news/`, `connector_type: rss`, `change_detection:
content_hash`, `request_pacing_seconds: 0.5`, parser `gh-graphic-news-rss-html-v1`).
**Two-phase acquisition** (the `gh_gna_news` pattern): feed -> `NewsArticleRef` bootstrap ->
next run fetches the newest 25 article bodies by `discovery_rank`. Shared `NewsArticle` payload
+ `discovery_rank`; no `modified_at`. `_trim_trailing_chrome` cuts the in-body newsletter CTA /
"Read also:" / share strip (added mid-session after the first crawl leaked chrome). 14 tests
(synthetic fixtures).

**Live crawl.** Run 1: 25 `NewsArticleRef`, PUBLISHED. Run 2: 25 `NewsArticle` (text
800-7297 ch, published_at 25/25, authors 24/25, image 24/25 after the og:image fix), ~24 s.
Run 3 (steady state): 0 added / 0 removed. Graphic publishes ~2.4 articles/hour -- well within
the 25/run capacity.

**Third-connector generalization (8B-38/39).** Extracted `src/screening_crawler/mediaparse.py`
-- `html_to_paragraph_text`, `strip_tags`, `rfc822_to_utc_iso`, `iso8601_to_utc_iso`,
`reject_xml_doctype` -- now genuinely duplicated verbatim across all three media connectors.
MyJoy / GNA / Graphic refactored onto it (also removed a dead `_MONTHS` dict in GNA).
**No base connector class, no plugin framework** -- two-phase acquisition (GNA discovers from
HTML, Graphic from RSS), canonical-URL rules and field sets stay source-specific. `test_mediaparse.py`
(6 tests). All 3 connector suites + registry/field/pipeline/parliament regression: 59 green.

**Validation.** `ruff check src datasets tests` clean, `mypy src datasets` clean (52 files).
`pytest`: 206 passed, 1 failed -- the failure is the pre-existing unrelated
`test_no_generated_data_is_present_in_repository_tree` (local `releases/` artifacts from
Aug 24-27, gitignored). `docs/media-source-graphic.md` (new), `docs/media-crawler-architecture.md`,
`docs/source-registry.md`. No Git writes.

## Phase 8C -- Citi Newsroom, the fourth media source (single-phase JSON)

**Source audit** (`citinewsroom.com`, WordPress + Cloudflare). `robots.txt` is **fully
permissive** -- `User-agent: * / Allow: /`, no `Disallow`, no `Crawl-delay`. No llms.txt /
ai.txt / Content-Signal / AI-bot block. A generic fetcher gets Cloudflare `403`; the project's
own identified transport (`User-Agent: screening-crawler/<version>`, plain stdlib GET, no
stealth) gets **HTTP 200 everywhere** -- and the connector uses that same transport. **NOT
blocked.** No usable RSS (all `/feed` URLs `302` -> home, like GNA). But the **WordPress core
REST API** (`GET /wp-json/wp/v2/posts?per_page=40&_embed=1`) returns the full body
(`content.rendered`), `date_gmt` + `modified_gmt`, canonical `link`, named byline, tags and
featured image in one JSON response. Full audit: `docs/media-source-citi.md`.

**Connector** (`datasets/gh_citi_news/`, `connector_type: json`, `change_detection:
content_hash`, `request_pacing_seconds: 0.0`, parser `gh-citi-news-wp-json-v1`).
**Single-phase** -- one JSON request per run, **no `NewsArticleRef` bootstrap, no
`discovery_rank`, no article-page refetch**. The first real departure from the two-phase
`prepare_for_run` / `acquisition_requests` pattern GNA and Graphic share. First media source
with a real source-provided `modified_at` (`modified_gmt`, ~28% of a window). Body cleanup
removes wp-embedded oEmbed cards, `<iframe>` embeds and a trailing "Read Also:" promo before
`mediaparse.html_to_paragraph_text`. Article-URL pattern allows percent-escapes in the slug
(WordPress URL-encodes `GH¢` -> `gh%c2%a2`). 18 tests (synthetic fixtures), incl. a
deterministic release-to-release incrementality test (one post edited, one rolled off, one
new).

**Live crawl.** Run 1: `PUBLISHED`, `release-807b21fc…`, **40 `NewsArticle`** (no refs), ~4 s,
1 request. Body 779-6423 ch; `published_at` 40/40, `modified_at` 12/40, `authors` 35/40,
`tags` 40/40, `lead_image_url` 40/40. Representative articles span politics/government, legal
(Supreme Court), crime/road-safety, business. Run 2 (same dir, ~2 min later): fetched fresh,
diff `unchanged=40, added=0, removed=0` (Citi published nothing in the interval) -- no
duplicate explosion, no false deletion -- then the immutable-release builder correctly refused
a duplicate content-derived release. Citi publishes ~3.2 articles/hour (weekday); the 40/run
window has ample headroom for a 2-hourly poll.

**Known shared-run-engine gap (surfaced, not fixed -- no run-engine redesign this phase).**
`run.py` reaches the terminal `UNCHANGED` state only on an HTTP `304`. A `content_hash` source
with byte-stable upstream (Citi's REST endpoint offers no `304`) ends an identical re-crawl in
`VALIDATION_FAILED` at the immutable-release guard instead. GNA/Graphic never hit this (their
feed/front-page bytes shift every poll). Recommended follow-up: an "empty diff -> `UNCHANGED`,
skip release build" short-circuit for every `content_hash` source. Details:
`docs/media-source-citi.md`.

**Fourth-connector generalization (8C-47/48).** `mediaparse.py` **unchanged** -- Citi reuses
`html_to_paragraph_text` / `strip_tags` / `iso8601_to_utc_iso`; its JSON feed-safety check
(non-empty JSON array) replaces `reject_xml_doctype`, and its chrome trim stays local. GNA and
Citi now share a verbatim 4-line canonical-URL rule (force trailing slash) -- **not** extracted
(2 adopters; the extract-at-3 bar `mediaparse.py` itself was created under). Still **no base
connector class, no plugin framework**.

**Validation.** `ruff check src datasets tests` clean, `mypy src datasets` clean (54 files).
`pytest`: 223 passed, 1 failed -- the failure is the pre-existing unrelated
`test_no_generated_data_is_present_in_repository_tree` (local `releases/` artifacts from
Aug 24-27, gitignored). `docs/media-source-citi.md` (new), `docs/media-crawler-architecture.md`,
`docs/source-registry.md`, `docs/media-crawler-source-audit.md`. No Git writes.

## Gate 8C.1 -- content_hash unchanged-run remediation (run engine)

**Defect** (surfaced by `gh_citi_news` in Phase 8C, generic): `run.py` reached the terminal
`UNCHANGED` state only on an HTTP `304`. A `content_hash` source never sends a conditional
request, so a byte-stable upstream always answers `200` with the full body -- which was then
parsed, diffed to "nothing changed", and handed to `ReleaseBuilder.build`, which computed the
same content-derived release id and raised `FileExistsError` (caught as `VALIDATION_FAILED`).
HTTP-304 sources terminate before a body is diffed and never hit it.

**Fix** (`src/screening_crawler/run.py`, generic -- no Citi special-case): after the diff,
before the anomaly gate -- if a previous release exists AND `not delta.added and not
delta.amended and not delta.removed` AND `delta.unchanged_count > 0`, transition to `UNCHANGED`
(recording `previous_release_id`) and return without building a Release. The
`unchanged_count > 0` guard keeps a source that returned nothing / collapsed in volume on its
existing failure path. HTTP-304 short-circuit and MyJoy's conditional-GET behaviour unchanged.

**Tests** (`tests/test_run_engine.py`, 3 new): `test_content_hash_identical_second_run_is_
unchanged_not_validation_failed` (identical HTTP-200 rerun -> `UNCHANGED`, `error_code None`,
`release_id None`, `healthy`, `previous_release_id` retained, `DIFFING` in transitions, exactly
one Release on disk); `test_content_hash_changed_second_run_still_publishes` (added 1 ->
`PUBLISHED`, 2 Releases); `test_content_hash_malformed_second_source_still_fails_safely`
(non-array JSON -> `VALIDATION_FAILED`/`PARSE_FAILED`/`QUARANTINED`, `healthy False`, 1
Release). Regression across all `content_hash` connectors + the ETag path green.

**Proven live:** `gh_citi_news` 4th crawl (byte-stable upstream) -> `UNCHANGED`; `gh_3news_news`
run 3 (feed + 25 pages byte-stable) -> `UNCHANGED`. No spurious `VALIDATION_FAILED`, no
duplicate Release.

## Phase 8D -- 3News, the fifth media source (two-phase RSS, Next.js RSC body)

**Source audit** (`3news.com`, Media General Ghana; Next.js App Router + Cloudflare).
`robots.txt`: `User-agent: *` -> `Allow: /` (only `/api/`, `/admin/`, `/_next/`, auth routes
disallowed) plus a Cloudflare-managed `Content-Signal: search=yes,ai-train=no,use=reference`
(Article 4 EU DSM Directive reservation). The connector's UA (`screening-crawler/<version>`)
is not any of the specifically-disallowed crawler names and is not spoofed -> falls under
`User-agent: *`. **NOT blocked.** The Content-Signal is honoured: content is indexed for
retrieval, stored as reference evidence (headline + link + summary), and no model trains on it
(the deterministic Phase-6 path). WP REST disabled; **working RSS feed** (`/feed.xml`,
excerpt-only). Full audit: `docs/media-source-3news.md`.

**Connector** (`datasets/gh_3news_news/`, `connector_type: rss`, `change_detection:
content_hash`, `request_pacing_seconds: 0.5`, parser `gh-3news-news-rss-rsc-v1`).
**Two-phase** -- feed -> `NewsArticleRef` bootstrap -> next run fetches the newest 25 article
pages by `discovery_rank`. The article body is extracted from the Next.js **React Server
Components stream** (the longest length-prefixed `<ref>:T<hexlen>,<html>` blob inside
`self.__next_f.push(...)`). Third media source with a real source `modified_at`
(`article:modified_time`). 14 tests (synthetic fixtures with a synthetic RSC stream).

**Live crawl.** Run 1: 50 `NewsArticleRef` PUBLISHED (~1.8 s). Run 2: 25 `NewsArticle` + 25
`NewsArticleRef` PUBLISHED (~80 s; body 1189-7822 ch, modified_at 25/25, authors 17/25, image
25/25). Run 3 (byte-stable): **`UNCHANGED`** (Gate 8C.1 on a second content_hash source). Diff
`added 25 / removed 25 / unchanged 25` on the bootstrap->enriched transition is record-kind
churn (ref->article for the 25 bodied URLs), not a deletion -- total count unchanged.

**Engine.** `gh_3news_news` in `db/seed_sources.sql` (test + dev; fresh-schema PASS). Real
release ingested via the real boundary functions: 50 raw (25 NewsArticle + 25 NewsArticleRef)
-> **25 Articles / 25 Observations, 0 rejected**; `NewsArticleRef` ignored; idempotent
re-ingest. Association (`media_association_v2` unchanged): **1 LINKED, 3 POSSIBLE, 0 AMBIGUOUS,
0 REJECTED**. The LINKED (Abdul-Fatawu Alhassan, MP for Yendi) manually verified correct -- the
DVLA-Yendi-office article states "The Member of Parliament for Yendi, Abdul-Fatawu Alhassan,
described the commissioning..." + a direct quote. Classification: **1 NEUTRAL_INFORMATIONAL /
NONE, 0 ADVERSE** (routine local event). Evidence: **1 3News Evidence item** (OTHER_MEDIA).

**Fifth-connector generalization (8D-47/48).** `mediaparse.rank_prior_release_targets`
extracted (3News is the third verbatim copy of the two-phase `prepare_for_run` body); GNA /
Graphic / 3News refactored onto it. Still **no base class / framework** -- canonical-URL rules
diverge (3News *strips* the trailing slash GNA/Citi *force*), body extraction and field sets
stay per-connector.

**Validation.** `ruff check src datasets tests` clean, `mypy src datasets` clean (56 files).
`pytest`: 241 passed, 1 failed -- the pre-existing unrelated
`test_no_generated_data_is_present_in_repository_tree` (local `releases/` artifacts, Aug 24-27,
gitignored). `docs/media-source-3news.md` (new), `docs/media-crawler-architecture.md`,
`docs/source-registry.md`, `docs/media-crawler-source-audit.md`. No Git writes.

## Phase 8E -- Ghanaian Times, the sixth media source (single-phase WP REST)

**Source audit** (`ghanaiantimes.com.gh`, New Times Corporation -- Ghana's state-owned daily;
WordPress). `robots.txt` is the plainest of the six: standard Yoast `User-agent: * /
Disallow:` (an empty Disallow = allow everything), only declaring the sitemap -- **no
llms.txt / ai.txt / Content-Signal / TDM directive / crawl-delay / bot block. NOT blocked.**
The site exposes BOTH a full-content RSS feed (`/feed/`, `content:encoded`, but only 10 items)
and a working WP REST API. The connector uses the REST API's 40-item window. Full audit:
`docs/media-source-ghanaian-times.md`.

**Connector** (`datasets/gh_ghanaian_times_news/`, `connector_type: json`, `change_detection:
content_hash`, `request_pacing_seconds: 0.0`, parser `gh-ghanaian-times-news-wp-json-v1`).
**Single-phase**, the `gh_citi_news` shape -- one JSON request per run, no `NewsArticleRef`
bootstrap. Two source-specific wrinkles handled locally: (1) `_embedded.author` is always the
generic account "Admin1", so the byline is read from the trailing "By: <name>" body paragraph
(splitting only on " & " / " and " into <=2 names, dropping house bylines); (2)
`content.rendered` ends with a "GTimeslogo" chrome image + a "#TimesNewsPlus" / "Follow our
WhatsApp Channel" / "Read More" cross-promo (teaser posts truncate the body at "Read More" --
the lead is kept verbatim). 17 tests (synthetic fixtures). Fastest cadence of the six (~4.2
articles/hour).

**Live crawl.** Run 1: `PUBLISHED`, `release-3ed5603c...`, ~6 s, 1 request, **40 NewsArticle**,
0 skipped (body 264-12818 ch, modified_at 40/40, authors 20/40, tags 0/40 -- GT has categories
but no post_tag terms, image 36/40). Coverage of the nine-board dissolution, the NAM address,
the Chief Imam / optional-Arabic statement, the New Winneba mob attack -- the official-statement
overlap Phase 8E targeted. Run 2 (byte-stable): **`UNCHANGED`** (Gate 8C.1 on the third
content_hash source; no VALIDATION_FAILED, no second Release, `previous_release_id` retained).

**Engine.** `gh_ghanaian_times_news` in `db/seed_sources.sql` (test + dev; fresh-schema PASS).
Real release ingested via the real boundary functions: 40 raw -> **40 Articles / 40
Observations, 0 rejected**; idempotent re-ingest. `regroup_source`: **1 group of 2** -- a
*within-source* exact duplicate (the newsroom published "13 Premier League clubs secure SSNIT
Clearance Certificates" twice, slugs `.../certificates/` and `.../certificates-2/`, byte-
identical headline+body). `media_dedup_v1` (`EXACT_NORMALIZED_HEADLINE_BODY`, per-source) is
working exactly as designed for a same-publisher duplicate -- **NOT a cross-source v2 group,
NOT a policy change**. Association (`media_association_v2` unchanged): **0 LINKED, 4 POSSIBLE,
0 AMBIGUOUS, 0 REJECTED** (Elizabeth Ofosu-Adjare / Felix Kwakye Ofosu / Haruna Iddrisu passing
mentions; Alex Saab / Cilia Flores incidental in a Venezuela-oilfields wire story -- all
`incidental`/`lead_paragraph` POSSIBLE, correctly not LINKED). 0 classifications, 0 ADVERSE, 0
Evidence items.

**Sixth-connector generalization (8E-54/55).** `mediaparse.py` **unchanged** -- the review
found no new genuinely-verbatim duplication: Ghanaian Times and Citi share the WP-REST parse
*shape* but differ in the byline source, the URL pattern and the chrome markers. Still no base
class / framework -- six readable source-specific connectors + small shared helpers.

**Validation.** `ruff check src datasets tests` clean, `mypy src datasets` clean (58 files).
`pytest`: 258 passed, 1 failed -- the pre-existing unrelated
`test_no_generated_data_is_present_in_repository_tree` (local `releases/` artifacts, Aug 24-27,
gitignored). `docs/media-source-ghanaian-times.md` (new), `docs/media-crawler-architecture.md`,
`docs/source-registry.md`, `docs/media-crawler-source-audit.md`. No Git writes.

## 2026-11-26 -- Source collection plan (decisions recorded, nothing built)

Every crawler decision from 2026-11-10 to 2026-11-26 is now in one place,
[docs/source-collection-plan.md](docs/source-collection-plan.md): no move of the development
database (the server is loaded by a fresh crawl), capture every published field, raw bytes kept
so parsers re-read instead of re-fetching, the unchanged boundary (normalizing and spelling
variants are engine work), the sanctions formats (on hold), stated relationships, GDELT as
discovery only, ORC on hold, refused websites not crawled, the source-adding skill, descriptive
names. The work is ordered there with descriptive dataset keys.

### 2026-11-26: Wikidata biography queries; field inventory corrections

- `gh_wikidata_offices`: `biography_education` and `biography_facts` queries (education with the
  degree, occupation, place of birth, awards, memberships, party), the kinship (P1039) on
  relatives and relatives with no English label. Parser `gh-wikidata-offices-2026-11-26`. Checked
  live: 3,152 and 7,675 statements, 8 s and 31 s.
- `fields.yml`: UN `NAME_ORIGINAL_SCRIPT` retained (not mapped); EU `designationDate` populated.
- 406 tests pass; public-repo check clean.

### 2026-11-26 (later): live run; QLever pace

- Live `crawl-due` (via the engine's sync): the five sanctions lists, EOCO, SEC, police and six
  news sites published or unchanged. One publisher answered 502 three times and was paused for
  an hour, as designed.
- A manual `gh_wikidata_offices` run met 429 from QLever and was paused. `traffic.yml` now paces
  `qlever.dev` at one query a minute.

### 2026-11-27: run traffic and the status snapshot

- `metering.py`: each run records its requests, bytes in and out, response codes, failed attempts
  and waiting and fetching time, per website (`CrawlRun.traffic`).
- `crawler_status.py`: `<work>/status.json` after every `crawl-due` and `crawl`; `screening-crawler
  status` prints it. The engine's importer forwards it to the admin area.
- 408 tests pass; public-repo check clean.

### 2026-11-27 (later): retention

- `retention.py` and `screening-crawler prune`: superseded releases (after an hour, so an
  importer still reading one is not cut off) and downloaded originals past 90 days that no kept
  release names. Documented in docs/architecture.md, "Retention".
- 411 tests pass.
