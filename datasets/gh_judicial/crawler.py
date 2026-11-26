"""Judiciary of Ghana connector -- Chief Justice succession + current Supreme Court bench.

Two official judicial.gov.gh pages, fetched every run and both required for a complete
snapshot:

  1. "List of Chief Justices" -- a plain <table> the Judiciary publishes: an implicit row
     number, NAME, and PERIOD ("1977-1986"). A complete historical succession from 1876 to
     whoever most recently left the office. Year ranges only; this connector never invents a
     month or day. Every row becomes a historical `occupancy` record with year precision.
  2. "Supreme Court Judges" -- the current bench as a numbered <table>, the sitting Chief
     Justice designated in row 1 ("... - Chief Justice"). No dates are published here, so
     every record from this page carries valid_from/valid_to = null, precision "unknown", and
     asserts only "currently holds this office". The Chief Justice designation additionally
     emits a second `occupancy` record for the Chief Justice office itself -- one person, two
     concurrent current positions, which is exactly what the temporal PEP model is for.

This module stops at a RawRecord-ready native payload per office-holding. No PEP
classification, identity resolution, or current/former derivation -- those are screening-engine
concerns (see docs/architecture.md's responsibility boundary). Deterministic, linear-time, no
DOM library, no network at parse time.
"""

from __future__ import annotations

import re
from html import unescape
from pathlib import Path
from typing import Any

from screening_crawler.acquisition import FetchRequest
from screening_crawler.connectors import SourceConfig
from screening_crawler.errors import QuarantineRequired
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent

# The endpoints are configuration: metadata.yml's base_url and endpoints, read once here
# (docs/adding-a-source.md).
_CONFIG = SourceConfig.from_path(ROOT / "metadata.yml")
CHIEF_JUSTICES_URL = _CONFIG.base_url or ""
SUPREME_COURT_URL = _CONFIG.endpoints["supreme_court"]
DECLARED_PAGE_COUNT = 2
_MAX_HTML_BYTES = 3_000_000

CHIEF_JUSTICE_TITLE = "Chief Justice of the Republic of Ghana"
SUPREME_COURT_JUSTICE_TITLE = "Justice of the Supreme Court of Ghana"
INSTITUTION = "Judiciary of Ghana"

_TABLE_RE = re.compile(r"<table\b.*?</table>", re.IGNORECASE | re.DOTALL)
_ROW_RE = re.compile(r"<tr\b.*?</tr>", re.IGNORECASE | re.DOTALL)
_CELL_RE = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_PERIOD_RE = re.compile(r"(1[89]\d{2}|20\d{2})\s*[-–—]\s*(1[89]\d{2}|20\d{2})")
_LEAD_NUMBER_RE = re.compile(r"^\s*\d+\s*[.)]?\s*")
_HONORIFIC_RE = re.compile(
    r"^(?:His Lordship|Her Ladyship|Hon\.|Honourable|Rt\.? Hon\.?|Sir|Justice)\s+",
    re.IGNORECASE,
)


class _UnsafeJudicialContent(QuarantineRequired):
    """A judicial.gov.gh document was implausibly large -- refused before parsing."""


def _text(raw: str) -> str:
    return re.sub(r"\s+", " ", unescape(_TAG_RE.sub(" ", raw)).replace("\xa0", " ")).strip()


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "unknown"


def _person_name(cell_text: str) -> str:
    """The published name minus a leading row number and a leading courtesy honorific. The
    Judiciary's own two pages differ (the history table prints "Georgina Theodora Wood"; the
    bench table prints "His Lordship Justice ..."), so a leading "His Lordship "/"Her Ladyship "
    /"Justice " is stripped for a consistent canonical primary name -- nothing else is
    rewritten, and "Esq."/"Prof."/suffixes are kept verbatim."""
    name = _LEAD_NUMBER_RE.sub("", cell_text).strip()
    # A cell like "1. His Lordship Justice Paul Baffoe-Bonnie - Chief Justice"
    name = re.split(r"\s+[-–]\s+Chief Justice\b", name, maxsplit=1)[0].strip()
    prev = None
    while prev != name:
        prev = name
        name = _HONORIFIC_RE.sub("", name).strip()
    return name


