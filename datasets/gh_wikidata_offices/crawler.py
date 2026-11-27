"""Wikidata public-office connector for Ghana -- who held which public office, when.

Discovery runs four read-only SPARQL queries (``queries/*.rq``) against QLever's public
Wikidata endpoint (https://qlever.dev/api/wikidata). Wikidata's own query service disallows
``/sparql`` in its robots.txt, so it is never used; QLever publishes no robots restriction and
serves the same Wikidata statements (counts checked identical on 2026-10-15). The four queries:

  holdings    every position-held (P39) statement of a human who held a Ghana-scoped office
              (position country/jurisdiction = Ghana) or who is a Ghanaian citizen, with its
              start/end dates and their published precision, successor/predecessor, electoral
              district, parliamentary term and parliamentary group
  leadership  chief executive / chairperson / board member / director statements recorded on
              Ghanaian organizations (the inverse direction Wikidata sometimes uses instead)
  persons     names, aliases, description, birth/death dates, gender, citizenship and the
              Wikimedia Commons image (P18) of every person the two queries above name
  entities    every office and organization those statements reference: type, parent body,
              the organization an office directs (P2389), logo (P154), website, dates
  relations_* three queries for the same people, each with the other party's English label and
              the statement's dates: family (P22 father, P25 mother, P26 spouse, P40 child,
              P3373 sibling, P1038 relative, with the kinship (P1039) when stated, and a
              relative's name in any language when Wikidata has no English one), business
              (P108 employer, P1830 owner of) and titles (P511 honorific, P97 noble title).
              Three, not one: QLever runs each in seconds but times out on their union
              (checked live 2026-11-09)
  biography_* two queries for the same people: education (P69, with the degree, P512) and
              occupation (P106), place of birth (P19), awards (P166, dated by P585), memberships
              (P463) and political party (P102). Each statement is a `relation` record like the
              ones above (checked live 2026-11-26: 3,152 and 7,675 rows, 8 s and 31 s)

The photographs and logos these records name are fetched by a separate enrichment source,
gh_wikidata_images, from this dataset's latest release: discovery and media acquisition run on
their own cadence and one never blocks the other.

Trust: OPEN_DATA. Wikidata is a community-maintained reference, not the authority for any office;
these records support and broaden public-office coverage, and the screening engine keeps them
distinct from authoritative PEP facts. No classification, identity resolution or current/former
derivation happens here.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlencode

from screening_crawler.acquisition import FetchRequest
from screening_crawler.connectors import SourceConfig
from screening_crawler.errors import QuarantineRequired
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent
# The endpoint is configuration: metadata.yml's base_url, read once here (docs/adding-a-source.md).
ENDPOINT = SourceConfig.from_path(ROOT / "metadata.yml").base_url or ""
QUERY_NAMES = (
    "holdings", "leadership", "persons", "entities",
    "relations_family", "relations_business", "relations_titles",
    "biography_education", "biography_facts",
)
# Structural floors: a result far below these is a broken or truncated query, not a change in
# who held office.
MIN_HOLDINGS = 1000
MIN_PERSONS = 1000
# Wikimedia asks automated clients to identify themselves; no personal contact is sent.
_HEADERS = {
    "Accept": "application/sparql-results+json",
    "User-Agent": "screening-crawler (Risk360 compliance screening; public-office connector)",
}
_MAX_JSON_BYTES = 80_000_000
_ENTITY = "http://www.wikidata.org/entity/"
_STATEMENT = "http://www.wikidata.org/entity/statement/"
_FILEPATH = "http://commons.wikimedia.org/wiki/Special:FilePath/"


def query_url(name: str) -> str:
    text = (ROOT / "queries" / "_prefixes.rq").read_text() + (ROOT / "queries" / f"{name}.rq").read_text()
    return f"{ENDPOINT}?{urlencode({'query': text})}"


def _qid(value: str) -> str:
    return value.removeprefix(_ENTITY)


def _wikidata_date(value: str, precision: str | None) -> tuple[str, str] | None:
    """Wikidata time value -> (ISO text at the published precision, precision name). 9 = year,
    10 = month, 11 = day; anything coarser (decade, century) is not a usable office date."""
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", value)
    if not match or precision is None:
        return None
    year, month, day = match.groups()
    if precision == "11":
        return f"{year}-{month}-{day}", "exact"
    if precision == "10":
        return f"{year}-{month}", "month"
    if precision == "9":
        return year, "year"
    return None


def commons_file_name(image_value: str) -> str:
    """P18/P154 value (a Special:FilePath URL) -> the Commons file name, spaces as underscores."""
    return unquote(image_value.removeprefix(_FILEPATH)).replace(" ", "_")


def _bindings(body: bytes) -> list[dict[str, str]]:
    if len(body) > _MAX_JSON_BYTES:
        raise QuarantineRequired(f"SPARQL response is implausibly large ({len(body)} bytes)")
    data = json.loads(body)
    rows = data.get("results", {}).get("bindings")
    if not isinstance(rows, list):
        raise QuarantineRequired("SPARQL response has no results.bindings")
    return [{key: str(cell.get("value", "")) for key, cell in row.items()} for row in rows]


def _put(native: dict[str, Any], key: str, value: Any) -> None:
    """Only published values are recorded; an absent fact stays absent, never null."""
    if value not in (None, "", []):
        native[key] = value


def _dated(native: dict[str, Any], prefix: str, row: dict[str, str], value_key: str) -> None:
    parsed = _wikidata_date(row.get(value_key, ""), row.get(f"{value_key}Precision"))
    if parsed:
        native[f"{prefix}"] = parsed[0]
        native[f"{prefix}_precision"] = parsed[1]


def parse_holdings(rows: list[dict[str, str]], artifact_id: str) -> list[ParsedRecord]:
    """One office_holding record per Wikidata statement. A statement with several optional
    qualifier values repeats across rows; the first published value of each is kept and the
    scope that first named it wins (ghana_position before ghanaian_citizen)."""
    by_statement: dict[str, dict[str, Any]] = {}
    for row in sorted(rows, key=lambda r: (r.get("scope") != "ghana_position", r["statement"])):
        statement = row["statement"].removeprefix(_STATEMENT)
        native = by_statement.setdefault(
            statement,
            {
                "statement_id": statement,
                "person_qid": _qid(row["person"]),
                "position_qid": _qid(row["position"]),
                "scope": row.get("scope", "ghanaian_citizen"),
            },
        )
        if "start" not in native:
            _dated(native, "start", row, "start")
        if "end" not in native:
            _dated(native, "end", row, "end")
        for key, column in (
            ("organization_qid", "org"),
            ("replaces_qid", "replaces"),
            ("replaced_by_qid", "replacedBy"),
        ):
            if key not in native and row.get(column, "").startswith(_ENTITY):
                native[key] = _qid(row[column])
        for key, column in (
            ("electoral_district", "districtLabel"),
            ("parliamentary_term", "termLabel"),
            ("parliamentary_group", "groupLabel"),
        ):
            if key not in native:
                _put(native, key, row.get(column))
    return [
        ParsedRecord(
            record_kind="office_holding",
            publisher_native_key=f"wikidata-statement-{native['statement_id']}",
            locator=f"https://www.wikidata.org/wiki/{native['person_qid']}#P39",
            native=native,
            artifact_ids=(artifact_id,),
            asserted_valid_from=native.get("start"),
            asserted_valid_to=native.get("end"),
        )
        for native in by_statement.values()
    ]


def parse_leadership(rows: list[dict[str, str]], artifact_id: str) -> list[ParsedRecord]:
    records: dict[str, ParsedRecord] = {}
    for row in rows:
        statement = row["statement"].removeprefix(_STATEMENT)
        if statement in records:
            continue
        native: dict[str, Any] = {
            "statement_id": statement,
            "person_qid": _qid(row["person"]),
            "organization_qid": _qid(row["org"]),
            "role": row["role"],
            "scope": "organization_leadership",
        }
        _dated(native, "start", row, "start")
        _dated(native, "end", row, "end")
        records[statement] = ParsedRecord(
            record_kind="leadership_role",
            publisher_native_key=f"wikidata-statement-{statement}",
            locator=f"https://www.wikidata.org/wiki/{native['organization_qid']}",
            native=native,
            artifact_ids=(artifact_id,),
            asserted_valid_from=native.get("start"),
            asserted_valid_to=native.get("end"),
        )
    return list(records.values())


def parse_persons(rows: list[dict[str, str]], artifact_id: str) -> list[ParsedRecord]:
    records = []
    for row in rows:
        qid = _qid(row["person"])
        native: dict[str, Any] = {"person_qid": qid, "name": row["name"]}
        _put(native, "description", row.get("description"))
        _put(native, "aliases", sorted({a for a in row.get("aliases", "").split("|") if a}))
        _dated(native, "birth_date", row, "birthDate")
        death = re.match(r"^\d{4}-\d{2}-\d{2}", row.get("deathDate", ""))
        _put(native, "death_date", death.group(0) if death else None)
        _put(native, "gender", row.get("gender"))
        _put(native, "citizenship", sorted({c for c in row.get("citizenship", "").split("|") if c}))
        if row.get("imageFile", "").startswith(_FILEPATH):
            native["image_file"] = commons_file_name(row["imageFile"])
        records.append(
            ParsedRecord(
                record_kind="person",
                publisher_native_key=f"wikidata-person-{qid}",
                locator=f"https://www.wikidata.org/wiki/{qid}",
                native=native,
                artifact_ids=(artifact_id,),
            )
        )
    return records


def parse_entities(rows: list[dict[str, str]], artifact_id: str) -> list[ParsedRecord]:
    records = []
    for row in rows:
        qid = _qid(row["entity"])
        native: dict[str, Any] = {"entity_qid": qid, "name": row["name"]}
        _put(native, "description", row.get("description"))
        _put(native, "kinds", sorted({k for k in row.get("kinds", "").split("|") if k}))
        _put(native, "country_code", row.get("countryCode"))
        for key, column in (("directs_qid", "directsOrg"), ("parent_qid", "parentOrg")):
            if row.get(column, "").startswith(_ENTITY):
                native[key] = _qid(row[column])
        if row.get("logoFile", "").startswith(_FILEPATH):
            native["logo_file"] = commons_file_name(row["logoFile"])
        _put(native, "website", row.get("officialWebsite"))
        for key, column in (("inception", "inceptionDate"), ("dissolved", "dissolvedDate")):
            match = re.match(r"^\d{4}-\d{2}-\d{2}", row.get(column, ""))
            _put(native, key, match.group(0)[:4] if match else None)
        records.append(
            ParsedRecord(
                record_kind="entity",
                publisher_native_key=f"wikidata-entity-{qid}",
                locator=f"https://www.wikidata.org/wiki/{qid}",
                native=native,
                artifact_ids=(artifact_id,),
            )
        )
    return records


def parse_relations(rows: list[dict[str, str]], artifact_id: str) -> list[ParsedRecord]:
    """One relation record per Wikidata statement, as published: who it is about, what the other
    party is to them, and that party's own item id and label. Nothing is inferred -- a relative
    is not a close associate, an employer is not an ownership, and no PEP or risk meaning is
    attached here."""
    records: dict[str, ParsedRecord] = {}
    for row in rows:
        statement = row["statement"].removeprefix(_STATEMENT)
        if statement in records:
            continue
        native: dict[str, Any] = {
            "statement_id": statement,
            "subject_qid": _qid(row["person"]),
            "relation": row["relation"],
            "target_qid": _qid(row["target"]),
            "target_name": row["targetName"],
            "target_kind": row["targetKind"],
        }
        # The degree of an education, or the kind of relative ("cousin"), when stated.
        _put(native, "detail", row.get("detail"))
        _dated(native, "since", row, "start")
        _dated(native, "until", row, "end")
        records[statement] = ParsedRecord(
            record_kind="relation",
            publisher_native_key=f"wikidata-statement-{statement}",
            locator=f"https://www.wikidata.org/wiki/{native['subject_qid']}",
            native=native,
            artifact_ids=(artifact_id,),
            asserted_valid_from=native.get("since"),
            asserted_valid_to=native.get("until"),
        )
    return list(records.values())


class WikidataOfficesParser:
    # 2026-11-09: `relation` records from the three relations_* queries. 2026-11-26: the two
    # biography_* queries, a relation's `detail` and relatives with no English name.
    version = "gh-wikidata-offices-2026-11-26"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        queries = {query_url(name): name for name in QUERY_NAMES}
        parsers = {
            "holdings": parse_holdings,
            "leadership": parse_leadership,
            "persons": parse_persons,
            "entities": parse_entities,
            "relations_family": parse_relations,
            "relations_business": parse_relations,
            "relations_titles": parse_relations,
            "biography_education": parse_relations,
            "biography_facts": parse_relations,
        }
        records: list[ParsedRecord] = []
        found: set[str] = set()
        for artifact in snapshot.artifacts:
            name = queries.get(artifact.request_url)
            if name is None:
                continue
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            found.add(name)
            records.extend(parsers[name](_bindings(body), artifact.id))
        missing = set(QUERY_NAMES) - found
        if missing:
            raise QuarantineRequired(f"gh_wikidata_offices snapshot lacks queries: {sorted(missing)}")
        return records


class GhWikidataOfficesConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = WikidataOfficesParser()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")

    def acquisition_requests(self) -> tuple[FetchRequest, ...]:
        return tuple(FetchRequest(url=query_url(n), headers=dict(_HEADERS)) for n in QUERY_NAMES)

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        findings: list[str] = []
        kinds = [r.record_kind for r in records]
        # Structural floors catch an empty or truncated query result without fixing a headcount.
        if kinds.count("office_holding") < MIN_HOLDINGS:
            findings.append(f"only {kinds.count('office_holding')} office holdings returned")
        if kinds.count("person") < MIN_PERSONS:
            findings.append(f"only {kinds.count('person')} persons returned")
        keys = [r.publisher_native_key for r in records]
        if len(keys) != len(set(keys)):
            findings.append("gh_wikidata_offices emitted a duplicate record key")
        return findings


connector = GhWikidataOfficesConnector()
