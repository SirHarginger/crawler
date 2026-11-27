"""The crawler's state at a glance, written after every pass to `<work>/status.json`
(docs/architecture.md, "Operational status"): when it last ran, each source's last attempt,
result, failure streak and whether it is due, each website's pause and robots.txt state, and the
traffic of the last day. The screening engine's importer, which shares the work folder, reads it
and forwards it to the engine's admin area; the crawler itself never talks to the engine.

Built from what the crawler already keeps (run records, the scheduler's decision, the traffic
gate's per-website state); nothing new is measured here.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import __version__
from .connectors import SourceConfig
from .run import CrawlRun, CrawlRunStore
from .scheduling import decide
from .traffic import HostGate, host_of

STATUS_FILE = "status.json"


def _run_summary(run: CrawlRun) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "state": run.state,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "error_code": run.error_code,
        "records_produced": run.records_produced,
        "release_id": run.release_id,
        "traffic": run.traffic,
    }


def _source(metadata: SourceConfig, runs: list[CrawlRun], now: datetime) -> dict[str, Any]:
    """`runs`: this source's runs, newest first."""
    live = metadata.enabled and bool(metadata.base_url)
    row: dict[str, Any] = {
        "dataset": metadata.key,
        "name": metadata.name,
        "category": metadata.category,
        "website": host_of(metadata.base_url) if metadata.base_url else None,
        "live": live,
        "schedule": metadata.timing.label if metadata.timing else None,
        "last_run": _run_summary(runs[0]) if runs else None,
        "last_success_at": next((r.started_at for r in runs if r.healthy), None),
        # Failed runs since the last good one: a website down for a day reads differently from
        # one bad run.
        "consecutive_failures": next((i for i, r in enumerate(runs) if r.healthy), len(runs)),
    }
    if live and metadata.timing is not None:
        last_good = next((datetime.fromisoformat(r.started_at) for r in runs if r.healthy), None)
        decision = decide(metadata.timing,
                          last_started=datetime.fromisoformat(runs[0].started_at) if runs else None,
                          last_good=last_good, now=now)
        row["due"], row["reason"] = decision.due, decision.reason
    else:
        row["due"], row["reason"] = False, "disabled or no confirmed endpoint"
    return row


def _traffic_since(runs: Iterable[CrawlRun], since: datetime) -> dict[str, int]:
    totals = {"runs": 0, "requests": 0, "bytes_in": 0, "bytes_out": 0, "failed_attempts": 0}
    for run in runs:
        if datetime.fromisoformat(run.started_at) < since:
            continue
        totals["runs"] += 1
        for key in ("requests", "bytes_in", "bytes_out", "failed_attempts"):
            totals[key] += int((run.traffic or {}).get(key) or 0)
    return totals


def build_status(sources: list[SourceConfig], run_store: CrawlRunStore, gate: HostGate,
                 now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    runs = {metadata.key: run_store.list_runs(metadata.key) for metadata in sources}
    websites = {host_of(m.base_url) for m in sources if m.base_url}
    return {
        "generated_at": now.isoformat(),
        "crawler_version": __version__,
        "user_agent": gate.user_agent,
        "contact_configured": "contact not configured" not in gate.user_agent,
        "sources": [_source(metadata, runs[metadata.key], now) for metadata in sources],
        # Only the websites the registered sources use: one-off surveys are not operations.
        "websites": [row for row in gate.status() if row["host"] in websites],
        "traffic_last_day": _traffic_since(
            (run for items in runs.values() for run in items), now - timedelta(days=1)),
    }


def write_status(work: Path, status: dict[str, Any]) -> Path:
    path = work / STATUS_FILE
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return path
