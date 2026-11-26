# Connectors

A `Connector` (`src/screening_crawler/connectors.py`) is the small structural contract every
`datasets/<key>/crawler.py` module satisfies via a module-level `connector` object:

```python
class Connector(Protocol):
    @property
    def metadata(self) -> SourceConfig: ...
    @property
    def parser(self) -> SourceParser: ...
    @property
    def inventory(self) -> FieldInventory: ...
    def validate_source(self, snapshot, records, store) -> list[str]: ...
```

`load_connector(key)` (`connectors.py`) imports `datasets.<key>.crawler` and returns its
`connector` — the one lookup every CLI command and the run engine route through, so adding source
#10 never means editing a central dispatch table, only adding a new `datasets/<key>/` package (see
[docs/adding-a-source.md](adding-a-source.md)).

PEP-shaped, human-intake sources implement the analogous but distinct `pep.PepConnector`, loaded
through `pep.load_pep_connector` — see [docs/architecture.md](architecture.md)'s "PEP-shaped
sources get their own connector contract" for why this is a real interface split rather than an
inconvenience to work around.

## `connector_type` and reusable parsing

`SourceConfig.connector_type` classifies each source as `xml`, `html`, `rss`, `json`, `csv`, `pdf`,
or `custom`. Today every shipped dataset's parser (`datasets/<key>/crawler.py`) is implemented
directly against its own source shape — there is not yet a shared `XmlSourceParser`/
`HtmlSourceParser` base class that multiple datasets subclass. `connector_type` is honest metadata
about a source's shape (used by `SourceConfig.validate()` and by anyone reading `list-sources`
output), not yet a dispatch mechanism. Extracting a shared base class is worth doing once a second
dataset of the same `connector_type` needs materially the same parsing logic — five sources
currently share `xml` (`un_sc_consolidated`, `us_ofac_sdn`, `us_ofac_consolidated`, `eu_fsf`,
`gb_ofsi`) but each parses a different publisher-specific XML shape, so forcing a shared base class
today would be premature abstraction, not simplification. This is a known gap, tracked here rather
than silently implied to already exist.

**Update 2026-11-01:** the gap is closed by configuration rather than base classes — see
[docs/decisions/collectors-from-configuration.md](decisions/collectors-from-configuration.md).
A dataset whose `metadata.yml` has `acquire: {collector: file}` and an `extract` section, and no
`crawler.py`, is read by the shared `file` collector. All five XML sanctions sources now carry
those settings and reproduce their hand-written parsers on real data; each `crawler.py` still
runs until it is deliberately removed.

## Connector isolation

One broken source must never take down another. This holds at two levels:

- **Within a single run**: `run_source` (`run.py`) catches every gate-relevant failure (fetch,
  parse, validation, quarantine) as a typed terminal run state, not an exception — see
  [docs/architecture.md](architecture.md)'s "Live crawler run engine".
- **Across a batch**: `crawler crawl --all` and `crawler crawl-due` (`cli.py::_crawl`,
  `cli.py::_crawl_due`) each loop over multiple sources and catch both `RunAlreadyInProgress` and
  any other unanticipated exception from `run_source` per source, recording it in that source's
  result row (exit code `8` for an unexpected bug, `7` for a lock conflict) and continuing to the
  next source rather than aborting the whole batch. `tests/test_cli_reference_ops.py::
  test_crawl_all_isolates_one_sources_unexpected_bug_from_the_rest` proves this directly by
  injecting a synthetic bug into one source mid-batch.

**Health reporting**: `crawler source-health --work <dir>` (`cli.py::_source_health`) reports
`HEALTHY`/`FAILED`/`NEVER_RUN` per source from each source's own most recent run record
(`CrawlRun.healthy`), independent of every other source's status — a failing source is visible on
its own, never masked by an unrelated source's success, and never itself hides one.
