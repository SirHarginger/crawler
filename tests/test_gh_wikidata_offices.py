"""gh_wikidata_offices and gh_wikidata_images: parsing at published precision, licence
extraction, and both sources end to end against a loopback server -- discovery, then images as
optional fetches gated by the image host's robots.txt, then an incremental run that fetches
nothing already delivered. Never a live endpoint; synthetic data."""

from __future__ import annotations

import json
import struct
import threading
import zlib
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest

import datasets.gh_wikidata_images.crawler as wdi
import datasets.gh_wikidata_offices.crawler as wd
import screening_crawler.run as run_module
from screening_crawler.release_reader import read_raw_records, read_release_pointer
from screening_crawler.run import CrawlRunStore, run_source

E = "http://www.wikidata.org/entity/"


def _uri(value: str) -> dict[str, str]:
    return {"type": "uri", "value": value}


def _lit(value: str) -> dict[str, str]:
    return {"type": "literal", "value": value}


HOLDINGS = [
    {
        "person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-a"), "position": _uri(E + "Q10"),
        "scope": _lit("ghana_position"), "start": _lit("2017-01-07T00:00:00Z"), "startPrecision": _lit("11"),
        "end": _lit("2021-01-01T00:00:00Z"), "endPrecision": _lit("9"),
        "districtLabel": _lit("Testville Constituency"), "replacedBy": _uri(E + "Q2"),
    },
    # The same statement again with a second optional value: one record, first value kept.
    {
        "person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-a"), "position": _uri(E + "Q10"),
        "scope": _lit("ghanaian_citizen"), "groupLabel": _lit("Example Party"),
    },
    {
        "person": _uri(E + "Q2"), "statement": _uri(E + "statement/Q2-a"), "position": _uri(E + "Q10"),
        "scope": _lit("ghana_position"), "start": _lit("2021-01-07T00:00:00Z"), "startPrecision": _lit("10"),
    },
]
PERSONS = [
    {"person": _uri(E + "Q1"), "name": _lit("Kofi Example"), "aliases": _lit("K. Example|Kofi E."),
     "birthDate": _lit("1960-05-01T00:00:00Z"), "birthDatePrecision": _lit("11"),
     "imageFile": _uri("http://commons.wikimedia.org/wiki/Special:FilePath/Kofi%20Example.jpg")},
    {"person": _uri(E + "Q2"), "name": _lit("Ama Example"),
     "imageFile": _uri("http://commons.wikimedia.org/wiki/Special:FilePath/Missing%20Example.jpg")},
]
ENTITIES = [{"entity": _uri(E + "Q10"), "name": _lit("Member of the Example Parliament")}]
LEADERSHIP: list[dict[str, dict[str, str]]] = []
RELATIONS = [
    {"person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-s"), "relation": _lit("spouse"),
     "target": _uri(E + "Q3"), "targetName": _lit("Efua Example"), "targetKind": _lit("person"),
     "start": _lit("1990-06-01T00:00:00Z"), "startPrecision": _lit("10")},
    # The same statement found twice: one record.
    {"person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-s"), "relation": _lit("spouse"),
     "target": _uri(E + "Q3"), "targetName": _lit("Efua Example"), "targetKind": _lit("person")},
    {"person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-e"), "relation": _lit("employer"),
     "target": _uri(E + "Q20"), "targetName": _lit("Example Bank"), "targetKind": _lit("organization")},
    {"person": _uri(E + "Q2"), "statement": _uri(E + "statement/Q2-t"), "relation": _lit("honorific"),
     "target": _uri(E + "Q30"), "targetName": _lit("Nana"), "targetKind": _lit("title")},
    # A relative with the kind of kinship the statement states.
    {"person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-r"), "relation": _lit("relative"),
     "target": _uri(E + "Q4"), "targetName": _lit("Yaw Example"), "targetKind": _lit("person"),
     "detail": _lit("cousin")},
    # Biography: education with its degree, an occupation and a place of birth.
    {"person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-d"), "relation": _lit("educated_at"),
     "target": _uri(E + "Q40"), "targetName": _lit("Example University"), "targetKind": _lit("organization"),
     "detail": _lit("Bachelor of Laws"), "end": _lit("1985-01-01T00:00:00Z"), "endPrecision": _lit("9")},
    {"person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-o"), "relation": _lit("occupation"),
     "target": _uri(E + "Q41"), "targetName": _lit("lawyer"), "targetKind": _lit("occupation")},
    {"person": _uri(E + "Q1"), "statement": _uri(E + "statement/Q1-b"), "relation": _lit("place_of_birth"),
     "target": _uri(E + "Q42"), "targetName": _lit("Exampletown"), "targetKind": _lit("place")},
]


