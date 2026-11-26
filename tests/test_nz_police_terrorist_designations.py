"""nz_police_terrorist_designations, run from its real settings and field inventory against a
synthetic copy of the page's structure (invented entities; nothing here reaches the network)."""

from __future__ import annotations

import json
import shutil
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

import datasets
from screening_crawler.run import CrawlRunStore, run_source

ROOT = Path(__file__).resolve().parents[1]
KEY = "nz_police_terrorist_designations"
HEAD = (
    "<tr><th>Terrorist entity</th>"
    "<th>Date of designation as a terrorist entity in New Zealand, including and statement of case for designation</th>"
    "<th>Date terrorist designation was renewed in New Zealand, including statement of case for renewal of designation</th></tr>"
)
EXPIRED_HEAD = (
    "<tr><th>Terrorist entity</th>"
    "<th>Date of designation or renewal as a terrorist entity in New Zealand, including and statement of case "
    "for designati and the attached Statement of Case</th>"
    "<th>Date terrorist designation was allowed to expire, including statement of case for expiration</th></tr>"
)


def _row(name: str, first: str, second: str) -> str:
    return (
        f"<tr><td><p><strong>{name}</strong></p><p>Also known as {name} Front.</p></td>"
        f"<td><p>{first}<br><a href='/files/soc-{name.lower().replace(' ', '-')}.pdf'>Statement of case [PDF]</a></p></td>"
        f"<td><p>{second}</p></td></tr>"
    )


PAGE = (
    "<html><body><h2>Main navigation</h2><h1>Lists associated with Resolution 1373</h1>"
    f"<table><thead>{HEAD}</thead><tbody>{_row('Synthetic Brigade', '1 May 2099', '2 May 2100')}"
    f"{_row('Synthetic Movement', '3 June 2099', '')}</tbody></table>"
    f"<h2>Revoked designations</h2><table><thead>{HEAD}</thead><tbody>"
    f"{_row('Synthetic Brigade', '4 July 2090', '')}</tbody></table>"
    f"<h2>Expired designations</h2><table><thead>{EXPIRED_HEAD}</thead><tbody>"
    f"{_row('Synthetic Front', '5 August 2090', '6 August 2093')}</tbody></table>"
    "<h2>Footer main menu</h2></body></html>"
).encode()


@pytest.fixture
def page_url() -> object:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/designations"
    server.shutdown()


def test_every_row_keeps_its_section_and_the_name_stays_apart_from_its_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page_url: str
) -> None:
    source = tmp_path / "datasets" / KEY
    shutil.copytree(ROOT / "datasets" / KEY, source)
    metadata = yaml.safe_load((source / "metadata.yml").read_text())
    metadata.update(base_url=page_url, enabled=True)
    (source / "metadata.yml").write_text(yaml.safe_dump(metadata, allow_unicode=True))
    monkeypatch.setattr(datasets, "__path__", [str(tmp_path / "datasets")])

    run = run_source(KEY, work=tmp_path / "work", output=tmp_path / "out", schemas=ROOT / "schemas",
                     repository_root=ROOT, run_store=CrawlRunStore(tmp_path / "work" / "runs"),
                     trigger="test", now=lambda: datetime(2099, 9, 1, tzinfo=UTC))
    assert run.state == "PUBLISHED", run.error_message
    lines = (tmp_path / "out" / run.release_id / "raw_records.ndjson").read_text().splitlines()
    payloads = [json.loads(line)["payload"] for line in lines]
    sections = sorted((p["Terrorist entity"].split("\n")[0], p["table heading"]) for p in payloads)
    # The same name current and revoked stays two records, each under its own heading.
    assert sections == [
        ("Synthetic Brigade", "Lists associated with Resolution 1373"),
        ("Synthetic Brigade", "Revoked designations"),
        ("Synthetic Front", "Expired designations"),
        ("Synthetic Movement", "Lists associated with Resolution 1373"),
    ]
    brigade = next(p for p in payloads if p["table heading"].startswith("Lists")
                   and p["Terrorist entity"].startswith("Synthetic Brigade"))
    assert brigade["Terrorist entity"] == "Synthetic Brigade\nAlso known as Synthetic Brigade Front."
