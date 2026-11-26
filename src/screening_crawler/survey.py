"""Endpoint survey: check every lead in the reference list once, politely, and say what it is.

docs/decisions/collectors-from-configuration.md, "Endpoint survey". A lead is an address to
check, never a confirmed endpoint. Per lead the survey makes one GET (plus robots.txt once per
website) through the same per-website gate as every crawl -- pace, robots.txt, back-off, honest
identity -- and records: did it answer, where did it redirect, what format it serves, any
download links or feeds on the page, and which collector would fit. It never follows links
beyond the lead's own redirects and never parses records.

Results go to `<out>/results.jsonl`, one line per lead, so an interrupted survey resumes where it
stopped. Leads and results stay outside the repositories: the list is confidential.
"""

from __future__ import annotations

import csv
import http.client
import json
import re
import ssl
import threading
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from lxml import etree
from lxml import html as lxml_html

from .errors import HostPaused, NameNotResolved, RobotsDisallowed, RobotsUnreachable
from .traffic import HostGate, host_of, is_name_failure

MAX_BYTES = 256 * 1024
MAX_REDIRECTS = 5
MAX_LINKS = 20
# This many name-lookup failures in a row on different websites means our own network is
# down: stop, so the rest of the leads are surveyed later instead of recorded as dead.
NETWORK_DOWN_AFTER = 15
_DOWNLOAD = re.compile(r"\.(xml|csv|xlsx?|json|pdf|zip)(?:[?#]|$)", re.IGNORECASE)
_GATE_OUTCOMES = {
    HostPaused: "host_paused",
    RobotsDisallowed: "robots_disallowed",
    RobotsUnreachable: "robots_unreachable",
    NameNotResolved: "name_not_resolved",
}


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Each redirect hop goes back through the gate, so the target website is paced too."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


@dataclass(frozen=True, slots=True)
class Answer:
    status: int
    url: str
    content_type: str
    body: bytes
    truncated: bool


