"""The `acquire` and `extract` sections of a source's metadata.yml, checked and typed.

docs/decisions/collectors-from-configuration.md: a source is a settings file read by a reusable
collector. Every setting is checked against `settings.schema.json` when the source loads, so a
typo is rejected before any network request and can only ever affect its own source.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

SCHEMA_PATH = Path(__file__).with_name("settings.schema.json")


class InvalidSettings(ValueError):
    """A source's collector settings do not satisfy the schema."""


@cache
def _validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


@dataclass(frozen=True, slots=True)
class Kind:
    """How a record's `record_type` is decided: the record element's own name (`from_tag`), a
    field's value checked against an allowed set, or one fixed value for every record."""

    from_tag: bool = False
    field: str | None = None
    allowed: frozenset[str] = frozenset()
    value: str | None = None


@dataclass(frozen=True, slots=True)
class Section:
    path: str
    shape: Shape


@dataclass(frozen=True, slots=True)
class Shape:
    """How one XML element becomes a native record. Every child no rule names is still kept, as
    found, so field accounting sees it; the rules only make repeated structures consistent."""

    attributes: bool = False
    keep_empty_items: bool = False
    text: tuple[str, ...] = ()
    repeated: tuple[str, ...] = ()
    lists: Mapping[str, str] = field(default_factory=dict)
    sections: Mapping[str, Section] = field(default_factory=dict)
    copy: Mapping[str, tuple[str, str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Acquire:
    collector: str
    compression: str = "none"
    member: str | None = None
    max_uncompressed_bytes: int = 512 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Extract:
    format: str
    key: tuple[str, ...]
    kind: Kind
    key_separator: str = "/"
    locator: str | None = None
    empty_message: str | None = None
    # xml
    records: tuple[str, ...] = ()
    structure: Mapping[str, frozenset[str]] = field(default_factory=dict)
    shape: Shape = field(default_factory=Shape)
    # csv / xlsx
    encoding: str = "utf-8-sig"
    delimiter: str = ","
    sheet: str | None = None
    header_row: int = 1
    # json
    records_path: str = ""


@dataclass(frozen=True, slots=True)
class CollectorSettings:
    acquire: Acquire
    extract: Extract
    # The sections exactly as written: the page and API collectors read their own options
    # from these (already schema-checked).
    acquire_raw: Mapping[str, Any] = field(default_factory=dict)
    extract_raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        """True when a reusable collector reads this source (no crawler.py needed)."""
        return self.acquire.collector != "custom"


def _shape(raw: Mapping[str, Any] | None) -> Shape:
    raw = raw or {}
    copy: dict[str, tuple[str, str]] = {}
    for name, reference in (raw.get("copy") or {}).items():
        child, attribute = reference.split("@", 1)
        copy[name] = (child, attribute)
    return Shape(
        attributes=bool(raw.get("attributes", False)),
        keep_empty_items=bool(raw.get("keep_empty_items", False)),
        text=tuple(raw.get("text") or ()),
        repeated=tuple(raw.get("repeated") or ()),
        lists=dict(raw.get("lists") or {}),
        sections={
            name: Section(path=section["path"], shape=_shape(section.get("shape")))
            for name, section in (raw.get("sections") or {}).items()
        },
        copy=copy,
    )


def _kind(raw: Mapping[str, Any]) -> Kind:
    if raw.get("from_tag"):
        return Kind(from_tag=True)
    if "value" in raw:
        return Kind(value=str(raw["value"]))
    return Kind(field=str(raw["field"]), allowed=frozenset(raw["allowed"]))


def parse_settings(acquire: Mapping[str, Any], extract: Mapping[str, Any]) -> CollectorSettings:
    document = {"acquire": dict(acquire), "extract": dict(extract)}
    errors = sorted(_validator().iter_errors(document), key=lambda error: list(error.path))
    if errors:
        detail = "; ".join(
            f"{'.'.join(str(part) for part in error.path) or '(root)'}: {error.message}"
            for error in errors[:5]
        )
        raise InvalidSettings(f"collector settings are invalid: {detail}")
    key = extract.get("key", ())
    return CollectorSettings(
        acquire_raw=dict(acquire),
        extract_raw=dict(extract),
        acquire=Acquire(
            collector=str(acquire["collector"]),
            compression=str(acquire.get("compression", "none")),
            member=acquire.get("member"),
            max_uncompressed_bytes=int(acquire.get("max_uncompressed_bytes", 512 * 1024 * 1024)),
        ),
        extract=Extract(
            format=str(extract["format"]),
            key=(key,) if isinstance(key, str) else tuple(key),
            kind=_kind(extract["kind"]) if "kind" in extract else Kind(value=extract.get("item_kind")),
            key_separator=str(extract.get("key_separator", "/")),
            locator=extract.get("locator"),
            empty_message=extract.get("empty_message"),
            records=tuple(extract.get("records") or ())
            if extract["format"] == "xml"
            else (),
            structure={
                container: frozenset(children)
                for container, children in (extract.get("structure") or {}).items()
            },
            shape=_shape(extract.get("shape")),
            encoding=str(extract.get("encoding", "utf-8-sig")),
            delimiter=str(extract.get("delimiter", ",")),
            sheet=extract.get("sheet"),
            header_row=int(extract.get("header_row", 1)),
            records_path=str(extract.get("records", "")) if extract["format"] == "json" else "",
        ),
    )
