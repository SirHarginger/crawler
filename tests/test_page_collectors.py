"""The page_index, page_table and api collectors, the HTML field reader, and PDF lists
(docs/decisions/collectors-from-configuration.md). Synthetic pages on a loopback server or in
memory; nothing here reaches a real website."""

from __future__ import annotations

import json
import threading
import zlib
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

import datasets
from screening_crawler.acquisition import Acquirer, FetchRequest, FetchResponse, SnapshotAssembler
from screening_crawler.collectors.html_fields import extract_fields, parse_page
from screening_crawler.collectors.pages import ApiCollector, Ledger, PageIndexParser, UrlRules
from screening_crawler.collectors.settings import parse_settings
from screening_crawler.connectors import load_connector
from screening_crawler.errors import FetchError, HostPaused, QuarantineRequired
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.run import CrawlRunStore, run_source
from screening_crawler.storage import MemoryBlobStore

FIXED = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]

# --- the HTML field reader ----------------------------------------------------------------------

ARTICLE = b"""<html><head>
<link rel="canonical" href="HTTPS://News.Example.gov/2026/11/budget-passed/#top">
<meta property="og:image" content="/img/lead.jpg">
<meta property="article:published_time" content="2026-11-01T09:30:00+01:00">
<script type="application/ld+json">{"@graph": [{"@type": "WebPage"},
  {"@type": "NewsArticle", "headline": "Budget passed", "articleSection": ["Politics", "Economy"],
   "author": [{"name": "Ama Owusu"}, {"name": "Newsroom"}]}]}</script>
<script>self.__next_f.push([1,"1:T10,<p>Streamed!</p>"])</script>
</head><body>
<h1>  Budget   passed  </h1>
<div class="entry-content"><p>First paragraph of the budget story.</p><div class="share">Share on X</div>
<p>Second paragraph.</p><p>Read also: something else</p></div>
</body></html>"""


def _fields(fields: dict[str, Any], *, index: dict[str, Any] | None = None) -> dict[str, Any]:
    url = "https://news.example.gov/2026/11/budget-passed/"
    return extract_fields(parse_page(ARTICLE, url), fields, base_url=url, index_entry=index or {})


def test_fields_come_from_css_attributes_json_ld_the_index_and_fixed_values() -> None:
    values = _fields(
        {
            "headline": {"css": "h1"},
            "canonical_url": {"css": "link[rel=canonical]", "attr": "href", "as": "url"},
            "published_at": {"css": "meta[property='article:published_time']", "attr": "content", "as": "utc_datetime"},
            "tags": {"jsonld": "articleSection", "many": True},
            "authors": {"jsonld": "author.name", "many": True, "reject": ["newsroom"]},
            "image": {"css": "meta[property='og:image']", "attr": "content", "as": "url"},
            "feed_title": {"index": "title"},
            "language": [{"jsonld": "inLanguage"}, {"value": "en"}],
            "source_id": {"field": "canonical_url"},
        },
        index={"title": "Budget passed (feed)"},
    )
    assert values == {
        "headline": "Budget passed",
        "canonical_url": "https://news.example.gov/2026/11/budget-passed/",
        "published_at": "2026-11-01T08:30:00Z",
        "tags": ["Politics", "Economy"],
        "authors": ["Ama Owusu"],
        "image": "https://news.example.gov/img/lead.jpg",
        "feed_title": "Budget passed (feed)",
        "language": "en",
        "source_id": "https://news.example.gov/2026/11/budget-passed/",
    }


def test_a_body_can_drop_page_furniture_and_stop_at_trailing_links() -> None:
    body = _fields(
        {"body": {"css": "div.entry-content", "as": "paragraphs", "exclude": "div.share", "cut_at": r"\n\nRead also:"}}
    )["body"]
    assert body == "First paragraph of the budget story.\n\nSecond paragraph."


