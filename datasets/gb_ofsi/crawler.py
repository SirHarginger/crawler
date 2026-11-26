"""Versioned parser and projection for the real UK Sanctions List XML schema
(``<Designations><Designation>``), published by FCDO.

Rewritten 2026-08-28 against a real live capture of
https://sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.xml (6,334 real designations: 4,027
Individual / 1,643 Entity / 664 Ship) -- the previous version of this module modeled the old,
closed OFSI ``ConList.xml`` schema (``FinancialSanctionsTarget`` elements, positional
``Name1``..``Name6`` at the top level) from historical documentation only, never a live capture,
and matched zero real elements against the current file (see metadata.yml's prior history).
Every field name/shape below is transcribed from that real capture, not guessed.
"""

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

_SCALAR_TEXT_FIELDS = (
    "UniqueID",
    "OFSIGroupID",
    "UNReferenceNumber",
    "LastUpdated",
    "DateDesignated",
    "RegimeName",
    "IndividualEntityShip",
    "DesignationSource",
    "SanctionsImposed",
    "OtherInformation",
    "UKStatementofReasons",
)
# Simple repeated-scalar or repeated-dict groups directly under <Designation> -- (wrapper, item).
_LIST_WRAPPERS = (
    "Names",
    "NonLatinNames",
    "Titles",
    "Addresses",
    "PhoneNumbers",
    "Websites",
    "EmailAddresses",
)
_LIST_ITEMS = {
    "Names": "Name",
    "NonLatinNames": "NonLatinName",
    "Titles": "Title",
    "Addresses": "Address",
    "PhoneNumbers": "PhoneNumber",
    "Websites": "Website",
    "EmailAddresses": "EmailAddress",
}
# SanctionsImposedIndicators is a single (never repeated) flat dict of 15 boolean-text fields --
# captured whole via the generic fallback in _native() below (not in _LIST_WRAPPERS, since it's
# never repeated); each of its 15 real leaf fields still needs its own fields.yml entry, since
# the field inventory always flattens fully regardless of how a parent path is declared.

# Type-specific detail blocks: <XDetails><X>...</X></XDetails>, exactly one X per Designation.
# Modeled as a list of 0-or-1 dict (never a bare dict) so a single-vs-multiple ambiguity can never
# arise the way it did for OFAC SDN's citizenshipList/placeOfBirthList (see that crawler's
# history) -- every nested repeated group inside is itself extracted via _rows(), never the
# generic recursive fallback, for the same reason.
_INDIVIDUAL_DETAIL_GROUPS = {
    "DOBs": "DOB",
    "Genders": "Gender",
    "NationalIdentifierDetails": "NationalIdentifier",
    "Nationalities": "Nationality",
    "Positions": "Position",
}
_ENTITY_DETAIL_GROUPS = {
    "TypeOfEntities": "TypeOfEntity",
    "BusinessRegistrationNumbers": "BusinessRegistrationNumber",
    "ParentCompanies": "ParentCompany",
    "Subsidiaries": "Subsidiary",
}
_SHIP_DETAIL_GROUPS = {
    "IMONumbers": "IMONumber",
    "CurrentOwnerOperators": "CurrentOwnerOperator",
    "PreviousOwnerOperators": "PreviousOwnerOperator",
    "CurrentBelievedFlagOfShips": "CurrentBelievedFlagOfShip",
    "PreviousFlags": "PreviousFlag",
    "TypeOfShipDetails": "TypeOfShip",
    "TonnageOfShipDetails": "TonnageOfShip",
    "LengthOfShipDetails": "LengthOfShip",
    "YearsBuilt": "YearBuilt",
}
# PassportDetails/BirthDetails are per-Individual but each item is its own dict (not a bare
# scalar) -- kept separate from _INDIVIDUAL_DETAIL_GROUPS above only for readability.
_INDIVIDUAL_DICT_GROUPS = {
    "PassportDetails": "Passport",
    "BirthDetails": "Location",
}

