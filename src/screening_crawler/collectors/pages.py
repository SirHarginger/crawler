"""The `page_index`, `page_table` and `api` collectors: sources that need several requests,
where what to fetch next comes from what was just fetched.

Each does its whole acquisition inside one run (`run.py` calls `acquire(fetch, work=...)`),
through the same gated transport as every other source, so the traffic rules still hold. No
collector depends on a previous release to decide what to fetch: that dependence is what kept
`gh_gna_news` stuck for six days, re-fetching articles that had left the front page.

- `page_index`: index page(s) -> the item links on them -> each item not yet collected. Every
  link is kept as a reference record; each new item becomes a full record. An item that has
  gone (404/410) is skipped and noted; it never fails the run. Items are remembered only once the
  release holding them is published (`after_publish`), in `<work>/collected/<source>.json`.
- `page_table`: one record per table row (or repeated block), following "next page" links.
- `api`: JSON pages until the API says there are no more (empty page, short page, total reached,
  or no next cursor), each page kept as an artifact and read like a JSON file.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from lxml import etree

from ..acquisition import FetchRequest, FetchResponse
from ..errors import (
    FetchError,
    HostPaused,
    NameNotResolved,
    QuarantineRequired,
    RobotsDisallowed,
    RobotsUnreachable,
)
from ..mediaparse import iso8601_to_utc_iso, rfc822_to_utc_iso, strip_tags
from ..model import Snapshot
from ..source import ParsedRecord
from ..storage import BlobStore
from .file_collector import _key, _kind
from .html_fields import canonical_url, element_text, extract_fields, parse_page, select
from .settings import CollectorSettings
from .table_records import _at_path, field_value

Fetch = Callable[[FetchRequest], FetchResponse]
_LEDGER_LIMIT = 20_000
# Refusals that concern the whole website stop the run; a missing item does not.
_STOP_RUN = (HostPaused, RobotsDisallowed, RobotsUnreachable, NameNotResolved)


@dataclass
class Acquisition:
    responses: list[FetchResponse] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def _fetch(fetch: Fetch, url: str, headers: Mapping[str, str] | None = None) -> FetchResponse:
    return fetch(FetchRequest(url=url, headers=dict(headers or {})))


def _join(base: str, href: str) -> str:
    return urljoin(base, href)


def _next_link(body: bytes, url: str, selector: str | None) -> str | None:
    """The absolute address of the configured "next page" link, if the page has one."""
    if not selector:
        return None
    for element in select(parse_page(body, url), selector):
        href = element.get("href")
        if href:
            absolute = canonical_url(_join(url, href))
            if absolute.startswith(("https://", "http://")):
                return absolute
    return None


class Ledger:
    """Item keys already published, so an old item is never fetched again."""

    def __init__(self, work: Path, source_key: str) -> None:
        self.path = work / "collected" / f"{source_key}.json"

    def load(self) -> list[str]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return [str(key) for key in data.get("keys", [])]

    def add(self, keys: list[str]) -> None:
        known = self.load()
        seen = set(known)
        for key in keys:
            if key not in seen:
                seen.add(key)
                known.append(key)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"keys": known[-_LEDGER_LIMIT:]}, indent=0), encoding="utf-8")
        temporary.replace(self.path)


# --- page_index ---------------------------------------------------------------------------------


class UrlRules:
    """How an item address is written down, so the same item always has the same key:
    lowercase scheme and host, no fragment; optionally no query, a host alias (www.example.com
    -> example.com) and a trailing-slash rule."""

    def __init__(self, raw: Mapping[str, Any]) -> None:
        rules = raw.get("url_rules") or {}
        self.keep_query = bool(rules.get("keep_query", raw.get("keep_query", False)))
        self.trailing_slash = str(rules.get("trailing_slash", "keep"))
        self.host_aliases = {str(k).lower(): str(v).lower() for k, v in (rules.get("host_aliases") or {}).items()}

    def __call__(self, url: str) -> str:
        parts = urlsplit(canonical_url(url, keep_query=self.keep_query))
        host = self.host_aliases.get(parts.netloc, parts.netloc)
        path = parts.path
        if self.trailing_slash == "strip" and len(path) > 1:
            path = path.rstrip("/")
        elif self.trailing_slash == "add" and not path.endswith("/"):
            path += "/"
        return urlunsplit((parts.scheme, host, path, parts.query, ""))


def _feed_root(body: bytes, url: str) -> Any:
    if b"<!DOCTYPE" in body[:2048].upper():
        raise QuarantineRequired(f"feed {url} declares a DOCTYPE; refused")
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, recover=False)
    try:
        return etree.fromstring(body, parser)
    except etree.XMLSyntaxError as exc:
        raise QuarantineRequired(f"feed {url} is not well-formed XML: {exc}") from exc


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _feed_entries(body: bytes, url: str) -> list[tuple[str, dict[str, Any]]]:
    """(link, entry) for every RSS <item> or Atom <entry>: title, published (UTC), categories,
    author, image, description -- whatever the feed carries."""
    root = _feed_root(body, url)
    found: list[tuple[str, dict[str, Any]]] = []
    for node in root.iter():
        name = _local(node.tag)
        if name not in {"item", "entry"}:
            continue
        entry: dict[str, Any] = {}
        link = ""
        categories: list[str] = []
        for child in node:
            child_name = _local(child.tag)
            text = " ".join((child.text or "").split())
            if child_name == "link":
                link = link or (child.get("href") if child.get("rel") in (None, "alternate") and child.get("href") else text)
            elif child_name == "title" and text:
                entry["title"] = strip_tags(text)
            elif child_name in {"pubDate", "published", "updated", "date"} and text and "published" not in entry:
                published = rfc822_to_utc_iso(text) or iso8601_to_utc_iso(text)
                if published:
                    entry["published"] = published
            elif child_name == "category":
                value = child.get("term") or text
                if value:
                    categories.append(strip_tags(value))
            elif child_name in {"creator", "author"}:
                name_node = next((c for c in child if _local(c.tag) == "name"), None)
                value = " ".join(((name_node.text if name_node is not None else child.text) or "").split())
                if value and "author" not in entry:
                    entry["author"] = value
            elif child_name in {"content", "thumbnail", "enclosure"} and child.get("url") and "image" not in entry:
                if child_name != "enclosure" or str(child.get("type", "")).startswith("image/"):
                    entry["image"] = child.get("url")
            elif child_name in {"description", "summary"} and text:
                entry["description"] = strip_tags(text)
        if categories:
            entry["categories"] = categories
        if link:
            found.append((_join(url, link.strip()), entry))
    return found


class PageIndexParser:
    def __init__(self, settings: CollectorSettings, version: str, base_url: str) -> None:
        self.acquire_settings = settings.acquire_raw
        self.extract = settings.extract_raw
        self.version = version
        self.normalize = UrlRules(self.acquire_settings)
        self.index_urls = [canonical_url(u) for u in (self.acquire_settings.get("index_urls") or [base_url])]
        self.item_pattern = re.compile(str(self.acquire_settings["item_url_pattern"]))
        self.index_format = str(self.acquire_settings.get("index_format", "html"))

    def item_url(self, href: str, base: str) -> str | None:
        absolute = self.normalize(_join(base, href))
        return absolute if self.item_pattern.match(absolute) else None

    def entries(self, body: bytes, url: str) -> list[tuple[str, dict[str, Any]]]:
        """(item address, index entry) in index order, each item once."""
        if self.index_format in {"rss", "atom"}:
            raw = _feed_entries(body, url)
        else:
            raw = [
                (href, {"title": element_text(element)} if element_text(element) else {})
                for element in select(parse_page(body, url), str(self.acquire_settings["item_links"]))
                if (href := element.get("href"))
            ]
        found: list[tuple[str, dict[str, Any]]] = []
        seen: set[str] = set()
        for href, entry in raw:
            item = self.item_url(href, url)
            if item and item not in seen:
                seen.add(item)
                found.append((item, entry))
        return found

    def is_index(self, url: str) -> bool:
        return canonical_url(url) in self.index_urls or self.item_url(url, url) is None

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        ref_kind = str(self.extract.get("ref_kind", "ItemRef"))
        item_kind = str(self.extract["item_kind"])
        names = {"url": "url", "title": "title", "rank": "rank", **(self.extract.get("ref_fields") or {})}
        required = list(self.extract.get("required") or [])
        bodies = []
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            bodies.append((artifact, body))
        refs: list[ParsedRecord] = []
        index_entries: dict[str, dict[str, Any]] = {}
        for artifact, body in bodies:
            if not self.is_index(artifact.request_url):
                continue
            for url, entry in self.entries(body, artifact.request_url):
                if url in index_entries:
                    continue
                rank = len(index_entries)
                index_entries[url] = {**entry, "rank": rank}
                native: dict[str, Any] = {names["url"]: url, names["rank"]: rank}
                for name, value in entry.items():
                    if name in names:
                        native[names[name]] = value
                refs.append(ParsedRecord(ref_kind, url, f"index link -> {url}", native, (artifact.id,)))
        items: list[ParsedRecord] = []
        for artifact, body in bodies:
            if self.is_index(artifact.request_url):
                continue
            requested = self.normalize(artifact.request_url)
            native = extract_fields(
                parse_page(body, artifact.request_url), self.extract["fields"],
                base_url=artifact.request_url, use_jsonld=bool(self.extract.get("jsonld", True)),
                index_entry=index_entries.get(requested, {}), normalize_url=self.normalize,
            )
            if any(name not in native for name in required):
                continue  # a page that is not a complete item (an error page, a gallery)
            key = str(native.get(str(self.extract["key_field"])) or requested)
            item_rank = index_entries.get(key, index_entries.get(requested, {})).get("rank")
            if item_rank is not None:
                native.setdefault(names["rank"], item_rank)
            valid_from = native.get(str(self.extract.get("valid_from_field", "")))
            items.append(
                ParsedRecord(
                    item_kind, key, f"item page {key}", native, (artifact.id,),
                    asserted_valid_from=valid_from if isinstance(valid_from, str) else None,
                    precision="exact" if isinstance(valid_from, str) else "unknown",
                )
            )
        item_keys = {record.publisher_native_key for record in items}
        return [ref for ref in refs if ref.publisher_native_key not in item_keys] + items

    def acquire(self, fetch: Fetch, ledger: Ledger) -> Acquisition:
        result = Acquisition()
        links: list[str] = []
        known_links: set[str] = set()
        max_pages = int(self.acquire_settings.get("max_index_pages", 1))
        for start in self.index_urls:
            url: str | None = start
            pages = 0
            while url and pages < max_pages:
                response = _fetch(fetch, url)
                result.responses.append(response)
                pages += 1
                for item, _ in self.entries(response.body, url):
                    if item not in known_links:
                        known_links.add(item)
                        links.append(item)
                next_page = self.acquire_settings.get("next_page")
                url = _next_link(response.body, url, next_page) if self.index_format == "html" else None
        collected = set(ledger.load())
        targets = [url for url in links if url not in collected]
        for url in targets[: int(self.acquire_settings.get("max_new_items_per_run", 20))]:
            try:
                result.responses.append(_fetch(fetch, url))
            except _STOP_RUN:
                raise
            except FetchError:
                result.skipped.append(url)  # gone or failing item: noted, never fatal
        return result


# --- page_table ---------------------------------------------------------------------------------

_BLOCKS = frozenset({"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr"})


def _cell_text(cell: Any) -> str:
    """A cell's text with one line per paragraph or line break, so a name and its aliases, or
    each dated entry in a list of renewals, stay apart."""
    copy = deepcopy(cell)
    for element in copy.iter():
        if isinstance(element.tag, str) and element.tag in _BLOCKS:
            element.tail = "\n" + (element.tail or "")
    lines = (" ".join(line.split()) for line in str(copy.text_content()).split("\n"))
    return "\n".join(line for line in lines if line)



class PageTableParser:
    def __init__(self, settings: CollectorSettings, version: str) -> None:
        self.settings = settings
        self.extract = settings.extract_raw
        self.version = version
        self._headings: set[Any] = set()

    def _header(self, root: Any, row: Any) -> list[str]:
        selector = self.extract.get("header_cells")
        table = row.getparent()
        while table is not None and table.tag != "table":
            table = table.getparent()
        scope = table if table is not None else root
        cells = select(scope, str(selector)) if selector else select(scope, "thead th") or select(scope, "tr th")
        return [element_text(cell) or f"column_{index + 1}" for index, cell in enumerate(cells)]

    def _heading(self, root: Any, row: Any) -> str | None:
        """The nearest heading above the row's table, in page order."""
        selector = self.extract.get("table_heading")
        if not selector:
            return None
        table = next((a for a in row.iterancestors() if a.tag == "table"), row)
        heading = None
        for element in root.iter():
            if element is table:
                break
            if element in self._headings:
                heading = element
        return element_text(heading) if heading is not None else None

    def records(self, body: bytes, url: str) -> Iterator[tuple[int, dict[str, Any]]]:
        root = parse_page(body, url)
        fields = self.extract.get("fields")
        heading_selector = self.extract.get("table_heading")
        self._headings = set(select(root, str(heading_selector))) if heading_selector else set()
        for number, row in enumerate(select(root, str(self.extract["rows"])), start=1):
            if fields:
                record = extract_fields(row, fields, base_url=url, use_jsonld=False)
            else:
                cells = [c for c in row if isinstance(c.tag, str) and c.tag in {"td", "th"}]
                if not cells or all(c.tag == "th" for c in cells):
                    continue  # the header row itself
                header = self._header(root, row)
                record = {}
                for index, cell in enumerate(cells):
                    name = header[index] if index < len(header) else f"column_{index + 1}"
                    text = _cell_text(cell)
                    if text:
                        record[name] = text
                    links = [_join(url, a.get("href")) for a in select(cell, "a[href]")]
                    if links:
                        record[f"{name} link"] = links[0] if len(links) == 1 else links
            if record and (heading := self._heading(root, row)):
                record["table heading"] = heading
            if record:
                yield number, record

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        extract = self.settings.extract
        parsed: list[ParsedRecord] = []
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            for number, record in self.records(body, artifact.request_url):
                where = f"{artifact.request_url} row {number}"
                key = _key(record, extract, where)
                kind = _kind(record, extract.kind, "row", where)
                parsed.append(ParsedRecord(kind, key, f"{artifact.request_url}#row{number}", record, (artifact.id,)))
        return parsed

    def acquire(self, fetch: Fetch, base_url: str) -> Acquisition:
        result = Acquisition()
        raw = self.settings.acquire_raw
        for start in raw.get("index_urls") or [base_url]:
            url: str | None = start
            pages = 0
            seen: set[str] = set()
            while url and url not in seen and pages < int(raw.get("max_pages", 50)):
                seen.add(url)
                response = _fetch(fetch, url)
                result.responses.append(response)
                pages += 1
                url = _next_link(response.body, url, raw.get("next_page"))
        return result