def test_a_next_js_page_body_comes_from_its_stream_and_short_text_is_refused() -> None:
    assert _fields({"body": {"rsc": "html", "as": "paragraphs"}})["body"] == "Streamed!"
    assert "body" not in _fields({"body": {"rsc": "html", "as": "paragraphs", "min_length": 50}})


def test_a_pattern_keeps_the_first_group_that_matched() -> None:
    spec = {"index": "author", "pattern": r"\(([^)]+)\)\s*$|^([^@()]+)$"}
    assert _fields({"a": spec}, index={"author": "desk@x.gov (Kofi Mensah)"})["a"] == "Kofi Mensah"
    assert _fields({"a": spec}, index={"author": "Kofi Mensah"})["a"] == "Kofi Mensah"
    assert "a" not in _fields({"a": spec}, index={"author": "desk@x.gov"})


def test_url_rules_give_one_key_per_item() -> None:
    rules = UrlRules({"url_rules": {"trailing_slash": "strip", "host_aliases": {"www.x.gov": "x.gov"}}})
    assert rules("https://WWW.x.gov/news/a/?utm=1#c") == "https://x.gov/news/a"


def test_field_settings_are_schema_checked() -> None:
    from screening_crawler.collectors.settings import InvalidSettings

    with pytest.raises(InvalidSettings):
        parse_settings(
            {"collector": "page_index", "item_links": "a", "item_url_pattern": "x"},
            {"format": "html", "item_kind": "Item", "key_field": "url", "fields": {"t": {"selector": "h1"}}},
        )


# --- a loopback publisher -----------------------------------------------------------------------


class Site:
    def __init__(self) -> None:
        self.pages: dict[str, tuple[int, bytes]] = {}
        self.hits: list[str] = []

    def serve(self) -> ThreadingHTTPServer:
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                site.hits.append(self.path)
                status, body = site.pages.get(self.path, (404, b"not found"))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server


@pytest.fixture
def site() -> Iterator[tuple[Site, str]]:
    publisher = Site()
    server = publisher.serve()
    try:
        yield publisher, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


def _article(title: str) -> bytes:
    return (
        f"<html><body><h1>{title}</h1><time datetime='2026-11-01T07:00:00Z'></time>"
        f"<div class='body'><p>{title} -- the full text of this notice.</p></div></body></html>"
    ).encode()


def _rule(kind: str = "string", minimum: int = 0, maximum: int = 1, coverage: float = 0.0) -> dict[str, Any]:
    return {"expected_type": kind, "cardinality": {"min": minimum, "max": maximum}, "required": False,
            "disposition": "retained", "reason": "test", "coverage": {"min": coverage, "max": 1.0}}


def _dataset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, base_url: str,
             acquire: dict[str, Any], extract: dict[str, Any], fields: dict[str, Any]) -> None:
    metadata = yaml.safe_load((ROOT / "datasets/un_sc_consolidated/metadata.yml").read_text())
    metadata.update(key=key, name=key, parser_version=f"{key}-v1", base_url=base_url,
                    change_detection="content_hash", anomaly_threshold=1.0, acquire=acquire, extract=extract)
    for drop in ("expected_content_type",):
        metadata.pop(drop, None)
    directory = tmp_path / "datasets" / key
    directory.mkdir(parents=True)
    (directory / "metadata.yml").write_text(yaml.safe_dump(metadata))
    (directory / "fields.yml").write_text(yaml.safe_dump({"version": "1", "fields": fields}))
    monkeypatch.setattr(datasets, "__path__", [str(tmp_path / "datasets")])


def _run(tmp_path: Path, key: str):
    return run_source(key, work=tmp_path / "work", output=tmp_path / "out", schemas=ROOT / "schemas",
                      repository_root=ROOT, run_store=CrawlRunStore(tmp_path / "work" / "runs"),
                      trigger="test", now=lambda: FIXED)


def _records(tmp_path: Path, run: Any) -> list[dict[str, Any]]:
    release = tmp_path / "out" / run.release_id
    return [json.loads(line) for line in (release / "raw_records.ndjson").read_text().splitlines()]