def ascii_url(url: str) -> str:
    """The address as it goes on the wire: an international domain in IDNA, the rest
    percent-encoded (lists write addresses as people read them)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").encode("idna").decode("ascii")
    netloc = host + (f":{parts.port}" if parts.port else "")
    safe = "/%:@!$&'()*+,;=-._~"
    return urlunsplit((parts.scheme, netloc, quote(parts.path, safe=safe),
                       quote(parts.query, safe=safe + "?"), ""))


def _get(url: str, user_agent: str, timeout: float) -> Answer:
    opener = urllib.request.build_opener(_NoRedirects())
    request = urllib.request.Request(
        ascii_url(url), headers={"User-Agent": user_agent, "Accept": "*/*"}
    )
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as exc:
        # Redirects arrive here too (_NoRedirects); their target is the next hop to check.
        headers: dict[str, str] = dict(exc.headers.items()) if exc.headers else {}
        location = headers.get("Location")
        return Answer(exc.code, urljoin(url, location) if location else url,
                      headers.get("Content-Type", ""), b"", False)
    with response:
        try:
            body = response.read(MAX_BYTES + 1)
        except http.client.IncompleteRead as exc:  # a cut-off answer still says what it serves
            body = exc.partial
        return Answer(response.status, url, response.headers.get("Content-Type", ""),
                      body[:MAX_BYTES], len(body) > MAX_BYTES)


def classify(content_type: str, body: bytes) -> str:
    """pdf | spreadsheet | zip | json | feed | xml | csv | javascript_app | html | other"""
    kind = content_type.split(";")[0].strip().lower()
    head = body[:2048].lstrip().lower()
    if kind == "application/pdf" or body.startswith(b"%PDF"):
        return "pdf"
    if "spreadsheet" in kind or "excel" in kind:
        return "spreadsheet"
    if kind in {"application/zip", "application/x-zip-compressed"} or body.startswith(b"PK\x03\x04"):
        return "zip"
    if "json" in kind or head[:1] in {b"{", b"["}:
        return "json"
    if "rss" in kind or "atom" in kind or b"<rss" in head or b"<feed" in head:
        return "feed"
    if kind.endswith("/xml") or kind.endswith("+xml") or head.startswith(b"<?xml"):
        return "xml"
    if kind == "text/csv":
        return "csv"
    if "html" in kind or b"<html" in head or b"<!doctype html" in head:
        return "javascript_app" if _is_javascript_app(body) else "html"
    return "other"


def _is_javascript_app(body: bytes) -> bool:
    if re.search(rb"__NEXT_DATA__|<app-root|ng-version=|data-reactroot", body):
        return True
    try:
        text = lxml_html.fromstring(body).text_content()
    except (ValueError, etree.ParserError):
        return False
    return len(" ".join(text.split())) < 200 and b"<script" in body


def page_links(base: str, body: bytes) -> dict[str, Any]:
    """Download links, declared feeds and a WordPress API hint on an HTML page."""
    try:
        page = lxml_html.fromstring(body)
    except (ValueError, etree.ParserError):
        return {"downloads": [], "feeds": [], "wordpress_api": False}
    downloads: list[str] = []
    for href in page.xpath("//a/@href"):
        link = urljoin(base, str(href).strip())
        if _DOWNLOAD.search(urlsplit(link).path + ("?" if urlsplit(link).query else "")) \
                and link not in downloads:
            downloads.append(link)
    feeds = [
        urljoin(base, str(href))
        for href in page.xpath(
            "//link[@rel='alternate'][contains(@type,'rss') or contains(@type,'atom')]/@href"
        )
    ]
    wordpress = bool(page.xpath("//link[@rel='https://api.w.org/']")) or b"/wp-json/" in body
    return {"downloads": downloads[:MAX_LINKS], "feeds": feeds[:MAX_LINKS], "wordpress_api": wordpress}


def suggest(fmt: str, links: dict[str, Any]) -> str:
    """The collector a source at this address would most likely use; a hint for the reviewer."""
    if fmt in {"pdf", "spreadsheet", "zip", "xml", "csv"}:
        return "file"
    if fmt == "json" or links.get("wordpress_api"):
        return "api"
    if fmt == "feed" or links.get("feeds"):
        return "page_index"
    if fmt == "javascript_app":
        return "needs_api_discovery"
    if links.get("downloads"):
        return "file_via_page"
    if fmt == "html":
        return "page_table_or_index"
    return "unknown"


class NetworkDown(Exception):
    """Our network stopped resolving names; the survey stops and resumes later."""


class Survey:
    def __init__(self, gate: HostGate, out: Path, *, timeout: float = 20.0) -> None:
        self.gate = gate
        self.out = out
        self.timeout = timeout
        self._write = threading.Lock()
        self._name_failures = 0
        self._stop = threading.Event()
        out.mkdir(parents=True, exist_ok=True)
        self.results = out / "results.jsonl"

    def done(self) -> set[str]:
        if not self.results.exists():
            return set()
        with self.results.open(encoding="utf-8") as handle:
            return {json.loads(line)["lead_id"] for line in handle if line.strip()}

    def check(self, lead: dict[str, str]) -> dict[str, Any]:
        url = lead["url"]
        row: dict[str, Any] = {"lead_id": lead["lead_id"], "url": url, "host": host_of(url),
                               "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
                               "redirects": []}
        if urlsplit(url).scheme not in {"http", "https"} or not row["host"]:
            return {**row, "outcome": "invalid_url"}
        url = ascii_url(url)
        try:
            for _ in range(MAX_REDIRECTS + 1):
                self.gate.before_request(url)
                answer = self._fetch(url)
                if 300 <= answer.status < 400 and answer.url != url:
                    row["redirects"].append({"status": answer.status, "to": answer.url})
                    url = answer.url
                    continue
                break
            else:
                return {**row, "outcome": "too_many_redirects"}
        except tuple(_GATE_OUTCOMES) as exc:
            return {**row, "outcome": _GATE_OUTCOMES[type(exc)], "detail": str(exc)[:200]}
        except ssl.SSLError as exc:
            return {**row, "outcome": "tls_error", "detail": str(exc)[:200]}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            outcome = "tls_error" if isinstance(reason, ssl.SSLError) else (
                "timeout" if isinstance(reason, TimeoutError) or "timed out" in str(exc)
                else "connection_failed")
            return {**row, "outcome": outcome, "detail": str(exc)[:200]}
        fmt = classify(answer.content_type, answer.body)
        links = page_links(url, answer.body) if fmt in {"html", "javascript_app"} else {}
        return {
            **row,
            "outcome": "ok" if answer.status < 400 else "http_error",
            "status": answer.status,
            "final_url": url,
            "content_type": answer.content_type.split(";")[0].strip(),
            "bytes_read": len(answer.body),
            "truncated": answer.truncated,
            "format": fmt,
            **links,
            "suggested_collector": suggest(fmt, links) if answer.status < 400 else None,
        }

    def _fetch(self, url: str) -> Answer:
        try:
            answer = _get(url, self.gate.user_agent, self.timeout)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if is_name_failure(exc):
                raise NameNotResolved(f"could not look up {host_of(url)}: {exc}") from exc
            self.gate.after_failure(url, str(exc))
            raise
        # A refusal of a survey probe is still a refusal: it counts toward the website's pause.
        self.gate.after_response(url, answer.status)
        return answer

    def _record(self, row: dict[str, Any]) -> None:
        with self._write:
            if row["outcome"] == "name_not_resolved":
                self._name_failures += 1
                if self._name_failures >= NETWORK_DOWN_AFTER:
                    self._stop.set()
                    return  # not written: these leads are surveyed again on resume
            else:
                self._name_failures = 0
            with self.results.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, sort_keys=True) + "\n")

    def run(self, leads: Iterable[dict[str, str]]) -> dict[str, Any]:
        finished = self.done()
        by_host: dict[str, list[dict[str, str]]] = {}
        for lead in leads:
            if lead["lead_id"] not in finished:
                by_host.setdefault(host_of(lead["url"]), []).append(lead)

        def run_host(host_leads: list[dict[str, str]]) -> None:
            for lead in host_leads:
                if self._stop.is_set():
                    return
                try:
                    row = self.check(lead)
                except Exception as exc:  # noqa: BLE001 -- one odd lead never stops the survey
                    row = {"lead_id": lead["lead_id"], "url": lead["url"], "host": host_of(lead["url"]),
                           "redirects": [], "outcome": "error",
                           "detail": f"{type(exc).__name__}: {exc}"[:200]}
                self._record(row)

        pending = sum(len(batch) for batch in by_host.values())
        if by_host:
            workers = min(self.gate.config.max_parallel_hosts, len(by_host))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                list(pool.map(run_host, by_host.values()))
        if self._stop.is_set():
            raise NetworkDown(
                f"{NETWORK_DOWN_AFTER} name lookups failed in a row; our network looks down. "
                "Run the survey again to resume."
            )
        return {"surveyed_now": pending, **summary(self.results)}


def summary(results: Path) -> dict[str, Any]:
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines() if line]
    return {
        "leads_surveyed": len(rows),
        "outcomes": dict(Counter(row["outcome"] for row in rows).most_common()),
        "formats": dict(Counter(row.get("format") for row in rows if row["outcome"] == "ok").most_common()),
        "suggested_collectors": dict(
            Counter(row.get("suggested_collector") for row in rows if row["outcome"] == "ok").most_common()
        ),
    }


def write_table(results: Path, leads: Path, out: Path) -> int:
    """`survey.csv`: one sortable row per lead, joined with the lead's list details."""
    details = {row["lead_id"]: row for row in read_leads(leads)}
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").splitlines() if line]
    columns = ["lead_id", "list_category", "country", "name", "url", "outcome", "status", "format",
               "suggested_collector", "final_url", "content_type", "downloads", "feeds",
               "wordpress_api", "detail"]
    with out.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            merged = {**details.get(row["lead_id"], {}), **row}
            for name in ("downloads", "feeds"):
                merged[name] = " ".join(merged.get(name) or [])
            writer.writerow(merged)
    return len(rows)


def read_leads(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))
