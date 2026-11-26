"""CSV, Excel and JSON files into native records, driven by a source's `extract` settings.

A row's native record is every non-empty cell under its publisher column name; a JSON record is
the publisher's object unchanged. A repeated column name keeps every value (a list), never only
the last, so nothing the publisher sent is lost.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator
from datetime import date, datetime, time
from typing import Any

from ..errors import QuarantineRequired
from .settings import Extract


def _cell(value: Any) -> Any:
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, str):
        return value.strip()
    return value


def _row_record(header: list[str], row: list[Any]) -> dict[str, Any]:
    if len(row) > len(header) and any(_cell(value) not in ("", None) for value in row[len(header):]):
        raise QuarantineRequired("a row has more filled cells than the header has columns")
    record: dict[str, Any] = {}
    for name, raw in zip(header, row, strict=False):
        value = _cell(raw)
        if value in ("", None):
            continue
        if name in record:
            existing = record[name]
            record[name] = [*existing, value] if isinstance(existing, list) else [existing, value]
        else:
            record[name] = value
    return record


def _header(row: list[Any]) -> list[str]:
    header = [str(_cell(value) or "") for value in row]
    if not any(header):
        raise QuarantineRequired("the configured header row is empty")
    blank = [index + 1 for index, name in enumerate(header) if not name]
    if blank:
        # Unnamed columns keep their position so their values are not lost.
        header = [name or f"column_{index + 1}" for index, name in enumerate(header)]
    return header


def _rows_from_table(rows: Iterator[list[Any]], header_row: int) -> Iterator[tuple[int, dict[str, Any]]]:
    header: list[str] | None = None
    for number, row in enumerate(rows, start=1):
        if number < header_row:
            continue
        if number == header_row:
            header = _header(row)
            continue
        assert header is not None
        record = _row_record(header, row)
        if record:
            yield number, record
    if header is None:
        raise QuarantineRequired("the file ends before the configured header row")


def iter_csv(body: bytes, extract: Extract) -> Iterator[tuple[int, dict[str, Any]]]:
    try:
        text = body.decode(extract.encoding)
    except UnicodeDecodeError as exc:
        raise QuarantineRequired(f"CSV is not valid {extract.encoding}: {exc.reason}") from exc
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=extract.delimiter)
    yield from _rows_from_table((list(row) for row in reader), extract.header_row)


def iter_xlsx(body: bytes, extract: Extract) -> Iterator[tuple[int, dict[str, Any]]]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(body), read_only=True, data_only=True)
    try:
        if extract.sheet is not None:
            if extract.sheet not in workbook.sheetnames:
                raise QuarantineRequired(
                    f"sheet {extract.sheet!r} not found; the workbook has {workbook.sheetnames}"
                )
            sheet: Any = workbook[extract.sheet]
        else:
            sheet = workbook.worksheets[0]
        if not hasattr(sheet, "iter_rows"):
            raise QuarantineRequired(f"sheet {sheet.title!r} is a chart, not a table")
        rows = (list(row) for row in sheet.iter_rows(values_only=True))
        yield from _rows_from_table(rows, extract.header_row)
    finally:
        workbook.close()


def iter_pdf(body: bytes, extract: Extract) -> Iterator[tuple[int, dict[str, Any]]]:
    """Rows of the tables in a PDF list. The header is row `header_row` of the first table; a
    page that repeats the header (most multi-page lists do) does not turn it into a record. Each
    record also keeps the page it came from, so it can be found in the original document."""
    import pdfplumber

    header: list[str] | None = None
    number = 0
    try:
        document = pdfplumber.open(io.BytesIO(body))
    except Exception as exc:  # pdfminer raises several unrelated types for a broken file
        raise QuarantineRequired(f"artifact is not a readable PDF: {exc}") from exc
    with document:
        for page_number, page in enumerate(document.pages, start=1):
            for table in page.extract_tables():
                rows = [[cell if cell is not None else "" for cell in row] for row in table]
                if header is None:
                    if len(rows) < extract.header_row:
                        continue
                    header = _header(rows[extract.header_row - 1])
                    rows = rows[extract.header_row:]
                for row in rows:
                    if [str(_cell(c) or "") for c in row] == header:
                        continue
                    record = _row_record(header, row)
                    if record:
                        number += 1
                        record["pdf_page"] = page_number
                        yield number, record
    if header is None:
        raise QuarantineRequired("the PDF contains no table with the configured header row")


def _at_path(document: Any, path: str) -> Any:
    value = document
    for part in [part for part in path.split(".") if part]:
        if not isinstance(value, dict) or part not in value:
            raise QuarantineRequired(f"JSON path {path!r} not found (missing {part!r})")
        value = value[part]
    return value


def iter_json(body: bytes, extract: Extract) -> Iterator[tuple[int, dict[str, Any]]]:
    try:
        document = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise QuarantineRequired(f"artifact is not valid JSON: {exc}") from exc
    items = _at_path(document, extract.records_path)
    if not isinstance(items, list):
        raise QuarantineRequired(f"JSON path {extract.records_path!r} is not a list of records")
    for number, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise QuarantineRequired(f"JSON record {number} is not an object")
        yield number, item


def field_value(record: dict[str, Any], name: str) -> Any:
    """A field by name, or by dotted path into nested JSON objects."""
    if name in record:
        return record[name]
    value: Any = record
    for part in name.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value