def test_page_index_fetches_new_items_skips_gone_ones_and_never_refetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: tuple[Site, str]
) -> None:
    publisher, base = site
    publisher.pages["/notices/"] = (200, (
        b"<html><body><h2 class='t'><a href='/notices/2026/first'>First notice</a></h2>"
        b"<h2 class='t'><a href='/notices/2026/gone'>Gone notice</a></h2>"
        b"<h2 class='t'><a href='/about'>Not a notice</a></h2>"
        b"<a class='next' href='/notices/?page=2'>Next</a></body></html>"))
    publisher.pages["/notices/?page=2"] = (200, b"<h2 class='t'><a href='/notices/2026/second'>Second</a></h2>")
    publisher.pages["/notices/2026/first"] = (200, _article("First notice"))
    publisher.pages["/notices/2026/second"] = (200, _article("Second notice"))
    _dataset(
        tmp_path, monkeypatch, "test_notices", f"{base}/notices/",
        {"collector": "page_index", "item_links": "h2.t a", "next_page": "a.next", "max_index_pages": 2,
         "item_url_pattern": r"^http://127\.0\.0\.1:\d+/notices/2026/[a-z]+$", "max_new_items_per_run": 10},
        {"format": "html", "item_kind": "Notice", "ref_kind": "NoticeRef", "key_field": "url",
         "required": ["title", "body"], "jsonld": False, "valid_from_field": "published_at",
         "fields": {"url": {"request": "url", "as": "url"}, "title": {"css": "h1"},
                    "published_at": {"css": "time", "attr": "datetime", "as": "utc_datetime"},
                    "body": {"css": "div.body", "as": "paragraphs"}}},
        {"$.url": _rule(), "$.title": _rule(), "$.rank": _rule("integer"), "$.published_at": _rule(),
         "$.body": _rule()},
    )
    first = _run(tmp_path, "test_notices")
    assert first.state == "PUBLISHED", first.error_message
    kinds = sorted((r["record_type"], r["payload"].get("title")) for r in _records(tmp_path, first))
    assert kinds == [("Notice", "First notice"), ("Notice", "Second notice"), ("NoticeRef", "Gone notice")]
    assert "/about" not in publisher.hits
    assert sorted(Ledger(tmp_path / "work", "test_notices").load()) == [
        f"{base}/notices/2026/first", f"{base}/notices/2026/second"]

    publisher.hits.clear()
    second = _run(tmp_path, "test_notices")
    assert second.state in {"PUBLISHED", "UNCHANGED"}, second.error_message
    assert "/notices/2026/first" not in publisher.hits and "/notices/2026/second" not in publisher.hits


def test_a_paused_website_stops_the_item_loop_instead_of_skipping_everything() -> None:
    settings = parse_settings(
        {"collector": "page_index", "item_links": "a", "item_url_pattern": r"^https://x\.gov/n/\w+$"},
        {"format": "html", "item_kind": "N", "key_field": "url", "fields": {"url": {"request": "url"}}},
    )
    parser = PageIndexParser(settings, "v1", "https://x.gov/n/")

    def fetch(request: FetchRequest) -> FetchResponse:
        if request.url.endswith("/n/"):
            return FetchResponse(request_url=request.url, status=200, headers={}, body=b"<a href='/n/a'>a</a>")
        raise HostPaused("paused")

    with pytest.raises(HostPaused):
        parser.acquire(fetch, Ledger(Path("/nonexistent"), "x"))


