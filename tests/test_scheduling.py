"""When a source is due, on Ghana time (src/screening_crawler/scheduling.py), and how crawl-due
runs due sources: one queue per website, websites in parallel."""

from __future__ import annotations

import threading
import time as clock_time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import screening_crawler.cli as cli_module
from screening_crawler.run import CrawlRun
from screening_crawler.scheduling import decide, parse_timing

# Ghana is UTC+0 all year: these UTC times are Ghana times.
NOW = datetime(2026, 11, 2, 5, 0, tzinfo=UTC)


def _decide(raw: object, *, started: timedelta | None, good: timedelta | None = None, now: datetime = NOW):
    return decide(
        parse_timing(raw),
        last_started=None if started is None else now - started,
        last_good=None if good is None else now - good,
        now=now,
    )


def test_the_original_schedule_names_keep_their_intervals() -> None:
    assert _decide("every_6_hours", started=timedelta(hours=5)).due is False
    assert _decide("every_6_hours", started=timedelta(hours=6)).due is True
    assert _decide("conditional_polling", started=timedelta(hours=2)).due is True
    # A misconfigured name is crawled rather than silently starved.
    assert _decide("fortnightly", started=timedelta(minutes=1)).due is True


def test_a_source_never_runs_outside_its_window_even_if_never_run() -> None:
    night = {"check_every": "6h", "window": "00:00-05:00"}
    assert _decide(night, started=None).due is False
    assert _decide(night, started=None, now=NOW - timedelta(hours=1)).due is True


def test_a_window_can_cross_midnight() -> None:
    late = {"check_every": "1d", "window": "22:00-02:00"}
    assert _decide(late, started=None, now=NOW.replace(hour=23)).due is True
    assert _decide(late, started=None, now=NOW.replace(hour=1)).due is True
    assert _decide(late, started=None, now=NOW.replace(hour=12)).due is False


def test_a_foreign_site_can_be_fetched_in_its_own_night() -> None:
    new_york = {"check_every": "1d", "window": "01:00-05:00", "window_timezone": "America/New_York"}
    # 07:00 Ghana is 02:00 in New York (EST, November): inside its night.
    assert _decide(new_york, started=None, now=NOW.replace(hour=7)).due is True
    assert _decide(new_york, started=None, now=NOW.replace(hour=12)).due is False


def test_ready_by_makes_a_source_due_before_the_working_day() -> None:
    sanctions = {"check_every": "6h", "ready_by": "07:00"}
    # 05:00: within the three hours before 07:00, last good check at 01:00 (before the lead).
    decision = _decide(sanctions, started=timedelta(hours=1), good=timedelta(hours=4))
    assert decision.due and "07:00" in decision.reason
    # Already checked successfully at 04:30: the interval decides again.
    assert _decide(sanctions, started=timedelta(minutes=30), good=timedelta(minutes=30)).due is False
    # A failed run at 04:30 does not count as fresh.
    assert _decide(sanctions, started=timedelta(minutes=30), good=timedelta(hours=10)).due is True


def test_a_ready_by_lead_can_start_the_evening_before() -> None:
    early = {"check_every": "1d", "ready_by": "01:00"}
    assert _decide(early, started=timedelta(hours=2), good=timedelta(hours=20), now=NOW.replace(hour=23)).due


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"check_every": "often"}, "duration"),
        ({"check_every": "2h", "every": "x"}, "unknown setting"),
        ({"ready_by": "07:00"}, "check_every is required"),
        ({"check_every": "2h", "ready_by": "7am"}, "24-hour time"),
        ({"check_every": "2h", "window": "05:00-05:00"}, "same time"),
        ({"check_every": "2h", "window": "00:00-05:00", "ready_by": "07:00"}, "inside the window"),
        ({"check_every": "2h", "window_timezone": "Mars/Base"}, "time zone"),
    ],
)
def test_schedule_mistakes_are_rejected_when_the_source_loads(raw: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_timing(raw)


def test_crawl_due_runs_one_website_at_a_time_and_websites_in_parallel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # us_ofac_sdn and us_ofac_consolidated share a website; UN and the EU each have their own.
    keys = ["us_ofac_sdn", "us_ofac_consolidated", "un_sc_consolidated", "eu_fsf"]
    spans: dict[str, tuple[float, float]] = {}
    lock = threading.Lock()

    def fake_run_source(dataset_key: str, **kwargs: object) -> CrawlRun:
        assert kwargs["gate"] is not None
        start = clock_time.monotonic()
        clock_time.sleep(0.2)
        with lock:
            spans[dataset_key] = (start, clock_time.monotonic())
        run = CrawlRun(run_id=f"run-{dataset_key}", source_key=dataset_key, trigger="crawl-due",
                       started_at="2026-11-01T00:00:00+00:00")
        run.transition("UNCHANGED")
        return run

    monkeypatch.setattr(cli_module, "_iter_machine_dataset_keys", lambda root: keys)
    monkeypatch.setattr(cli_module, "run_source", fake_run_source)
    code = cli_module.main(["crawl-due", "--work", str(tmp_path / "work"), "--output", str(tmp_path / "out")])
    assert code == 0

    def overlap(a: str, b: str) -> bool:
        return spans[a][0] < spans[b][1] and spans[b][0] < spans[a][1]

    assert not overlap("us_ofac_sdn", "us_ofac_consolidated")
    assert overlap("un_sc_consolidated", "eu_fsf")
    printed = capsys.readouterr().out
    assert '"due_count": 4' in printed


def test_a_refused_fetch_reports_why(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                     capsys: pytest.CaptureFixture[str]) -> None:
    def paused_run(dataset_key: str, **kwargs: object) -> CrawlRun:
        run = CrawlRun(run_id="r", source_key=dataset_key, trigger="crawl-due",
                       started_at="2026-11-01T00:00:00+00:00")
        run.transition("FETCH_FAILED")
        run.error_code = "HOST_PAUSED"
        return run

    monkeypatch.setattr(cli_module, "_iter_machine_dataset_keys", lambda root: ["un_sc_consolidated"])
    monkeypatch.setattr(cli_module, "run_source", paused_run)
    cli_module.main(["crawl-due", "--work", str(tmp_path / "work"), "--output", str(tmp_path / "out")])
    assert '"error_code": "HOST_PAUSED"' in capsys.readouterr().out
