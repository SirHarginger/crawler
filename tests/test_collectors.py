"""The configured `file` collector (docs/decisions/collectors-from-configuration.md).

Covers: settings are schema-checked; XML, CSV, Excel and JSON become lossless native records;
repeated structures are always lists; unexpected structure quarantines; and, for every sanctions
source that already has a hand-written parser, the configured collector produces the same
records from the same fixture (the migration rule).
"""

from __future__ import annotations

import gzip
import importlib
import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from openpyxl import Workbook

import datasets
from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.collectors.connector import ConfiguredConnector, build_parser
from screening_crawler.collectors.file_collector import FileParser
from screening_crawler.collectors.parity import compare
from screening_crawler.collectors.settings import InvalidSettings, parse_settings
from screening_crawler.collectors.xml_records import native_value
from screening_crawler.connectors import load_connector
from screening_crawler.errors import QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.pipeline import process_snapshot
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import MemoryBlobStore

FIXED_TIME = datetime(2026, 11, 1, 7, 0, tzinfo=UTC)


def _snapshot(body: bytes, key: str = "test_source"):
    store = MemoryBlobStore()
    artifact = Acquirer(
        store, crawler_version="test", parser_version="test", runtime_version="test"
    ).capture_response(
        source_key=key,
        response=FetchResponse(
            request_url="fixture://test", status=200, headers={}, body=body
        ),
        retrieved_at=FIXED_TIME,
        restriction=DistributionRestriction.PUBLIC,
    )
    assembler = SnapshotAssembler(key, expected_parts=1)
    assembler.add(artifact)
    return store, assembler.finalize(
        CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"fixture": True})
    )


def _parse(body: bytes, extract: dict[str, Any], acquire: dict[str, Any] | None = None) -> list[ParsedRecord]:
    settings = parse_settings(acquire or {"collector": "file"}, extract)
    store, snapshot = _snapshot(body)
    return FileParser(settings, "test-v1").parse(snapshot, store)


# --- settings ----------------------------------------------------------------------------------


def test_settings_reject_an_unknown_key_before_anything_runs() -> None:
    with pytest.raises(InvalidSettings, match="recrods"):
        parse_settings(
            {"collector": "file"},
            {"format": "xml", "recrods": ["x"], "key": "id", "kind": {"from_tag": True}},
        )


def test_settings_reject_an_unknown_collector_and_a_kind_without_allowed_values() -> None:
    with pytest.raises(InvalidSettings):
        parse_settings({"collector": "scrape"}, {"format": "csv", "key": "id", "kind": {"value": "x"}})
    with pytest.raises(InvalidSettings):
        parse_settings({"collector": "file"}, {"format": "csv", "key": "id", "kind": {"field": "type"}})


def test_a_zip_source_must_name_its_member() -> None:
    with pytest.raises(InvalidSettings, match="member"):
        parse_settings(
            {"collector": "file", "compression": "zip"},
            {"format": "csv", "key": "id", "kind": {"value": "row"}},
        )


# --- XML ---------------------------------------------------------------------------------------


def test_an_element_keeps_its_attributes_children_and_text() -> None:
    from xml.etree import ElementTree

    element = ElementTree.fromstring(
        '<alias lang="en" strong="true">Note<regulation number="1"/><regulation number="2"/></alias>'
    )
    assert native_value(element) == {
        "lang": "en",
        "strong": "true",
        "regulation": [{"number": "1"}, {"number": "2"}],
        "#text": "Note",
    }


def test_an_attribute_and_a_child_with_the_same_name_are_both_kept() -> None:
    from xml.etree import ElementTree

    element = ElementTree.fromstring('<x id="attr"><id>child</id></x>')
    assert native_value(element) == {"id": "attr", "@id": "child"}


XML = b"""<?xml version="1.0"?>
<list xmlns="urn:test">
  <entries>
    <entry kind="P">
      <id>7</id>
      <name>A</name><name>B</name>
      <aliases><alias>One</alias><alias>Two</alias></aliases>
      <note>first</note><note>second</note>
      <details><person><dob>1960</dob><extra>kept</extra></person></details>
      <type code="person" classification="P"/>
    </entry>
    <entry kind="E"><id>8</id><aliases><alias>Only</alias></aliases></entry>
  </entries>
</list>"""