def parse_chief_justice_history(html: str) -> list[dict[str, str]]:
    """Every data row of the "List of Chief Justices" table, in document order. Rows without a
    recognisable NAME + PERIOD (the header row, any stray row) are skipped, never guessed."""
    table = _TABLE_RE.search(html)
    if not table:
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    ordinal = 0
    for row in _ROW_RE.findall(table.group(0)):
        cells = [_text(c) for c in _CELL_RE.findall(row)]
        cells = [c for c in cells if c]
        if len(cells) < 2:
            continue
        joined = " | ".join(cells)
        period = _PERIOD_RE.search(joined)
        if not period:
            continue  # header row ("NAME | PERIOD"), or a malformed row -- excluded, not fixed
        name_cell = cells[-2] if len(cells) >= 3 else cells[0]
        name = _person_name(name_cell)
        if not name or name.upper() == "NAME":
            continue
        key = _slug(name)
        if key in seen:
            continue
        seen.add(key)
        ordinal += 1
        printed = cells[0].rstrip(".) ") if len(cells) >= 3 and cells[0].rstrip(".) ").isdigit() \
            else str(ordinal)
        out.append(
            {
                "name": name,
                "valid_from": period.group(1),
                "valid_to": period.group(2),
                "row": printed,
            }
        )
    return out


def parse_supreme_court_bench(html: str) -> list[dict[str, Any]]:
    """Every Justice on the current "Supreme Court Judges" page, in listed order, flagging the
    row designated Chief Justice. The page is a numbered table; a row is either one cell
    ("1. His Lordship Justice X - Chief Justice") or two ("2.", "His Lordship Justice Y")."""
    tables = _TABLE_RE.findall(html)
    bench: list[dict[str, Any]] = []
    seen: set[str] = set()
    for table in tables:
        rows = _ROW_RE.findall(table)
        cell_texts = [[_text(c) for c in _CELL_RE.findall(r)] for r in rows]
        justice_rows = [
            " ".join(c for c in cells if c)
            for cells in cell_texts
            if any("justice" in c.lower() for c in cells)
        ]
        if len(justice_rows) < 3:
            continue  # not the bench table (nav lists, cookie notice, ...)
        for item, line in enumerate(justice_rows, start=1):
            is_cj = bool(re.search(r"\bchief justice\b", line, re.IGNORECASE))
            name = _person_name(line)
            if not name:
                continue
            key = _slug(name)
            if key in seen:
                continue
            seen.add(key)
            bench.append({"name": name, "is_chief_justice": is_cj, "item": str(item)})
        break
    return bench


def _history_record(entry: dict[str, str], artifact_id: str) -> ParsedRecord:
    person_key = f"gh-judicial-person-cj-{_slug(entry['name'])}"
    position_key = (
        f"gh-judicial-position-chief-justice-{_slug(entry['name'])}"
        f"-{entry['valid_from']}-{entry['valid_to']}"
    )
    return ParsedRecord(
        record_kind="occupancy",
        publisher_native_key=position_key,
        locator=f"{CHIEF_JUSTICES_URL} (List of Chief Justices table, row {entry['row']})",
        native={
            "person_native_key": person_key,
            "position_native_key": position_key,
            "published_name": entry["name"],
            "published_position": CHIEF_JUSTICE_TITLE,
            "institution": INSTITUTION,
            "roster_kind": "chief_justice_history",
            "valid_from": entry["valid_from"],
            "valid_to": entry["valid_to"],
            "precision": "year",
        },
        artifact_ids=(artifact_id,),
        asserted_valid_from=entry["valid_from"],
        asserted_valid_to=entry["valid_to"],
        precision="year",
    )


