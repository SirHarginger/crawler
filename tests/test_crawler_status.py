"""The crawler's status snapshot (crawler_status.py): each source's last run, failure streak and
due state, the websites it uses, and the traffic of the last day. Synthetic sources and runs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from screening_crawler.connectors import SourceConfig
from screening_crawler.crawler_status import build_status, write_status
from screening_crawler.run import CrawlRun, CrawlRunStore
from screening_crawler.traffic import HostGate

NOW = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
REPO = Path(__file__).resolve().parents[1]


def _run(store: CrawlRunStore, key: str, run_id: str, state: str, hours_ago: float,
         traffic: dict | None = None) -> None:
    started = (NOW - timedelta(hours=hours_ago)).isoformat()
    run = CrawlRun(run_id=run_id, source_key=key, trigger="crawl-due", started_at=started,
                   traffic=traffic)
    run.transition("SCHEDULED", now=NOW - timedelta(hours=hours_ago))
    run.transition(state, now=NOW - timedelta(hours=hours_ago))  # type: ignore[arg-type]
    if state == "FETCH_FAILED":
        run.error_code = "HOST_PAUSED"
    store.save(run)


def test_status_reports_each_source_its_failure_streak_and_the_days_traffic(tmp_path: Path) -> None:
    source = SourceConfig.from_path(REPO / "datasets" / "un_sc_consolidated" / "metadata.yml")
    store = CrawlRunStore(tmp_path / "runs")
    _run(store, source.key, "r1", "PUBLISHED", 30,
         {"requests": 9, "bytes_in": 900, "bytes_out": 90, "failed_attempts": 0})
    _run(store, source.key, "r2", "FETCH_FAILED", 3,
         {"requests": 4, "bytes_in": 400, "bytes_out": 40, "failed_attempts": 3})
    _run(store, source.key, "r3", "FETCH_FAILED", 1,
         {"requests": 1, "bytes_in": 100, "bytes_out": 10, "failed_attempts": 1})

    status = build_status([source], store, HostGate(tmp_path / "hosts"), now=NOW)

    row = status["sources"][0]
    assert row["dataset"] == "un_sc_consolidated" and row["live"]
    assert row["last_run"]["run_id"] == "r3" and row["last_run"]["error_code"] == "HOST_PAUSED"
    assert row["consecutive_failures"] == 2
    assert row["last_success_at"] == (NOW - timedelta(hours=30)).isoformat()
    # Only the last day: the published run 30 hours ago is not counted.
    assert status["traffic_last_day"] == {"runs": 2, "requests": 5, "bytes_in": 500,
                                          "bytes_out": 50, "failed_attempts": 4}
    assert status["contact_configured"] in (True, False)
    path = write_status(tmp_path, status)
    assert path.name == "status.json" and path.read_text(encoding="utf-8").startswith("{")