XML_EXTRACT: dict[str, Any] = {
    "format": "xml",
    "records": ["entry"],
    "structure": {"list": ["entries"], "entries": ["entry"]},
    "kind": {"field": "kind", "allowed": ["P", "E"]},
    "key": "id",
    "locator": "/entry[id={key}]",
    "shape": {
        "attributes": True,
        "text": ["id", "name"],
        "lists": {"aliases": "alias"},
        "repeated": ["note"],
        "sections": {"details": {"path": "details/person"}},
        "copy": {"typeCode": "type@classification"},
    },
}


def test_xml_records_follow_the_settings_and_keep_everything() -> None:
    first, second = _parse(XML, XML_EXTRACT)
    assert (first.record_kind, first.publisher_native_key, first.locator) == ("P", "7", "/entry[id=7]")
    assert first.native == {
        "kind": "P",
        "id": "7",
        "name": ["A", "B"],
        "aliases": ["One", "Two"],
        "note": ["first", "second"],
        "details": [{"dob": "1960", "extra": "kept"}],
        "typeCode": "P",
        "type": {"classification": "P", "code": "person"},
    }
    # A declared list stays a list with one item, so one field never has two shapes.
    assert second.native["aliases"] == ["Only"]


def test_an_unconfigured_kind_quarantines() -> None:
    with pytest.raises(QuarantineRequired, match="kind"):
        _parse(XML.replace(b'kind="E"', b'kind="X"'), XML_EXTRACT)


def test_unexpected_structure_in_a_container_or_list_quarantines() -> None:
    with pytest.raises(QuarantineRequired, match="unknown structures under <entries>"):
        _parse(XML.replace(b"</entries>", b"<stray/></entries>"), XML_EXTRACT)
    with pytest.raises(QuarantineRequired, match="unexpected <other> inside <aliases>"):
        _parse(XML.replace(b"<alias>Only</alias>", b"<other>x</other>"), XML_EXTRACT)


def test_a_record_without_its_key_fails() -> None:
    with pytest.raises(ValueError, match="key field 'id'"):
        _parse(XML.replace(b"<id>8</id>", b""), XML_EXTRACT)


def test_a_nested_element_sharing_a_record_name_stays_inside_its_record() -> None:
    body = b"<root><item><id>1</id><item><id>inner</id></item></item></root>"
    records = _parse(body, {"format": "xml", "records": ["item"], "key": "id", "kind": {"from_tag": True}})
    assert [r.publisher_native_key for r in records] == ["1"]
    assert records[0].native["item"] == {"id": "inner"}


def test_empty_items_are_kept_only_when_configured() -> None:
    body = b"<root><e><id>1</id><list><i/><i>x</i></list></e></root>"
    base = {"format": "xml", "records": ["e"], "key": "id", "kind": {"from_tag": True}}
    dropped = _parse(body, {**base, "shape": {"text": ["id"], "lists": {"list": "i"}}})
    kept = _parse(body, {**base, "shape": {"text": ["id"], "lists": {"list": "i"}, "keep_empty_items": True}})
    assert dropped[0].native["list"] == ["x"]
    assert kept[0].native["list"] == ["", "x"]


# --- tables and JSON ---------------------------------------------------------------------------


CSV_EXTRACT: dict[str, Any] = {
    "format": "csv",
    "key": ["Country", "Item"],
    "kind": {"value": "designation"},
}


def test_csv_rows_keep_every_filled_cell_and_repeated_columns() -> None:
    body = b"Country,Item,Name,Alias,Alias\nGhana,1,Kofi Mensah,K. Mensah,\nGhana,2,Ama,,\n"
    first, second = _parse(body, CSV_EXTRACT)
    assert first.publisher_native_key == "Ghana/1"
    assert first.record_kind == "designation"
    assert first.native == {"Country": "Ghana", "Item": "1", "Name": "Kofi Mensah", "Alias": "K. Mensah"}
    assert second.native == {"Country": "Ghana", "Item": "2", "Name": "Ama"}
    body = b"Country,Item,Alias,Alias\nGhana,3,One,Two\n"
    assert _parse(body, CSV_EXTRACT)[0].native["Alias"] == ["One", "Two"]


def test_a_row_wider_than_its_header_quarantines() -> None:
    with pytest.raises(QuarantineRequired, match="more filled cells"):
        _parse(b"Country,Item\nGhana,1,surprise\n", CSV_EXTRACT)