def test_an_rss_index_supplies_title_date_categories_author_and_image() -> None:
    feed = b"""<?xml version="1.0"?><rss xmlns:media="http://search.yahoo.com/mrss/"><channel>
      <item><title>Budget &amp; tax</title><link>https://x.gov/news/budget/</link>
        <pubDate>Sun, 01 Nov 2026 08:00:00 GMT</pubDate><category>Economy</category>
        <author>desk@x.gov (Kofi Mensah)</author><media:content url="https://x.gov/a.jpg"/></item>
      <item><title>Elsewhere</title><link>https://other.org/x</link></item></channel></rss>"""
    settings = parse_settings(
        {"collector": "page_index", "index_format": "rss", "item_url_pattern": r"^https://x\.gov/news/.+$",
         "url_rules": {"trailing_slash": "strip"}},
        {"format": "html", "item_kind": "N", "key_field": "url", "fields": {"url": {"request": "url"}}},
    )
    entries = PageIndexParser(settings, "v1", "https://x.gov/feed").entries(feed, "https://x.gov/feed")
    assert entries == [("https://x.gov/news/budget", {
        "title": "Budget & tax", "published": "2026-11-01T08:00:00Z", "categories": ["Economy"],
        "author": "desk@x.gov (Kofi Mensah)", "image": "https://x.gov/a.jpg"})]
    with pytest.raises(QuarantineRequired, match="DOCTYPE"):
        PageIndexParser(settings, "v1", "https://x.gov/feed").entries(b"<!DOCTYPE x><rss/>", "https://x.gov/feed")


def test_page_table_reads_every_row_with_its_links_across_pages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: tuple[Site, str]
) -> None:
    publisher, base = site
    publisher.pages["/warnings"] = (200, (
        b"<table><thead><tr><th>Name</th><th>Date</th><th>Notice</th></tr></thead><tbody>"
        b"<tr><td>Kofi Ventures Ltd</td><td>2026-10-01</td><td><a href='/n/1.pdf'>Notice</a></td></tr>"
        b"<tr><td>Ama Capital</td><td>2026-10-05</td><td></td></tr></tbody></table>"
        b"<a class='next' href='/warnings?page=2'>next</a>"))
    publisher.pages["/warnings?page=2"] = (200, (
        b"<table><thead><tr><th>Name</th><th>Date</th><th>Notice</th></tr></thead>"
        b"<tbody><tr><td>Yaw Trading</td><td>2026-10-09</td><td></td></tr></tbody></table>"))
    _dataset(
        tmp_path, monkeypatch, "test_warnings", f"{base}/warnings",
        {"collector": "page_table", "next_page": "a.next"},
        {"format": "html", "rows": "table tbody tr", "key": ["Name", "Date"], "kind": {"value": "Warning"}},
        {"$.Name": _rule(), "$.Date": _rule(), "$.Notice": _rule(), "$['Notice link']": _rule(),
         "$.Notice link": _rule()},
    )
    run = _run(tmp_path, "test_warnings")
    assert run.state == "PUBLISHED", run.error_message
    rows = sorted((r["payload"]["Name"], r["payload"].get("Notice link")) for r in _records(tmp_path, run))
    assert rows == [("Ama Capital", None), ("Kofi Ventures Ltd", f"{base}/n/1.pdf"), ("Yaw Trading", None)]


# --- api ----------------------------------------------------------------------------------------


def _api_settings(pagination: dict[str, Any], records: str = "results") -> Any:
    return parse_settings(
        {"collector": "api", "pagination": pagination},
        {"format": "json", "records": records, "key": "id", "kind": {"value": "Entry"}},
    )


def _paged(total: int, page_size: int) -> Any:
    def fetch(request: FetchRequest) -> FetchResponse:
        query = parse_qs(urlsplit(request.url).query)
        if "cursor" in query or "page" not in query and "offset" not in query:
            start = int(query.get("cursor", ["0"])[0])
        elif "page" in query:
            start = (int(query["page"][0]) - 1) * page_size
        else:
            start = int(query["offset"][0])
        rows = [{"id": i} for i in range(start, min(start + page_size, total))]
        body: dict[str, Any] = {"results": rows, "meta": {"total": total}}
        if start + page_size < total:
            body["next"] = str(start + page_size)
        return FetchResponse(request_url=request.url, status=200, headers={}, body=json.dumps(body).encode())

    return fetch


