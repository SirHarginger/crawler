"""A `Connector` built entirely from a source's settings: no `crawler.py`.

`connectors.load_connector` returns one of these for any `datasets/<key>/` whose metadata.yml
names a reusable collector and that has no hand-written `crawler.py`. The `page_index`,
`page_table` and `api` collectors also implement `acquire` (several requests in one run) and
`page_index` implements `after_publish` (remember published items); run.py calls both.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from ..acquisition import FetchRequest
from ..connectors import SourceConfig
from ..errors import FileLinkNotFound
from ..field_inventory import FieldInventory
from ..model import Snapshot, SourceRecord
from ..source import SourceParser
from ..storage import BlobStore
from .file_collector import FileParser
from .html_fields import parse_page, select
from .pages import Acquisition, ApiCollector, Fetch, Ledger, PageIndexParser, PageTableParser
from .settings import CollectorSettings


def _settings(metadata: SourceConfig) -> CollectorSettings:
    settings = metadata.collector
    if settings is None or not settings.configured:
        raise ValueError(f"{metadata.key}: metadata.yml names no reusable collector")
    return settings


def build_parser(metadata: SourceConfig) -> SourceParser:
    """The parser a configured source uses (also used to compare against a crawler.py)."""
    settings = _settings(metadata)
    collector = settings.acquire.collector
    if collector in {"file", "api"}:
        return FileParser(settings, metadata.parser_version)
    if collector == "page_index":
        return PageIndexParser(settings, metadata.parser_version, metadata.base_url or "")
    if collector == "page_table":
        return PageTableParser(settings, metadata.parser_version)
    raise ValueError(f"{metadata.key}: unknown collector {collector!r}")


class ConfiguredConnector:
    def __init__(self, root: Path) -> None:
        self.metadata = SourceConfig.from_path(root / "metadata.yml")
        self.metadata.validate()
        self.parser: Any = build_parser(self.metadata)
        self.inventory = FieldInventory.from_path(root / "fields.yml")

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        if records:
            return []
        message = _settings(self.metadata).extract.empty_message
        return [message or f"{self.metadata.name} snapshot contains no records"]


class PageIndexConnector(ConfiguredConnector):
    def acquire(self, fetch: Fetch, *, work: Path) -> Acquisition:
        self._fetched_items = 0
        result: Acquisition = self.parser.acquire(fetch, Ledger(work, self.metadata.key))
        self._fetched_items = sum(1 for r in result.responses if not self.parser.is_index(r.request_url))
        return result

    def after_publish(self, records: list[SourceRecord], *, work: Path) -> None:
        item_kind = str(_settings(self.metadata).extract_raw["item_kind"])
        Ledger(work, self.metadata.key).add(
            [r.publisher_native_key for r in records if r.record_kind == item_kind]
        )

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        findings = super().validate_source(snapshot, records, store)
        item_kind = str(_settings(self.metadata).extract_raw["item_kind"])
        if getattr(self, "_fetched_items", 0) and not any(r.record_kind == item_kind for r in records):
            findings.append(
                f"{self.metadata.key} fetched {self._fetched_items} item pages but none had the "
                "required fields; the page layout may have changed"
            )
        return findings


class PageTableConnector(ConfiguredConnector):
    def acquire(self, fetch: Fetch, *, work: Path) -> Acquisition:
        del work
        result: Acquisition = self.parser.acquire(fetch, self.metadata.base_url or "")
        return result


class ApiConnector(ConfiguredConnector):
    def acquire(self, fetch: Fetch, *, work: Path) -> Acquisition:
        del work
        return ApiCollector(_settings(self.metadata)).acquire(fetch, self.metadata.base_url or "")


class FileLinkConnector(ConfiguredConnector):
    """A file the publisher republishes under a new name each update: `base_url` is the page
    that links to it, `acquire.file_link` says which link. Only the file becomes an artifact."""

    def acquire(self, fetch: Fetch, *, work: Path) -> Acquisition:
        del work
        spec = _settings(self.metadata).acquire_raw["file_link"]
        page_url = self.metadata.base_url or ""
        page = fetch(FetchRequest(url=page_url, headers={}))
        root = parse_page(page.body, page_url)
        pattern = re.compile(spec["pattern"])
        anchors = select(root, spec.get("css", "a[href]"))
        links = [urljoin(page_url, str(a.get("href", "")).strip()) for a in anchors]
        matching = [link for link in dict.fromkeys(links) if pattern.search(link)]
        pick = spec.get("pick", "only")
        if not matching or (pick == "only" and len(matching) > 1):
            expected = "exactly one" if pick == "only" else "at least one"
            raise FileLinkNotFound(
                f"{self.metadata.key}: {len(matching)} links on {page_url} match "
                f"{spec['pattern']!r}; expected {expected}"
            )
        target = matching[-1] if pick == "last" else matching[0]
        return Acquisition(responses=[fetch(FetchRequest(url=target, headers={}))])


def connector_for(root: Path) -> ConfiguredConnector:
    metadata = SourceConfig.from_path(root / "metadata.yml")
    collector = _settings(metadata).acquire.collector
    if collector == "file" and "file_link" in _settings(metadata).acquire_raw:
        return FileLinkConnector(root)
    kinds: dict[str, type[ConfiguredConnector]] = {
        "file": ConfiguredConnector,
        "page_index": PageIndexConnector,
        "page_table": PageTableConnector,
        "api": ApiConnector,
    }
    return kinds[collector](root)
