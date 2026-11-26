"""Versioned parser and projection for OFAC SDN-shaped XML fixtures."""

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

#  "title" added 2026-08-28 -- a real top-level field observed against the live 19,319-record
# export (never triggered by the hand-built fixture); see the _SUPPORTED_SDN_TYPES comment below
# for how this was found.
_SCALAR_TEXT_FIELDS = ("uid", "firstName", "lastName", "sdnType", "remarks", "title")
_LIST_WRAPPERS = (
    "programList",
    "akaList",
    "addressList",
    "idList",
    "dateOfBirthList",
    "nationalityList",
    # "citizenshipList"/"placeOfBirthList" added 2026-08-28: both are real elements observed
    # against the live export, structurally identical to nationalityList/dateOfBirthList (one
    # repeated child per entry) -- previously captured only by _native()'s generic fallback,
    # which (unlike _rows()) collapses a single child to a bare dict instead of a one-item list,
    # producing two different observed paths for the exact same field depending on how many
    # citizenships/birthplaces one record happens to have ($.citizenshipList.citizenship.country
    # vs $.citizenshipList.citizenship[].country) -- both hit the field-inventory's unknown-path
    # gate and both needed a fields.yml entry regardless, so moving them here instead fixes the
    # shape ambiguity permanently rather than papering over it with two field-inventory entries.
    "citizenshipList",
    "placeOfBirthList",
)
#  "Vessel"/"Aircraft" added 2026-08-28 after fetching and inspecting the real, current live
# SDN.XML (19,319 real entries: 7,516 Individual / 9,921 Entity / 1,540 Vessel / 342 Aircraft --
# previously the whole snapshot quarantined on the first Vessel/Aircraft entry, so 0 records
# ever loaded). Aircraft entries need no new native-field extraction at all -- they only use the
# already-modeled `idList`/`id` mechanism, with aircraft-specific `idType` values (e.g.
# "Aircraft Model", "Aircraft Manufacturer's Serial Number (MSN)") that `fields.yml`'s
# `$.idList[].idType` rule already accepts (open string, no `known_values` constraint). Vessel
# entries introduce one new element, `<vesselInfo>`, with exactly six real observed child fields
# (confirmed by inspecting the full 1,540-vessel real distinct field set, not guessed) --
# `_native()`'s existing "capture anything unrecognized" fallback already extracts it correctly;
# see fields.yml's new `$.vesselInfo.*` entries for the field-inventory accounting.
_SUPPORTED_SDN_TYPES = frozenset({"Individual", "Entity", "Vessel", "Aircraft"})


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(element: ElementTree.Element, name: str) -> str | None:
    # `{*}name` matches `name` under any (or no) namespace -- the real
    # publisher XML is namespaced, fixtures may or may not be.
    child = element.find(f"{{*}}{name}")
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
        tag = _local(child.tag)
        grouped.setdefault(tag, []).append(_native_value(child))
    return {
        tag: values[0] if len(values) == 1 else values
        for tag, values in sorted(grouped.items())
    }


def _texts(element: ElementTree.Element, wrapper: str, item: str) -> list[str]:
    container = element.find(f"{{*}}{wrapper}")
    if container is None:
        return []
    return [
        value
        for child in container.findall(f"{{*}}{item}")
        if (value := (child.text or "").strip())
    ]


def _rows(element: ElementTree.Element, wrapper: str, item: str) -> list[dict[str, Any]]:
    container = element.find(f"{{*}}{wrapper}")
    if container is None:
        return []
    return [_native_value(child) for child in container.findall(f"{{*}}{item}")]


class OfacSdnXmlParserV1:
    version = "ofac-sdn-xml-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        records: list[ParsedRecord] = []
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            for _event, element in ElementTree.iterparse(io.BytesIO(body), events=("end",)):
                tag = _local(element.tag)
                if tag != "sdnEntry":
                    if tag in {"sdnList", "publshInformation"}:
                        element.clear()
                    continue
                sdn_type = _text(element, "sdnType")
                if sdn_type not in _SUPPORTED_SDN_TYPES:
                    raise QuarantineRequired(
                        f"unsupported sdnType {sdn_type!r}; only "
                        f"{sorted(_SUPPORTED_SDN_TYPES)} are modelled"
                    )
                native = self._native(element)
                native_key = native.get("uid")
                if not native_key:
                    raise ValueError("sdnEntry record lacks publisher uid")
                records.append(
                    ParsedRecord(
                        record_kind=sdn_type,
                        publisher_native_key=native_key,
                        locator=f"/sdnEntry[uid={native_key}]",
                        native=native,
                        artifact_ids=(artifact.id,),
                    )
                )
                element.clear()
        return records

    def _native(self, element: ElementTree.Element) -> dict[str, Any]:
        native: dict[str, Any] = {}
        for field in _SCALAR_TEXT_FIELDS:
            value = _text(element, field)
            if value is not None:
                native[field] = value
        programs = _texts(element, "programList", "program")
        if programs:
            native["programList"] = programs
        for wrapper, item in (
            ("akaList", "aka"),
            ("addressList", "address"),
            ("idList", "id"),
            ("dateOfBirthList", "dateOfBirthItem"),
            ("nationalityList", "nationality"),
            ("citizenshipList", "citizenship"),
            ("placeOfBirthList", "placeOfBirthItem"),
        ):
            rows = _rows(element, wrapper, item)
            if rows:
                native[wrapper] = rows
        # Nothing observed is ever silently discarded: any structure this
        # dataset does not yet model is still captured so field accounting
        # can flag it as an unknown path rather than lose it.
        known = set(_SCALAR_TEXT_FIELDS) | set(_LIST_WRAPPERS)
        for child in element:
            tag = _local(child.tag)
            if tag in known:
                continue
            native[tag] = _native_value(child)
        return native


class OfacSdnConnector:
    """FollowTheMoney projection used to live here as ``OfacSdnProjectionProfileV1``; it moved
    to screening-engine's sanctions normalizers -- see docs/decisions/crawler-engine-boundary.md
    (screening_engine/sanctions/normalizers.py now has a real normalizer for this dataset,
    covering Individual/Entity/Vessel/Aircraft record kinds). This connector's RawRecords are
    correct and complete regardless of normalizer status, since the native payload is never
    lossy -- see `_native()`'s "nothing observed is ever silently discarded" fallback.
    """

    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = OfacSdnXmlParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        findings: list[str] = []
        if not records:
            findings.append("OFAC SDN snapshot contains no designation records")
        return findings


connector = OfacSdnConnector()