def test_excel_lists_are_read_from_the_configured_sheet_and_header_row() -> None:
    workbook = Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Cover"
    listing = workbook.create_sheet("Listing")
    listing.append(["Published 1 November 2026"])
    listing.append(["Country", "Item", "Listed"])
    listing.append(["Ghana", 4, datetime(2026, 1, 2)])
    buffer = io.BytesIO()
    workbook.save(buffer)
    records = _parse(buffer.getvalue(), {**CSV_EXTRACT, "format": "xlsx", "sheet": "Listing", "header_row": 2})
    assert records[0].publisher_native_key == "Ghana/4"
    assert records[0].native == {"Country": "Ghana", "Item": 4, "Listed": "2026-01-02T00:00:00"}


def test_json_records_are_kept_unchanged_and_keyed_by_a_dotted_path() -> None:
    body = b'{"data": {"results": [{"ref": {"id": "A1"}, "names": ["x"], "type": "firm"}]}}'
    records = _parse(
        body,
        {"format": "json", "records": "data.results", "key": "ref.id", "kind": {"field": "type", "allowed": ["firm"]}},
    )
    assert records[0].publisher_native_key == "A1"
    assert records[0].native == {"ref": {"id": "A1"}, "names": ["x"], "type": "firm"}


def test_compressed_files_are_opened_within_their_limits() -> None:
    csv_body = b"Country,Item\nGhana,1\n"
    assert _parse(gzip.compress(csv_body), CSV_EXTRACT, {"collector": "file", "compression": "gzip"})
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("readme.txt", "ignore")
        handle.writestr("list.csv", csv_body)
    zip_acquire = {"collector": "file", "compression": "zip", "member": "list.csv"}
    assert _parse(archive.getvalue(), CSV_EXTRACT, zip_acquire)[0].publisher_native_key == "Ghana/1"
    with pytest.raises(QuarantineRequired, match="not found"):
        _parse(archive.getvalue(), CSV_EXTRACT, {**zip_acquire, "member": "other.csv"})


# --- a source with no crawler.py ---------------------------------------------------------------


def test_a_dataset_with_settings_and_no_crawler_py_runs_through_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    metadata = yaml.safe_load(Path("datasets/un_sc_consolidated/metadata.yml").read_text())
    metadata.update(
        key="test_configured",
        name="Configured test list",
        parser_version="test-configured-v1",
        acquire={"collector": "file"},
        extract=CSV_EXTRACT,
    )
    root = tmp_path / "test_configured"
    root.mkdir()
    (root / "metadata.yml").write_text(yaml.safe_dump(metadata))
    field = {
        "expected_type": "string",
        "cardinality": {"min": 1, "max": 1},
        "required": True,
        "disposition": "retained",
        "reason": "test",
        "coverage": {"min": 1.0, "max": 1.0},
    }
    (root / "fields.yml").write_text(
        yaml.safe_dump({"version": "1", "fields": {"$.Country": field, "$.Item": field}})
    )
    monkeypatch.setattr(datasets, "__path__", [str(tmp_path)])

    connector = load_connector("test_configured")
    assert isinstance(connector, ConfiguredConnector)
    store, snapshot = _snapshot(b"Country,Item\nGhana,1\nGhana,2\n", key="test_configured")
    build = process_snapshot(connector, snapshot, store, observed_at=FIXED_TIME)
    assert [r.record_kind for r in build.source_records] == ["designation", "designation"]
    assert not build.field_coverage.quarantined


# --- the migration rule on every hand-written sanctions parser ---------------------------------


@pytest.mark.parametrize(
    ("key", "identical"),
    [
        ("un_sc_consolidated", True),
        ("gb_ofsi", True),
        ("us_ofac_sdn", True),
        ("us_ofac_consolidated", True),
        # The EU collector keeps nested regulation citations and notes the old parser dropped.
        ("eu_fsf", False),
    ],
)
def test_the_configured_collector_reproduces_each_hand_written_parser(key: str, identical: bool) -> None:
    legacy = importlib.import_module(f"datasets.{key}.crawler").connector
    store, snapshot = _snapshot(Path(f"tests/fixtures/{key}/synthetic.xml").read_bytes(), key=key)
    old = legacy.parser.parse(snapshot, store)
    new = build_parser(legacy.metadata).parse(snapshot, store)
    report = compare(old, new)
    assert report.passes, report.summary()
    assert old
    if identical:
        assert report.identical == len(old), report.summary()


def test_parity_reports_a_lost_value() -> None:
    old = [ParsedRecord("P", "1", "/x", {"name": "A", "aliases": ["B"]}, ())]
    new = [ParsedRecord("P", "1", "/x", {"name": "A", "aliases": []}, ())]
    report = compare(old, new)
    assert not report.passes
    assert report.lost == {"P/1": ["$.aliases: 1 items before, 0 now"]}
