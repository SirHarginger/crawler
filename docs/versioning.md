# Parser and release versioning

Versions identify behavior, not deployment dates.

- Increment a dataset's `parser_version` (`SourceConfig.parser_version`) whenever byte-to-record
  behavior, native shape, locators, extent logic, OCR, or archive decoding changes. It's carried
  onto every `RawRecord.parser_version` that connector produces.
- Increment the field-inventory version (`fields.yml`) whenever paths, types, enumeration sets,
  cardinality, coverage, dispositions, or reasons change — see
  [docs/field-inventory.md](field-inventory.md).
- Increment `release_schema_version` (`ReleaseVersions`) only for the bundle contract itself.
  Breaking changes require coordinated `screening-engine` ingestion-boundary support — see
  [docs/releases-and-provenance.md](releases-and-provenance.md)'s "Changing the contract".

Every `RawRecord` carries the exact versions needed to reproduce it (`parser_version`,
`connector_version`). A parser change regenerates records from retained Layer 0 bytes without
contacting the publisher again.

There is no `mapping_version` or `normalization_version` in this repository anymore — those
tracked the old FollowTheMoney projection step (entity schema selection, property mapping,
name/date/country normalization), which moved to `screening-engine` along with the projection
logic itself (see [docs/decisions/crawler-engine-boundary.md](decisions/crawler-engine-boundary.md)).
Name-equivalence/orthography/frequency data for entity matching now lives and versions
independently in the engine's identity layer, not here — this repository never does name matching
or entity resolution.