def _bench_records(entry: dict[str, Any], artifact_id: str) -> list[ParsedRecord]:
    person_key = f"gh-judicial-person-sc-{_slug(entry['name'])}"
    records: list[ParsedRecord] = []
    sc_position_key = f"gh-judicial-position-supreme-court-justice-{_slug(entry['name'])}"
    records.append(
        ParsedRecord(
            record_kind="occupancy",
            publisher_native_key=sc_position_key,
            locator=f"{SUPREME_COURT_URL} (Supreme Court Judges list, item {entry['item']})",
            native={
                "person_native_key": person_key,
                "position_native_key": sc_position_key,
                "published_name": entry["name"],
                "published_position": SUPREME_COURT_JUSTICE_TITLE,
                "institution": INSTITUTION,
                "roster_kind": "supreme_court_bench",
                "precision": "unknown",
            },
            artifact_ids=(artifact_id,),
            precision="unknown",
        )
    )
    if entry["is_chief_justice"]:
        cj_position_key = f"gh-judicial-position-chief-justice-current-{_slug(entry['name'])}"
        records.append(
            ParsedRecord(
                record_kind="occupancy",
                publisher_native_key=cj_position_key,
                locator=(
                    f"{SUPREME_COURT_URL} (Supreme Court Judges list, item {entry['item']} -- "
                    "Chief Justice designation)"
                ),
                native={
                    "person_native_key": person_key,
                    "position_native_key": cj_position_key,
                    "published_name": entry["name"],
                    "published_position": CHIEF_JUSTICE_TITLE,
                    "institution": INSTITUTION,
                    "roster_kind": "current_chief_justice",
                    "precision": "unknown",
                },
                artifact_ids=(artifact_id,),
                precision="unknown",
            )
        )
    return records


class GhJudicialHtmlParserV1:
    version = "gh-judicial-html-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        history_html: str | None = None
        bench_html: str | None = None
        history_artifact = ""
        bench_artifact = ""
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            if len(body) > _MAX_HTML_BYTES:
                raise _UnsafeJudicialContent(
                    f"judicial.gov.gh document at {artifact.request_url} is implausibly large "
                    f"({len(body)} bytes)"
                )
            text = body.decode("utf-8", errors="replace")
            url = artifact.request_url.split("#", 1)[0].split("?", 1)[0]
            if url == CHIEF_JUSTICES_URL:
                history_html, history_artifact = text, artifact.id
            elif url == SUPREME_COURT_URL:
                bench_html, bench_artifact = text, artifact.id

        if history_html is None or bench_html is None:
            raise QuarantineRequired(
                "gh_judicial snapshot is missing one of its two required pages"
            )

        history = parse_chief_justice_history(history_html)
        bench = parse_supreme_court_bench(bench_html)
        if not history:
            raise QuarantineRequired(
                "gh_judicial parsed zero rows from the List of Chief Justices table"
            )
        if not bench:
            raise QuarantineRequired(
                "gh_judicial parsed zero justices from the Supreme Court Judges page"
            )

        records: list[ParsedRecord] = [_history_record(e, history_artifact) for e in history]
        for entry in bench:
            records.extend(_bench_records(entry, bench_artifact))

        keys = [r.publisher_native_key for r in records]
        if len(keys) != len(set(keys)):
            raise QuarantineRequired("gh_judicial emitted a duplicate position key")
        return records


class GhJudicialConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GhJudicialHtmlParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")

    def acquisition_requests(self) -> tuple[FetchRequest, ...]:
        return (
            FetchRequest(url=CHIEF_JUSTICES_URL, headers={}),
            FetchRequest(url=SUPREME_COURT_URL, headers={}),
        )

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del store
        findings: list[str] = []
        history = [r for r in records if r.parsed.get("roster_kind") == "chief_justice_history"]
        bench = [r for r in records if r.parsed.get("roster_kind") == "supreme_court_bench"]
        current_cj = [
            r for r in records if r.parsed.get("roster_kind") == "current_chief_justice"
        ]
        if len(history) < 3:
            findings.append(
                f"gh_judicial parsed only {len(history)} Chief Justice history rows -- the "
                "table selector has almost certainly broken (a run-to-run volume drop is "
                "instead caught by the dataset anomaly threshold)"
            )
        if not bench:
            findings.append("gh_judicial parsed no current Supreme Court justices")
        if len(current_cj) != 1:
            findings.append(
                f"gh_judicial found {len(current_cj)} sitting Chief Justice designations "
                "on the Supreme Court page (expected exactly 1)"
            )
        keys = [r.publisher_native_key for r in records]
        if len(keys) != len(set(keys)):
            findings.append("gh_judicial emitted a duplicate position key")
        return findings


connector = GhJudicialConnector()
