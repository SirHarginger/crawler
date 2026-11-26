"""Turn the reference source list (an Excel workbook) into the survey's leads file.

    pdfdetach -saveall -o <dir> <reference list>.pdf
    .venv/bin/python tools/extract_leads.py <dir>/<workbook>.xlsx --out <private dir>/leads.csv

Every web address written in a row (the list has no address column; addresses sit in the
descriptions) becomes one lead: `lead_id, list_category, country, name, url`. The list is
confidential: write the leads file outside every repository (docs/decisions/
collectors-from-configuration.md, "Endpoint survey"). A lead is an address to check, never a
confirmed endpoint.
"""

from __future__ import annotations

import argparse
import csv
import re
from collections.abc import Iterator
from pathlib import Path

import openpyxl

_URL = re.compile(r"(?:https?://|www\.)[^\s<>\"'(){}\[\]|\\^`]+", re.IGNORECASE)
_TRAILING = ".,;:!?*'\""
# Sheet name -> category; the notices sheet carries no sources.
_SHEETS = {
    "Sanctions Sources": "sanctions",
    "Enforcement Sources": "enforcement",
    "Associated Entity Source": "associated_entity",
}


def urls_in(text: str) -> list[str]:
    """Distinct addresses in a cell, in order, with a scheme."""
    found: list[str] = []
    for match in _URL.findall(text):
        url = match.rstrip(_TRAILING)
        if url.lower().startswith("www."):
            url = "https://" + url
        if url not in found:
            found.append(url)
    return found


def leads(workbook: Path) -> Iterator[dict[str, str]]:
    book = openpyxl.load_workbook(workbook, read_only=True)
    for sheet in book.worksheets:
        category = _SHEETS.get(sheet.title)
        if category is None:
            continue
        rows = sheet.iter_rows(values_only=True)
        header = [str(cell or "").strip() for cell in next(rows)]
        for number, row in enumerate(rows, start=2):
            cells = dict(zip(header, row, strict=False))
            text = " ".join(str(cell) for cell in row if cell is not None)
            for index, url in enumerate(urls_in(text), start=1):
                yield {
                    "lead_id": f"{category}-{number}-{index}",
                    "list_category": category,
                    "country": str(cells.get("Country or Region") or "").strip(),
                    "name": " ".join(str(cells.get("Name") or "").split()),
                    "url": url,
                }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    rows = list(leads(args.workbook))
    with args.out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=["lead_id", "list_category", "country", "name", "url"])
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} leads written to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
