"""Endpoint survey (src/screening_crawler/survey.py): one polite look at each lead. Synthetic
pages on a loopback server; nothing here touches the network."""

from __future__ import annotations

import csv
import importlib.util
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from screening_crawler.survey import (
    NetworkDown,
    Survey,
    ascii_url,
    classify,
    read_leads,
    write_table,
)
from screening_crawler.traffic import HostGate, TrafficConfig

ROOT = Path(__file__).resolve().parents[1]

PAGES: dict[str, tuple[int, str, bytes]] = {
    "/list.csv": (200, "text/csv", b"name,programme\nSynthetic Person,TEST\n"),
    "/notices": (
        200,
        "text/html",
        b"<html><head><link rel='alternate' type='application/rss+xml' href='/feed/'>"
        b"<link rel='https://api.w.org/' href='/wp-json/'></head><body>"
        b"<a href='/files/list.xlsx'>Download the list</a><a href='/about'>About</a>"
        + b"<p>Synthetic regulator notices for testing.</p>" * 10 + b"</body></html>",
    ),
    "/app": (
        200,
        "text/html",
        b"<html><body><div id='root'></div><script src='/main.js'></script></body></html>",
    ),
    "/gone": (404, "text/html", b"<html><body>not here</body></html>"),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/moved":
            self.send_response(301)
            self.send_header("Location", "/list.csv")
            self.end_headers()
            return
        status, kind, body = PAGES.get(self.path, (404, "text/plain", b""))
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def base() -> object:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _leads(tmp_path: Path, urls: list[str]) -> Path:
    path = tmp_path / "leads.csv"
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["lead_id", "list_category", "country", "name", "url"])
        writer.writeheader()
        for number, url in enumerate(urls, start=1):
            writer.writerow({"lead_id": f"lead-{number}", "list_category": "enforcement",
                             "country": "Testland", "name": f"Synthetic source {number}", "url": url})
    return path


def _survey(tmp_path: Path) -> Survey:
    return Survey(HostGate(tmp_path / "hosts", TrafficConfig()), tmp_path / "out", timeout=5)


def test_each_lead_gets_one_answer_saying_what_it_serves(tmp_path: Path, base: str) -> None:
    paths = ["/list.csv", "/notices", "/app", "/gone", "/moved", "ftp://example.test/x"]
    leads = _leads(tmp_path, [f"{base}{p}" if p.startswith("/") else p for p in paths])
    survey = _survey(tmp_path)
    result = survey.run(read_leads(leads))
    rows = {row["lead_id"]: row for row in map(json.loads, survey.results.read_text().splitlines())}

    assert (rows["lead-1"]["format"], rows["lead-1"]["suggested_collector"]) == ("csv", "file")
    notices = rows["lead-2"]
    assert notices["format"] == "html"
    assert notices["downloads"] == [f"{base}/files/list.xlsx"]
    assert notices["feeds"] == [f"{base}/feed/"]
    assert notices["wordpress_api"] is True and notices["suggested_collector"] == "api"
    assert rows["lead-3"]["suggested_collector"] == "needs_api_discovery"
    assert (rows["lead-4"]["outcome"], rows["lead-4"]["status"]) == ("http_error", 404)
    moved = rows["lead-5"]
    assert moved["redirects"] == [{"status": 301, "to": f"{base}/list.csv"}]
    assert (moved["final_url"], moved["format"]) == (f"{base}/list.csv", "csv")
    assert rows["lead-6"]["outcome"] == "invalid_url"
    assert result["leads_surveyed"] == 6

    assert write_table(survey.results, leads, tmp_path / "out" / "survey.csv") == 6
    table = list(csv.DictReader((tmp_path / "out" / "survey.csv").open()))
    assert table[0]["country"] == "Testland"


def test_an_interrupted_survey_resumes_without_asking_twice(tmp_path: Path, base: str) -> None:
    leads = read_leads(_leads(tmp_path, [f"{base}/list.csv", f"{base}/notices"]))
    _survey(tmp_path).run(leads[:1])
    result = _survey(tmp_path).run(leads)
    assert (result["surveyed_now"], result["leads_surveyed"]) == (1, 2)


def test_when_our_network_is_down_the_survey_stops_and_records_nothing_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_dns(*args: object, **kwargs: object) -> object:
        raise socket.gaierror(-3, "Temporary failure in name resolution")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    leads = read_leads(_leads(tmp_path, [f"https://site{n}.example.test/" for n in range(40)]))
    survey = _survey(tmp_path)
    with pytest.raises(NetworkDown):
        survey.run(leads)
    recorded = survey.results.read_text().splitlines() if survey.results.exists() else []
    assert len(recorded) < 15  # the run stopped; the rest are surveyed on resume
    assert all(row["failures"] == 0 for row in survey.gate.status())  # no website blamed


def test_formats_are_recognised_from_the_answer_not_the_address() -> None:
    assert classify("application/octet-stream", b"%PDF-1.7 ...") == "pdf"
    assert classify("text/plain", b'{"results": []}') == "json"
    assert classify("text/xml", b"<?xml version='1.0'?><rss version='2.0'>") == "feed"
    assert classify("application/xml", b"<?xml version='1.0'?><list/>") == "xml"


def test_the_lead_extractor_finds_every_address_written_in_a_description() -> None:
    spec = importlib.util.spec_from_file_location("extract_leads", ROOT / "tools" / "extract_leads.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    text = "Published at www.example.test/list. Also (https://example.test/a?x=1), see www.example.test/list."
    assert module.urls_in(text) == ["https://www.example.test/list", "https://example.test/a?x=1"]


def test_an_address_written_in_another_script_is_sent_encoded() -> None:
    assert ascii_url("http://example.test/ar/قوائم?q=é") == (
        "http://example.test/ar/%D9%82%D9%88%D8%A7%D8%A6%D9%85?q=%C3%A9"
    )
    assert ascii_url("https://bücher.example/a b") == "https://xn--bcher-kva.example/a%20b"


def test_one_lead_that_breaks_the_checker_is_recorded_and_the_rest_go_on(
    tmp_path: Path, base: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    survey = _survey(tmp_path)
    original = survey.check

    def flaky(lead: dict[str, str]) -> dict[str, object]:
        if lead["lead_id"] == "lead-1":
            raise RuntimeError("unexpected")
        return original(lead)

    monkeypatch.setattr(survey, "check", flaky)
    result = survey.run(read_leads(_leads(tmp_path, [f"{base}/gone", f"{base}/list.csv"])))
    assert result["outcomes"] == {"error": 1, "ok": 1}