# --- api ----------------------------------------------------------------------------------------


def _with_query(url: str, values: Mapping[str, Any]) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update({k: str(v) for k, v in values.items()})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


class ApiCollector:
    def __init__(self, settings: CollectorSettings) -> None:
        self.settings = settings

    def acquire(self, fetch: Fetch, base_url: str) -> Acquisition:
        raw = self.settings.acquire_raw
        paging = raw.get("pagination") or {"style": "none"}
        style = paging["style"]
        size = paging.get("size")
        result = Acquisition()
        position: Any = paging.get("start", 1 if style == "page" else 0)
        cursor: str | None = None
        records_seen = 0
        for _ in range(int(paging.get("max_pages", 200))):
            query: dict[str, Any] = dict(raw.get("query") or {})
            if size and paging.get("size_param"):
                query[paging["size_param"]] = size
            if style in {"page", "offset"}:
                query[paging["param"]] = position
            elif style == "cursor" and cursor:
                query[paging["param"]] = cursor
            response = _fetch(fetch, _with_query(base_url, query), raw.get("headers"))
            result.responses.append(response)
            if style == "none":
                break
            try:
                document = json.loads(response.body)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise QuarantineRequired(f"API page is not JSON: {exc}") from exc
            items = _at_path(document, self.settings.extract.records_path)
            count = len(items) if isinstance(items, list) else 0
            records_seen += count
            total = field_value(document, paging["total_path"]) if paging.get("total_path") else None
            if count == 0 or (size and count < size) or (isinstance(total, int) and records_seen >= total):
                break
            if style == "page":
                position += 1
            elif style == "offset":
                position += count
            else:
                cursor = field_value(document, paging["cursor_path"])
                if not cursor:
                    break
        else:
            raise QuarantineRequired(
                f"API still had more pages after max_pages={paging.get('max_pages', 200)}; "
                "a partial list is never published"
            )
        return result
