"""The `file` collector: one downloaded XML, CSV, Excel or JSON file into source records.

It stops exactly where a hand-written parser stops (docs/architecture.md): a native payload per
record under the publisher's own field names and key. No mapping, no interpretation.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ..containers import decode_gzip, decode_zip
from ..errors import QuarantineRequired
from ..model import Snapshot
from ..source import ParsedRecord
from ..storage import BlobStore
from .settings import CollectorSettings, Extract, Kind
from .table_records import field_value, iter_csv, iter_json, iter_pdf, iter_xlsx
from .xml_records import iter_record_elements

_MAX_ZIP_PARTS = 1000


def _decoded(body: bytes, settings: CollectorSettings) -> bytes:
    acquire = settings.acquire
    if acquire.compression == "gzip":
        return decode_gzip(body, maximum_uncompressed_bytes=acquire.max_uncompressed_bytes).content
    if acquire.compression == "zip":
        parts = decode_zip(
            body,
            maximum_parts=_MAX_ZIP_PARTS,
            maximum_part_bytes=acquire.max_uncompressed_bytes,
            maximum_total_bytes=acquire.max_uncompressed_bytes,
        )
        for part in parts:
            if part.name == acquire.member:
                return part.content
        raise QuarantineRequired(
            f"zip member {acquire.member!r} not found; the archive holds {[p.name for p in parts]}"
        )
    return body


def _key(record: dict[str, Any], extract: Extract, where: str) -> str:
    values: list[str] = []
    for name in extract.key:
        value = field_value(record, name)
        if isinstance(value, list | dict) or value in (None, ""):
            raise ValueError(f"{where}: key field {name!r} is missing or not a single value")
        values.append(str(value))
    return extract.key_separator.join(values)


def _kind(record: dict[str, Any], kind: Kind, tag: str, where: str) -> str:
    if kind.from_tag:
        return tag
    if kind.value is not None:
        return kind.value
    assert kind.field is not None
    value = field_value(record, kind.field)
    if not isinstance(value, str) or value not in kind.allowed:
        raise QuarantineRequired(
            f"{where}: {kind.field} is {value!r}; only {sorted(kind.allowed)} are configured"
        )
    return value


def _records(body: bytes, extract: Extract) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """(tag or row label, position label, native record) for every record in one file."""
    if extract.format == "xml":
        for tag, record in iter_record_elements(body, extract):
            yield tag, f"<{tag}>", record
        return
    readers = {"csv": iter_csv, "xlsx": iter_xlsx, "json": iter_json, "pdf": iter_pdf}
    label = "row" if extract.format in {"csv", "xlsx", "pdf"} else "item"
    for number, record in readers[extract.format](body, extract):
        yield label, f"{label} {number}", record


class FileParser:
    """`SourceParser` for the `file` collector."""

    def __init__(self, settings: CollectorSettings, version: str) -> None:
        self.settings = settings
        self.version = version

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        extract = self.settings.extract
        parsed: list[ParsedRecord] = []
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            for tag, where, record in _records(_decoded(body, self.settings), extract):
                key = _key(record, extract, where)
                kind = _kind(record, extract.kind, tag, where)
                template = extract.locator or "/{tag}[{key}]"
                parsed.append(
                    ParsedRecord(
                        record_kind=kind,
                        publisher_native_key=key,
                        locator=template.format(tag=tag, kind=kind, key=key),
                        native=record,
                        artifact_ids=(artifact.id,),
                    )
                )
        return parsed