_RELATIONS_IN = {"P22": {"spouse", "relative"}, "P108": {"employer"}, "P511": {"honorific"},
                 "P69": {"educated_at"}, "P106": {"occupation", "place_of_birth"}}


def _relation_query(query: str) -> str:
    return next(prop for prop in _RELATIONS_IN if f"p:{prop} " in query)


def _png(size: int = 64) -> bytes:
    raw = b"".join(b"\x00" + b"\x80\x80\x80" * size for _ in range(size))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"tEXt", b"pad\x00" + b"x" * 1200)
        + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    )


FILE_PAGE = (
    '<span class="licensetpl_short">CC BY-SA 4.0</span>'
    '<span class="licensetpl_link">https://creativecommons.org/licenses/by-sa/4.0</span>'
    '<span class="licensetpl_attr_req">true</span>'
    '<td id="fileinfotpl_aut" class="fileinfo-paramfield">Author</td><td>Example Photographer</td>'
)


ROBOTS = "User-agent: *\nDisallow: /wikipedia/commons/archive/\n"


class _Handler(BaseHTTPRequestHandler):
    hits: list[str] = []

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        _Handler.hits.append(self.path)
        url = urlparse(self.path)
        if url.path == "/sparql":
            query = parse_qs(url.query)["query"][0]
            rows = (
                HOLDINGS if "?scope" in query and "?districtLabel" in query
                else LEADERSHIP if "chief_executive" in query
                else PERSONS if "?citizenship" in query
                else [r for r in RELATIONS if r["relation"]["value"] in _RELATIONS_IN[_relation_query(query)]]
                if "?targetKind" in query
                else ENTITIES
            )
            return self._send(200, "application/sparql-results+json", json.dumps({"results": {"bindings": rows}}).encode())
        if url.path == "/robots.txt":
            return self._send(200, "text/plain", ROBOTS.encode())
        if url.path.startswith("/thumb/") and "Kofi_Example" in unquote(url.path):
            return self._send(200, "image/png", _png())
        if url.path.startswith("/wiki/File:"):
            return self._send(200, "text/html", FILE_PAGE.encode())
        return self._send(404, "text/plain", b"not found")

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def wikidata(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    monkeypatch.setattr(wd, "ENDPOINT", f"{base}/sparql")
    monkeypatch.setattr(wdi, "ROBOTS_URL", f"{base}/robots.txt")
    monkeypatch.setattr(wdi, "COMMONS_UPLOAD", f"{base}/thumb")
    monkeypatch.setattr(wdi, "COMMONS_PAGES", f"{base}/wiki")
    monkeypatch.setattr(wd, "MIN_HOLDINGS", 1)
    monkeypatch.setattr(wd, "MIN_PERSONS", 1)
    connectors = {
        "gh_wikidata_offices": wd.GhWikidataOfficesConnector,
        "gh_wikidata_images": wdi.GhWikidataImagesConnector,
    }
    monkeypatch.setattr(run_module, "load_connector", lambda key: connectors[key]())
    _Handler.hits = []
    yield base
    httpd.shutdown()


def test_holdings_keep_published_precision_and_one_record_per_statement() -> None:
    records = wd.parse_holdings([{k: v["value"] for k, v in row.items()} for row in HOLDINGS], "a1")
    assert [r.native["statement_id"] for r in records] == ["Q1-a", "Q2-a"]
    first = records[0].native
    assert (first["start"], first["start_precision"]) == ("2017-01-07", "exact")
    assert (first["end"], first["end_precision"]) == ("2021", "year")  # never padded to a day
    assert first["replaced_by_qid"] == "Q2" and first["scope"] == "ghana_position"
    assert first["parliamentary_group"] == "Example Party"
    assert records[1].native["start"] == "2021-01"


def test_relations_keep_each_statement_once_with_the_other_party_s_own_id() -> None:
    records = wd.parse_relations([{k: v["value"] for k, v in row.items()} for row in RELATIONS], "a1")
    assert [r.record_kind for r in records] == ["relation"] * 7
    spouse = records[0].native
    assert spouse == {
        "statement_id": "Q1-s", "subject_qid": "Q1", "relation": "spouse", "target_qid": "Q3",
        "target_name": "Efua Example", "target_kind": "person", "since": "1990-06",
        "since_precision": "month",
    }
    assert records[0].publisher_native_key == "wikidata-statement-Q1-s"
    assert [r.native["relation"] for r in records[1:3]] == ["employer", "honorific"]
    assert "since" not in records[1].native  # an absent date stays absent


def test_biography_and_kinship_keep_the_degree_and_the_kind_of_relative() -> None:
    records = {r.native["statement_id"]: r.native for r in wd.parse_relations(
        [{k: v["value"] for k, v in row.items()} for row in RELATIONS], "a1")}
    assert records["Q1-r"]["detail"] == "cousin"
    assert records["Q1-d"] == {
        "statement_id": "Q1-d", "subject_qid": "Q1", "relation": "educated_at", "target_qid": "Q40",
        "target_name": "Example University", "target_kind": "organization",
        "detail": "Bachelor of Laws", "until": "1985", "until_precision": "year",
    }
    assert records["Q1-b"]["relation"] == "place_of_birth"
    assert "detail" not in records["Q1-o"]


def test_licence_and_author_come_from_the_commons_file_page() -> None:
    assert wdi.parse_file_page(FILE_PAGE) == {
        "license": "CC BY-SA 4.0",
        "license_url": "https://creativecommons.org/licenses/by-sa/4.0",
        "attribution_required": "true",
        "author": "Example Photographer",
    }
    assert wdi.parse_file_page("<html>no licence block</html>") == {}
    assert wdi.thumbnails_permitted(ROBOTS)
    assert not wdi.thumbnails_permitted("User-agent: *\nDisallow: /\n")
    assert not wdi.thumbnails_permitted("User-agent: *\nDisallow: /wikipedia/commons/\n")


def test_discovery_then_optional_images_then_an_incremental_run(tmp_path: Path, wikidata: str) -> None:
    root = Path(__file__).resolve().parents[1]
    kwargs = {
        "work": tmp_path / "work",
        "output": tmp_path / "out",
        "schemas": root / "schemas",
        "repository_root": root,
        "run_store": CrawlRunStore(tmp_path / "work" / "runs"),
        "timeout": 5.0,
        "retries": 1,
    }
    first = run_source("gh_wikidata_offices", **kwargs)
    assert first.state == "PUBLISHED"
    published = list(read_raw_records(read_release_pointer(kwargs["output"], "gh_wikidata_offices")))
    assert sorted(r["payload"]["relation"] for r in published if r["record_type"] == "relation") == [
        "educated_at", "employer", "honorific", "occupation", "place_of_birth", "relative", "spouse"
    ]
    assert not any(h.startswith(("/thumb", "/wiki")) for h in _Handler.hits)  # discovery only

    _Handler.hits = []
    images = run_source("gh_wikidata_images", **kwargs)
    # One image is missing upstream: an optional fetch that fails never fails the run.
    assert images.state == "PUBLISHED"
    assert _Handler.hits[0] == "/robots.txt"
    rows = list(read_raw_records(read_release_pointer(kwargs["output"], "gh_wikidata_images")))
    delivered = [r["payload"] for r in rows if r["record_type"] == "entity_image"]
    assert [(i["subject_qid"], i["subject_source"], i["license"], i["author"]) for i in delivered] == [
        ("Q1", "gh_wikidata_offices", "CC BY-SA 4.0", "Example Photographer")
    ]

    _Handler.hits = []
    run_source("gh_wikidata_images", **kwargs)
    fetched = [h for h in _Handler.hits if h.startswith("/thumb")]
    # The delivered image is not fetched again; only the one still missing is retried.
    assert len(fetched) == 1 and "Missing_Example" in unquote(fetched[0])