@pytest.mark.parametrize(
    "pagination",
    [
        {"style": "page", "param": "page", "size_param": "per_page", "size": 10},
        {"style": "offset", "param": "offset", "size_param": "limit", "size": 10},
        {"style": "cursor", "param": "cursor", "cursor_path": "next"},
        {"style": "page", "param": "page", "total_path": "meta.total", "size_param": "per_page", "size": 10},
    ],
)
def test_api_pages_are_followed_until_the_api_says_there_are_no_more(pagination: dict[str, Any]) -> None:
    result = ApiCollector(_api_settings(pagination)).acquire(_paged(25, 10), "https://api.x.gov/list")
    ids = [row["id"] for r in result.responses for row in json.loads(r.body)["results"]]
    assert ids == list(range(25))


def test_an_api_that_never_ends_is_quarantined_not_published_partially() -> None:
    settings = _api_settings({"style": "page", "param": "page", "max_pages": 3})
    with pytest.raises(QuarantineRequired, match="partial list"):
        ApiCollector(settings).acquire(_paged(1000, 10), "https://api.x.gov/list")


# --- PDF lists ----------------------------------------------------------------------------------


def _pdf_with_table(rows: list[list[str]]) -> bytes:
    """A one-page PDF with a ruled table: enough for pdfplumber's line-based table finder."""
    cell_w, cell_h, left, top = 150, 20, 50, 750
    ops: list[str] = ["0.5 w"]
    for r in range(len(rows) + 1):
        y = top - r * cell_h
        ops.append(f"{left} {y} m {left + cell_w * len(rows[0])} {y} l S")
    for c in range(len(rows[0]) + 1):
        x = left + c * cell_w
        ops.append(f"{x} {top} m {x} {top - cell_h * len(rows)} l S")
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            ops.append(f"BT /F1 10 Tf {left + c * cell_w + 4} {top - (r + 1) * cell_h + 6} Td ({text}) Tj ET")
    stream = zlib.compress("\n".join(ops).encode())
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" /Filter /FlateDecode >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def test_a_pdf_list_becomes_one_record_per_row_with_its_page() -> None:
    body = _pdf_with_table([["Name", "Reference"], ["Kofi Ventures", "GH-001"], ["Ama Capital", "GH-002"]])
    settings = parse_settings({"collector": "file"}, {"format": "pdf", "key": "Reference", "kind": {"value": "Listing"}})
    store = MemoryBlobStore()
    artifact = Acquirer(store, crawler_version="t", parser_version="t", runtime_version="t").capture_response(
        source_key="pdf_test",
        response=FetchResponse(request_url="https://x.gov/list.pdf", status=200, headers={}, body=body),
        retrieved_at=FIXED, restriction=DistributionRestriction.PUBLIC,
    )
    assembler = SnapshotAssembler("pdf_test", expected_parts=1)
    assembler.add(artifact)
    snapshot = assembler.finalize(CompletenessEvidence(CompletenessKind.SINGLE_FILE, {}))
    from screening_crawler.collectors.file_collector import FileParser

    records = FileParser(settings, "v1").parse(snapshot, store)
    assert [(r.publisher_native_key, r.native) for r in records] == [
        ("GH-001", {"Name": "Kofi Ventures", "Reference": "GH-001", "pdf_page": 1}),
        ("GH-002", {"Name": "Ama Capital", "Reference": "GH-002", "pdf_page": 1}),
    ]


def test_configured_news_sources_load_through_their_settings() -> None:
    for key in ("gh_gna_news", "gh_graphic_news", "gh_3news_news"):
        connector = load_connector(key)
        assert type(connector).__name__ == "PageIndexConnector", key


