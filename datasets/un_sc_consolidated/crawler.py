"""Versioned parser and projection for UN-shaped XML fixtures."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from screening_crawler.connectors import SourceConfig
from screening_crawler.errors import QuarantineRequired
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent


def _text(element: ElementTree.Element, name: str) -> str | None:
    child = element.find(name)
    if child is None or child.text is None:
        return None
    value = child.text.strip()
    return value or None


def _native_value(element: ElementTree.Element) -> Any:
    children = list(element)
    if not children:
        return (element.text or "").strip()
    grouped: dict[str, list[Any]] = {}
    for child in children:
        tag = child.tag.rsplit("}", 1)[-1]
        grouped.setdefault(tag, []).append(_native_value(child))
    return {
        tag: values[0] if len(values) == 1 else values
        for tag, values in sorted(grouped.items())
    }


def _children(element: ElementTree.Element, name: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for child in element.findall(name):
        row = _native_value(child)
        if row:
            rows.append(row)
    return rows


class UnXmlParserV1:
    # v2 (2026-08-06): INDIVIDUAL_DOCUMENT and INDIVIDUAL_PLACE_OF_BIRTH are now collected
    # explicitly as lists (docs/versioning.md: "byte-to-record behavior, native shape... "
    # requires a bump) -- v1 silently kept only the last of either when a record had more
    # than one, confirmed against the real live source (one individual had 14 documents).
    version = "un-xml-v2"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        records: list[ParsedRecord] = []
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            for _event, element in ElementTree.iterparse(io.BytesIO(body), events=("end",)):
                tag = element.tag.rsplit("}", 1)[-1]
                if tag in {"INDIVIDUALS", "ENTITIES"}:
                    expected = "INDIVIDUAL" if tag == "INDIVIDUALS" else "ENTITY"
                    unexpected = sorted(
                        {
                            child.tag.rsplit("}", 1)[-1]
                            for child in element
                            if child.tag.rsplit("}", 1)[-1] != expected
                        }
                    )
                    if unexpected:
                        raise QuarantineRequired(
                            f"unknown record structures under {tag}: {unexpected}"
                        )
                    element.clear()
                    continue
                if tag == "CONSOLIDATED_LIST":
                    unexpected = sorted(
                        {
                            child.tag.rsplit("}", 1)[-1]
                            for child in element
                            if child.tag.rsplit("}", 1)[-1] not in {"INDIVIDUALS", "ENTITIES"}
                        }
                    )
                    if unexpected:
                        raise QuarantineRequired(
                            f"unknown top-level UN structures: {unexpected}"
                        )
                    element.clear()
                    continue
                if tag not in {"INDIVIDUAL", "ENTITY"}:
                    continue
                native = self._native(element, tag)
                native_key = native.get("DATAID")
                if not native_key:
                    raise ValueError(f"{tag} record lacks publisher DATAID")
                records.append(
                    ParsedRecord(
                        record_kind=tag,
                        publisher_native_key=native_key,
                        locator=f"/{tag}[DATAID={native_key}]",
                        native=native,
                        artifact_ids=(artifact.id,),
                    )
                )
                element.clear()
        return records

    def _native(self, element: ElementTree.Element, tag: str) -> dict[str, Any]:
        scalar_fields = (
            "DATAID",
            "VERSIONNUM",
            "FIRST_NAME",
            "SECOND_NAME",
            "THIRD_NAME",
            "FOURTH_NAME",
            "UN_LIST_TYPE",
            "REFERENCE_NUMBER",
            "LISTED_ON",
            "COMMENTS1",
            "GENDER",
        )
        native: dict[str, Any] = {}
        for field in scalar_fields:
            values = [value for child in element.findall(field) if (value := (child.text or "").strip())]
            if values:
                native[field] = values[0] if len(values) == 1 else values
        prefix = "INDIVIDUAL" if tag == "INDIVIDUAL" else "ENTITY"
        aliases = _children(element, f"{prefix}_ALIAS")
        addresses = _children(element, f"{prefix}_ADDRESS")
        if aliases:
            native[f"{prefix}_ALIAS"] = aliases
        if addresses:
            native[f"{prefix}_ADDRESS"] = addresses
        known_direct = set(scalar_fields) | {f"{prefix}_ALIAS", f"{prefix}_ADDRESS"}
        if tag == "INDIVIDUAL":
            # These four are genuinely repeatable in the live source (a real individual was
            # observed 2026-08-06 with 14 INDIVIDUAL_DOCUMENT children) -- the generic
            # single-value fallback below would silently keep only the *last* one and drop
            # the rest, which is exactly the "invented missing values by omission" this
            # parser must not do. Collected explicitly, the same way ALIAS/ADDRESS already
            # are, so nothing is lost regardless of how many a given record has.
            dates = _children(element, "INDIVIDUAL_DATE_OF_BIRTH")
            nationalities = _children(element, "NATIONALITY")
            documents = _children(element, "INDIVIDUAL_DOCUMENT")
            places_of_birth = _children(element, "INDIVIDUAL_PLACE_OF_BIRTH")
            if dates:
                native["INDIVIDUAL_DATE_OF_BIRTH"] = dates
            if nationalities:
                native["NATIONALITY"] = nationalities
            if documents:
                native["INDIVIDUAL_DOCUMENT"] = documents
            if places_of_birth:
                native["INDIVIDUAL_PLACE_OF_BIRTH"] = places_of_birth
            known_direct |= {
                "INDIVIDUAL_DATE_OF_BIRTH",
                "NATIONALITY",
                "INDIVIDUAL_DOCUMENT",
                "INDIVIDUAL_PLACE_OF_BIRTH",
            }
        # Everything else observed in the live source (TITLE, DESIGNATION, LIST_TYPE,
        # LAST_DAY_UPDATED, LAST_REVIEWED_ON, NAME_ORIGINAL_SCRIPT, HAS_INTERPOL_LINK,
        # INTERPOL_LINK, SORT_KEY, SORT_KEY_LAST_MOD, ...) is confirmed (live data, 2026-08-06,
        # 736 individuals / 275 entities) to appear at most once per record, so the generic
        # single-value fallback below does not lose anything for them -- verified by direct
        # inspection, not assumed. `properties_for` reads several of these straight out of the
        # generic capture rather than needing a second explicit list here.
        for child in element:
            child_tag = child.tag.rsplit("}", 1)[-1]
            if child_tag not in known_direct:
                native[child_tag] = _native_value(child)
        return native


class UnConnector:
    """FollowTheMoney projection (name/alias/address/program/... mapping) used to live here as
    ``UnProjectionProfileV1``; it moved to screening-engine's ``sanctions/normalizers/
    un_sc_consolidated.py`` when normalization became the engine's responsibility -- see
    docs/decisions/crawler-engine-boundary.md. Nothing about the native field shape changed:
    the engine's normalizer reads the exact same DATAID/FIRST_NAME/UN_LIST_TYPE/... keys this
    parser has always produced.
    """

    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = UnXmlParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")

    def validate_source(self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore) -> list[str]:
        del snapshot, store
        findings: list[str] = []
        if not records:
            findings.append("UN snapshot contains no designation records")
        return findings


connector = UnConnector()
