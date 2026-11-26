# ADR: Crawler/engine responsibility boundary

## Context

Earlier revisions of this repository ran a pure `Projector` step that turned each parsed
`SourceRecord` into a FollowTheMoney entity with property-level provenance
(`ProjectionStatement`), via per-dataset `*ProjectionProfileV1` classes. That logic lived in the
same repository as acquisition and parsing, and had no access to any other source's data, so every
dataset's projection rules were necessarily local and non-shareable — even though PEP
classification, sanctions interpretation, and entity resolution are fundamentally cross-source
concerns.

## Decision

This repository stops at `RawRecord -> Release`. It answers exactly one question — "what did a
source publish, and when" — and never classifies PEP status, interprets sanctions designations,
does entity resolution, calls Yente, or owns any part of the Knowledge Layer. `screening-engine`
owns everything from ingestion through the Knowledge Layer: identity, PEP, sanctions, evidence,
provenance, indexing, Yente, screening.

## Why

- Semantic interpretation (is this person a PEP, is this designation active, is this the same
  entity as an existing record) requires cross-source context this repository, by design, never
  has — one source at a time, no database.
- Keeping the crawler acquisition-only means one broken interpretation rule can never block a
  publisher's data from being captured and preserved; interpretation can be re-run without
  re-crawling.
- A `RawRecord`'s `payload` carries the full native dict, so nothing is lost by deferring
  interpretation — it can be added, fixed, or extended in the engine without touching this repo.

## Alternatives considered

- **Keep projection in the crawler, move only classification to the engine.** Rejected: this
  still means "interpretation" is split across a repo boundary partway through, and the crawler
  would still need FollowTheMoney/entity-schema knowledge it has no legitimate use for otherwise
  (see [docs/architecture.md](../architecture.md)'s system invariants — this repo holds no
  database or search-index credentials by design, and entity-schema modeling only matters once
  something is prepared to store and query entities).
- **A shared library for projection, imported by both repos.** Rejected for this pass: it
  reintroduces exactly the coupling this boundary is meant to remove, and the two repos already
  have a well-defined contract (`RawRecord`) that doesn't require sharing code, only a schema.

## Amendment (2026-10-11): the research egress

Withdrawn 2026-11-06 (see below). Owner decision. Live web access for an investigation is approved, and it belongs on this side
of the boundary: `screening_crawler.research` ([docs/research-egress.md](../research-egress.md))
is the only place such search and fetches happen. It is acquisition only. It holds no database
or search-index credentials, classifies nothing and resolves no identity; it returns bounded
plain text with provenance to the engine, which owns interpretation. It does not produce
`RawRecord`s or releases, and it is optional and off by default.

## Amendment (2026-10-30): the OpenSanctions relay

Withdrawn: the engine calls OpenSanctions directly since 2026-11-02, and the egress was removed
2026-11-06. Owner decision. The engine's optional OpenSanctions screening channel reaches OpenSanctions'
hosted API through the research egress (`research/opensanctions.py`,
[docs/research-egress.md](../research-egress.md), "OpenSanctions relay"), so the engine still
never reaches the internet. The relay is transport only: it forwards a closed, engine-built
request to one fixed host with the key it holds, and returns the answer unread. It does not
score, filter, rank, classify or resolve anything, and keeps nothing; deciding what an answer
means stays in the engine. This is the one sense in which the crawler side "calls Yente" (the
hosted API is Yente): as a relay, never as a screening of its own.

## Amendment (2026-11-06): research egress removed

Owner decision. The engine's investigation feature was removed, and with it its only consumer,
`screening_crawler.research`. The crawler again does one thing: collect registered sources into
releases. The two amendments above are kept as history.

## Amendment (2026-11-10): the research egress comes back

Owner decision, recorded in the engine repository
(`docs/decisions/media-entities-deep-search-reverse-image.md`). Deep search and web
reverse-image search are in scope again for a signed-in user's screening, and the 2026-10-11
amendment applies again: all live search, page fetches and image lookups happen on this side,
in `screening_crawler.research`, and the engine fetches nothing itself. The design is
[../research-egress.md](../research-egress.md), restored with this decision. The code is not
yet restored; it is in Git history from before 2026-11-06. The OpenSanctions relay
(2026-10-30) is not restored.

Unchanged: the crawler does not interpret. Deciding that an article's subject becomes an
Adverse Media entity is the engine's job; the crawler only collects the articles.

## Consequences

- Every dataset's `crawler.py` lost its `*ProjectionProfileV1` class; only the parser and
  `SourceConfig` remain.
- `screening-engine` must independently implement a normalizer per source to go from `RawRecord`
  to Knowledge Layer facts — this is real, non-duplicated work, not eliminated by this decision,
  just relocated to where cross-source context actually exists.
- Only `un_sc_consolidated` and `gh_parliament` have an engine-side normalizer as of this pass;
  every other dataset produces valid `RawRecord`s with no consumer yet wired up. This is a known,
  explicitly tracked limitation, not a silent gap.