def test_fetch_errors_other_than_refusals_are_skipped_per_item() -> None:
    settings = parse_settings(
        {"collector": "page_index", "item_links": "a", "item_url_pattern": r"^https://x\.gov/n/\w+$"},
        {"format": "html", "item_kind": "N", "key_field": "url", "fields": {"url": {"request": "url"}}},
    )
    parser = PageIndexParser(settings, "v1", "https://x.gov/n/")

    def fetch(request: FetchRequest) -> FetchResponse:
        if request.url.endswith("/n/"):
            return FetchResponse(request_url=request.url, status=200, headers={},
                                 body=b"<a href='/n/a'>a</a><a href='/n/b'>b</a>")
        if request.url.endswith("/a"):
            raise FetchError("HTTP 404")
        return FetchResponse(request_url=request.url, status=200, headers={}, body=b"<p>b</p>")

    result = parser.acquire(fetch, Ledger(Path("/nonexistent"), "x"))
    assert result.skipped == ["https://x.gov/n/a"]
    assert [r.request_url for r in result.responses] == ["https://x.gov/n/", "https://x.gov/n/b"]


# --- a file the publisher renames every update ----------------------------------------------------

def test_a_file_republished_under_a_new_name_is_found_on_its_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: tuple[Site, str]
) -> None:
    publisher, base = site
    publisher.pages["/designations/"] = (200, (
        b"<html><body><a href='/files/statement-of-case.pdf'>Statement</a>"
        b"<a href='/files/designated-entities-29-october-2099.csv'>Current list</a></body></html>"))
    publisher.pages["/files/designated-entities-29-october-2099.csv"] = (
        200, b"ref,name\nT-1,Synthetic Entity One\nT-2,Synthetic Entity Two\n")
    _dataset(
        tmp_path, monkeypatch, "test_renamed_list", f"{base}/designations/",
        {"collector": "file", "file_link": {"pattern": r"designated-entities-[\w-]+\.csv$"}},
        {"format": "csv", "key": "ref", "kind": {"value": "DesignatedEntity"}},
        {"$.ref": _rule(coverage=1.0), "$.name": _rule(coverage=1.0)},
    )
    run = _run(tmp_path, "test_renamed_list")
    assert run.state == "PUBLISHED", run.error_message
    assert sorted(r["payload"]["name"] for r in _records(tmp_path, run)) == [
        "Synthetic Entity One", "Synthetic Entity Two"]
    assert "/files/statement-of-case.pdf" not in publisher.hits

    # A second matching file is ambiguous: the run fails instead of guessing which is current.
    publisher.pages["/designations/"] = (200, (
        b"<a href='/files/designated-entities-29-october-2099.csv'>Current</a>"
        b"<a href='/files/designated-entities-1-november-2099.csv'>Newer?</a>"))
    second = _run(tmp_path, "test_renamed_list")
    assert (second.state, second.error_code) == ("FETCH_FAILED", "FILE_LINK_NOT_FOUND")


def test_each_table_row_keeps_the_section_it_was_listed_under(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, site: tuple[Site, str]
) -> None:
    publisher, base = site
    table = "<table><tr><th>Entity</th><th>Designated</th></tr><tr><td>{}</td><td>1 May 2099</td></tr></table>"
    publisher.pages["/list"] = (200, (
        "<html><body><h2>Navigation</h2><h1>Designated entities</h1>" + table.format("Synthetic Group A")
        + "<h2>Revoked designations</h2>" + table.format("Synthetic Group B")
        + "<h2>Expired designations</h2>" + table.format("Synthetic Group C") + "</body></html>").encode())
    _dataset(
        tmp_path, monkeypatch, "test_sections", f"{base}/list",
        {"collector": "page_table"},
        {"format": "html", "rows": "table tr", "table_heading": "h1, h2", "key": "Entity",
         "kind": {"value": "DesignatedEntity"}},
        {"$.Entity": _rule(coverage=1.0), "$.Designated": _rule(coverage=1.0),
         "$.table heading": _rule(coverage=1.0)},
    )
    run = _run(tmp_path, "test_sections")
    assert run.state == "PUBLISHED", run.error_message
    assert sorted((r["payload"]["Entity"], r["payload"]["table heading"]) for r in _records(tmp_path, run)) == [
        ("Synthetic Group A", "Designated entities"),
        ("Synthetic Group B", "Revoked designations"),
        ("Synthetic Group C", "Expired designations"),
    ]