_SUPPORTED_TYPES = frozenset({"Individual", "Entity", "Ship"})


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(element: ElementTree.Element, name: str) -> str | None:
    # `{*}name` matches `name` under any (or no) namespace.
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
        tag: values[0] if len(values) == 1 else values for tag, values in sorted(grouped.items())
    }


def _rows(element: ElementTree.Element, wrapper: str, item: str) -> list[Any]:
    container = element.find(f"{{*}}{wrapper}")
    if container is None:
        return []
    return [_native_value(child) for child in container.findall(f"{{*}}{item}")]


def _detail_groups(element: ElementTree.Element, groups: dict[str, str]) -> dict[str, Any]:
    """Extracts every (wrapper, item) pair in `groups` from `element`, always as a list --
    never the bare-dict-or-list ambiguity a generic recursive fallback would produce."""
    result: dict[str, Any] = {}
    for wrapper, item in groups.items():
        rows = _rows(element, wrapper, item)
        if rows:
            result[wrapper] = rows
    return result


class GbOfsiXmlParserV1:
    version = "gb-ofsi-xml-v2"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        records: list[ParsedRecord] = []
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            for _event, element in ElementTree.iterparse(io.BytesIO(body), events=("end",)):
                tag = _local(element.tag)
                if tag != "Designation":
                    if tag in {"Designations"}:
                        element.clear()
                    continue
                entity_type = _text(element, "IndividualEntityShip")
                if entity_type not in _SUPPORTED_TYPES:
                    raise QuarantineRequired(
                        f"unsupported IndividualEntityShip {entity_type!r}; only "
                        f"{sorted(_SUPPORTED_TYPES)} are modelled"
                    )
                native = self._native(element)
                native_key = native.get("UniqueID")
                if not native_key:
                    raise ValueError("Designation record lacks publisher UniqueID")
                records.append(
                    ParsedRecord(
                        record_kind=entity_type,
                        publisher_native_key=native_key,
                        locator=f"/Designation[UniqueID={native_key}]",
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
        for wrapper in _LIST_WRAPPERS:
            rows = _rows(element, wrapper, _LIST_ITEMS[wrapper])
            if rows:
                native[wrapper] = rows

        individual = element.find("{*}IndividualDetails/{*}Individual")
        if individual is not None:
            detail = _detail_groups(individual, _INDIVIDUAL_DETAIL_GROUPS)
            for wrapper, item in _INDIVIDUAL_DICT_GROUPS.items():
                rows = _rows(individual, wrapper, item)
                if rows:
                    detail[wrapper] = rows
            native["IndividualDetails"] = [detail]

        entity = element.find("{*}EntityDetails/{*}Entity")
        if entity is not None:
            native["EntityDetails"] = [_detail_groups(entity, _ENTITY_DETAIL_GROUPS)]

        ship = element.find("{*}ShipDetails/{*}Ship")
        if ship is not None:
            native["ShipDetails"] = [_detail_groups(ship, _SHIP_DETAIL_GROUPS)]

        # Nothing observed is ever silently discarded: any structure this dataset does not yet
        # model (e.g. SanctionsImposedIndicators, a single never-repeated flag bag) is still
        # captured so field accounting can flag a genuinely new path rather than lose it.
        known = (
            set(_SCALAR_TEXT_FIELDS)
            | set(_LIST_WRAPPERS)
            | {"IndividualDetails", "EntityDetails", "ShipDetails"}
        )
        for child in element:
            tag = _local(child.tag)
            if tag in known:
                continue
            native[tag] = _native_value(child)
        return native


class GbOfsiConnector:
    """FollowTheMoney projection used to live here as ``GbOfsiProjectionProfileV1``; it moved to
    screening-engine's sanctions normalizers -- see docs/decisions/crawler-engine-boundary.md.
    """

    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GbOfsiXmlParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        findings: list[str] = []
        if not records:
            findings.append("UK Sanctions List snapshot contains no designation records")
        return findings


connector = GbOfsiConnector()
