"""CLI commands for fixture development, live acquisition, scheduling, and bundle verification."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .acquisition import Acquirer, FetchRequest, FetchResponse, SnapshotAssembler
from .connectors import Connector, SourceConfig, load_connector
from .crawler_status import build_status, write_status
from .locking import RunAlreadyInProgress
from .model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from .pep import PepConnector, load_pep_connector
from .pipeline import DatasetBuild, process_pep_snapshot, process_snapshot
from .record_diff import diff_raw_records
from .release import ReleaseBuilder, ReleaseInput, ReleaseVersions
from .release_reader import read_manifest, read_raw_records
from .review_package import build_review_package
from .run import CrawlRunStore, exit_code_for, run_source, sanitize_error
from .scheduling import Decision, decide
from .storage import LocalBlobStore
from .survey import NetworkDown, Survey, read_leads, write_table
from .traffic import HostGate, host_of
from .transport import HttpFetchTransport
from .validation import validate_release_bundle

_FIXED_FIXTURE_TIME = datetime(2024, 3, 1, 12, 0, tzinfo=UTC)



def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _git_revision() -> str:
    """screening-engine's ingestion boundary requires a real (non-null) crawler_revision,
    7-64 hex characters: the checked-out commit, or CRAWLER_REVISION in a container image
    (run.py::_git_revision, the one implementation)."""
    from screening_crawler.run import _git_revision as revision

    try:
        return revision(_repository_root())
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(
            "could not determine the checked-out git revision; a release manifest requires "
            "one (crawler_revision) -- run from within the repository's git checkout, or set "
            "CRAWLER_REVISION"
        ) from exc


def _validate_release(args: argparse.Namespace) -> int:
    validate_release_bundle(args.bundle.resolve(), args.schemas.resolve())
    print(json.dumps({"bundle": str(args.bundle), "status": "valid"}, sort_keys=True))
    return 0


def _publish_release(
    connector: Connector | PepConnector,
    build: DatasetBuild,
    *,
    output: Path,
    schemas: Path,
    generated_at: datetime,
) -> Path:
    release_input = ReleaseInput(
        datasets=(connector.metadata,),
        snapshots=(build.snapshot,),
        source_records=build.source_records,
        field_coverages={connector.metadata.key: build.field_coverage},
        pep_assertions=build.pep_assertions,
    )
    builder = ReleaseBuilder(
        schemas,
        ReleaseVersions(
            release_schema_version="2.0",
            crawler_version=__version__,
            crawler_revision=_git_revision(),
        ),
    )
    return builder.build(release_input, output_root=output, generated_at=generated_at)


def _fixture_release(args: argparse.Namespace) -> int:
    from datasets.un_sc_consolidated.crawler import connector

    fixture = args.fixture.read_bytes()
    store = LocalBlobStore(args.work / "capture_store")
    acquirer = Acquirer(
        store,
        crawler_version=__version__,
        parser_version=connector.parser.version,
        runtime_version="fixture-runtime-v1",
    )
    artifact = acquirer.capture_response(
        source_key=connector.metadata.key,
        response=FetchResponse(
            request_url="fixture://un_sc_consolidated/synthetic.xml",
            status=200,
            headers={"content-type": "application/xml"},
            body=fixture,
        ),
        retrieved_at=_FIXED_FIXTURE_TIME,
        restriction=DistributionRestriction.PUBLIC,
    )
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=1)
    assembler.add(artifact)
    snapshot = assembler.finalize(
        CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"fixture": True})
    )
    build = process_snapshot(connector, snapshot, store, observed_at=_FIXED_FIXTURE_TIME)
    destination = _publish_release(
        connector, build, output=args.output, schemas=args.schemas, generated_at=_FIXED_FIXTURE_TIME
    )
    print(json.dumps({"release": str(destination), "status": "published"}, sort_keys=True))
    return 0


def _crawl_dataset(args: argparse.Namespace) -> int:
    """Fetch a dataset's live source endpoint and publish a release from it.

    Requires ``metadata.yml``'s ``base_url`` to already be set to a confirmed publisher URL --
    this command never guesses one. Only the single-file case is handled; multi-part/paginated
    sources need a connector-specific acquisition loop, not yet wired here.
    """

    connector = load_connector(args.dataset)
    metadata = connector.metadata
    metadata.validate()
    if not metadata.base_url:
        raise ValueError(
            f"datasets/{args.dataset}/metadata.yml has no base_url configured. "
            "Confirm the current publisher URL and format from a primary source before "
            "enabling live acquisition, then set base_url explicitly."
        )

    conditional_headers: dict[str, str] = {}
    if args.if_none_match:
        conditional_headers["If-None-Match"] = args.if_none_match
    if args.if_modified_since:
        conditional_headers["If-Modified-Since"] = args.if_modified_since

    transport = HttpFetchTransport(timeout=args.timeout, max_retries=args.retries)
    response = transport.fetch(FetchRequest(url=metadata.base_url, headers=conditional_headers))

    if response.status == 304:
        print(
            json.dumps(
                {"dataset": metadata.key, "status": "not_modified", "url": metadata.base_url},
                sort_keys=True,
            )
        )
        return 0

    retrieved_at = datetime.now(UTC)
    store = LocalBlobStore(args.work / "capture_store")
    acquirer = Acquirer(store, crawler_version=__version__, parser_version=connector.parser.version)
    artifact = acquirer.capture_response(
        source_key=metadata.key,
        response=response,
        retrieved_at=retrieved_at,
        restriction=metadata.distribution_restriction,
    )
    assembler = SnapshotAssembler(metadata.key, expected_parts=1)
    assembler.add(artifact)
    snapshot = assembler.finalize(
        CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"http_status": response.status})
    )
    build = process_snapshot(connector, snapshot, store, observed_at=retrieved_at)
    destination = _publish_release(
        connector, build, output=args.output, schemas=args.schemas, generated_at=retrieved_at
    )
    print(
        json.dumps(
            {"dataset": metadata.key, "status": "published", "release": str(destination)},
            sort_keys=True,
        )
    )
    return 0


def _build_pep_release(args: argparse.Namespace) -> int:
    """Build a release from a PEP-shaped dataset's reviewed intake file.

    There is no live crawl for these sources: a human-maintained, dual-reviewed intake file
    *is* the artifact, not something fetched over HTTP. Only entries already marked
    ``state: PUBLISHED`` in the intake file are ever built into a release -- the parser
    enforces this, not this command.
    """

    connector = load_pep_connector(args.dataset)
    intake_path = args.intake or (
        _repository_root() / f"datasets/{args.dataset}/intake/current.yml"
    )
    body = intake_path.read_bytes()
    store = LocalBlobStore(args.work / "capture_store")
    acquirer = Acquirer(store, crawler_version=__version__, parser_version=connector.parser.version)
    retrieved_at = datetime.now(UTC)
    artifact = acquirer.capture_response(
        source_key=connector.metadata.key,
        response=FetchResponse(
            request_url=f"local-intake://{args.dataset}/{intake_path.name}",
            status=200,
            headers={"content-type": "application/yaml"},
            body=body,
        ),
        retrieved_at=retrieved_at,
        restriction=connector.metadata.distribution_restriction,
    )
    assembler = SnapshotAssembler(connector.metadata.key, expected_parts=1)
    assembler.add(artifact)
    snapshot = assembler.finalize(
        CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"intake_file": True})
    )
    build = process_pep_snapshot(connector, snapshot, store, observed_at=retrieved_at)
    destination = _publish_release(
        connector, build, output=args.output, schemas=args.schemas, generated_at=retrieved_at
    )
    print(
        json.dumps(
            {
                "dataset": connector.metadata.key,
                "status": "published",
                "release": str(destination),
                "published_assertions": len(build.pep_assertions),
            },
            sort_keys=True,
        )
    )
    return 0


def _generate_pep_review_package(args: argparse.Namespace) -> int:
    """Render a deterministic human-review Markdown package from a PEP-shaped dataset's
    current intake file -- see review_package.py's module docstring. Read-only with respect to
    the intake file itself.
    """
    connector = load_pep_connector(args.dataset)
    intake_path = args.intake or (
        _repository_root() / f"datasets/{args.dataset}/intake/current.yml"
    )
    document = build_review_package(args.dataset, intake_path, connector.metadata.publisher)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(document, encoding="utf-8")
        print(json.dumps({"dataset": args.dataset, "written_to": str(args.output)}, sort_keys=True))
    else:
        print(document)
    return 0


def _record_fixture(args: argparse.Namespace) -> int:
    """Capture one live response to disk for local fixture development.

    The output is a live capture and may contain real personal data (e.g. real sanctioned or
    PEP names); per docs/testing-and-evaluation.md it must never be committed as-is -- review
    it, replace real values with synthetic ones, and only the resulting synthetic file belongs
    under ``tests/fixtures/``.
    """

    connector = load_connector(args.dataset)
    url = args.url or connector.metadata.base_url
    if not url:
        raise ValueError(f"no --url given and datasets/{args.dataset}/metadata.yml has no base_url")
    transport = HttpFetchTransport(timeout=args.timeout, max_retries=args.retries)
    response = transport.fetch(FetchRequest(url=url, headers={}))

    args.output.mkdir(parents=True, exist_ok=True)
    body_path = args.output / args.filename
    body_path.write_bytes(response.body)
    manifest = {
        "recorded_from": url,
        "status": response.status,
        "sha256": hashlib.sha256(response.body).hexdigest(),
        "byte_length": len(response.body),
        "headers": response.headers,
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    (args.output / f"{args.filename}.manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "recorded": str(body_path),
                "warning": "live capture, not a synthetic fixture -- do not commit as-is",
            },
            sort_keys=True,
        )
    )
    return 0


def _validate_dataset(args: argparse.Namespace) -> int:
    metadata = SourceConfig.from_path(args.metadata)
    metadata.validate()
    print(json.dumps({"dataset": metadata.key, "status": "valid"}, sort_keys=True))
    return 0


def _iter_machine_dataset_keys(root: Path) -> list[str]:
    """Every `datasets/<key>/` directory that has a `metadata.yml` -- excludes non-dataset
    directories automatically, by the same criterion `load_connector` itself depends on.
    """
    keys = []
    for entry in sorted((root / "datasets").iterdir()):
        if entry.is_dir() and (entry / "metadata.yml").is_file():
            keys.append(entry.name)
    return keys


def _list_sources(args: argparse.Namespace) -> int:
    root = _repository_root()
    rows = []
    for key in _iter_machine_dataset_keys(root):
        metadata = SourceConfig.from_path(root / "datasets" / key / "metadata.yml")
        rows.append(
            {
                "source_key": metadata.key,
                "name": metadata.name,
                "publisher": metadata.publisher,
                "jurisdiction": metadata.jurisdiction,
                "category": metadata.category,
                "authority_tier": metadata.authority_tier,
                "official": metadata.official,
                "connector_type": metadata.connector_type,
                "schedule": metadata.schedule,
                "priority": metadata.priority,
                "enabled": metadata.enabled,
                "legal_basis": metadata.legal_basis,
                "freshness_slo_hours": metadata.freshness_slo_hours,
                "anomaly_threshold": metadata.anomaly_threshold,
                "distribution_restriction": metadata.distribution_restriction.value,
                "change_detection": metadata.change_detection,
                "base_url": metadata.base_url,
                "live_crawl_enabled": metadata.base_url is not None,
                "parser_version": metadata.parser_version,
            }
        )
    print(json.dumps(rows, sort_keys=True, indent=2))
    return 0


def _crawl(args: argparse.Namespace) -> int:
    root = _repository_root()
    run_store = CrawlRunStore(args.work / "runs")
    dataset_keys = (
        [key for key in _iter_machine_dataset_keys(root) if _has_live_endpoint(root, key)]
        if args.all
        else [args.dataset]
    )
    results = []
    exit_codes = []
    gate = _gate(args)
    for dataset_key in dataset_keys:
        # Connector isolation (docs/connectors.md): one broken source never takes down a
        # `--all` batch; run_source has already persisted its own terminal run record.
        result, code = _run_one(dataset_key, args, root, run_store, "cli", gate)
        results.append(result)
        exit_codes.append(code)
    print(json.dumps(results if args.all else results[0], sort_keys=True, indent=2 if args.all else None))
    _refresh_status(args.work)
    if not exit_codes:
        return 0
    # --all: report the single worst outcome as the process exit code (a scheduler wrapper
    # checks this to decide whether to alert; per-source detail is in the JSON above and in
    # each source's own run records, not lost by this aggregation).
    return max(exit_codes)


def _has_live_endpoint(root: Path, dataset_key: str) -> bool:
    metadata = SourceConfig.from_path(root / "datasets" / dataset_key / "metadata.yml")
    return metadata.enabled and metadata.base_url is not None


def _decision(metadata: SourceConfig, run_store: CrawlRunStore, now: datetime) -> Decision:
    """The planner's verdict for one source (scheduling.py): Ghana time, its window, its
    ready_by deadline and its interval, from its own run history."""
    runs = run_store.list_runs(metadata.key)
    last_started = datetime.fromisoformat(runs[0].started_at) if runs else None
    last_good = next((datetime.fromisoformat(r.started_at) for r in runs if r.healthy), None)
    assert metadata.timing is not None
    return decide(metadata.timing, last_started=last_started, last_good=last_good, now=now)


def _is_due(metadata: SourceConfig, run_store: CrawlRunStore, now: datetime) -> bool:
    return _decision(metadata, run_store, now).due


def _gate(args: argparse.Namespace) -> HostGate | None:
    return None if getattr(args, "no_traffic_gate", False) else HostGate(args.work / "hosts")


def _run_one(
    metadata_key: str, args: argparse.Namespace, root: Path, run_store: CrawlRunStore,
    trigger: str, gate: HostGate | None,
) -> tuple[dict[str, Any], int]:
    try:
        run = run_source(
            metadata_key,
            work=args.work,
            output=args.output,
            schemas=args.schemas,
            repository_root=root,
            run_store=run_store,
            trigger=trigger,
            timeout=args.timeout,
            retries=args.retries,
            gate=gate,
        )
    except RunAlreadyInProgress as exc:
        return {"dataset": metadata_key, "error": "RunAlreadyInProgress", "message": str(exc)}, 7
    except Exception as exc:  # noqa: BLE001 -- connector isolation (docs/connectors.md):
        # one broken source's unanticipated bug must never stop the rest of the due batch.
        return {"dataset": metadata_key, "error": type(exc).__name__, "message": sanitize_error(str(exc))}, 8
    result = {"dataset": metadata_key, "run_id": run.run_id, "state": run.state, "release_id": run.release_id}
    if run.error_code and run.state == "FETCH_FAILED":
        result["error_code"] = run.error_code
    return result, exit_code_for(run)


def _crawl_due(args: argparse.Namespace) -> int:
    """The `crawl-due` entry point a timer invokes (every 15 minutes, say): decide on Ghana time
    which enabled, live sources are due (scheduling.py), then crawl them with one queue per
    website -- sources on the same website run one after another at that website's pace,
    different websites run in parallel up to `traffic.yml`'s max_parallel_hosts. Entirely
    data-driven from `metadata.yml` and `traffic.yml`; never a hard-coded source list.
    """
    root = _repository_root()
    run_store = CrawlRunStore(args.work / "runs")
    now = datetime.now(UTC)
    candidates = [
        SourceConfig.from_path(root / "datasets" / key / "metadata.yml")
        for key in _iter_machine_dataset_keys(root)
    ]
    due = sorted(
        (
            metadata
            for metadata in candidates
            if metadata.enabled and metadata.base_url and _is_due(metadata, run_store, now)
        ),
        key=lambda metadata: metadata.priority,
    )
    gate = _gate(args)
    by_host: dict[str, list[SourceConfig]] = {}
    for metadata in due:
        assert metadata.base_url is not None
        by_host.setdefault(host_of(metadata.base_url), []).append(metadata)

    def run_host(sources: list[SourceConfig]) -> list[tuple[str, dict[str, Any], int]]:
        return [(m.key, *_run_one(m.key, args, root, run_store, "crawl-due", gate)) for m in sources]

    parallel = gate.config.max_parallel_hosts if gate is not None else 1
    outcomes: list[tuple[str, dict[str, Any], int]] = []
    if by_host:
        with ThreadPoolExecutor(max_workers=min(parallel, len(by_host))) as pool:
            for batch in pool.map(run_host, by_host.values()):
                outcomes.extend(batch)
    order = {metadata.key: index for index, metadata in enumerate(due)}
    outcomes.sort(key=lambda outcome: order[outcome[0]])
    results = [result for _, result, _ in outcomes]
    exit_codes = [code for _, _, code in outcomes]
    print(json.dumps({"due_count": len(due), "results": results}, sort_keys=True, indent=2))
    _refresh_status(args.work)  # also after a pass where nothing was due: the crawler is alive
    return max(exit_codes) if exit_codes else 0


def _crawl_plan(args: argparse.Namespace) -> int:
    """What `crawl-due` would do now, and why, without fetching anything."""
    root = _repository_root()
    run_store = CrawlRunStore(args.work / "runs")
    now = datetime.fromisoformat(args.at) if args.at else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    rows = []
    for key in _iter_machine_dataset_keys(root):
        metadata = SourceConfig.from_path(root / "datasets" / key / "metadata.yml")
        if not metadata.enabled or not metadata.base_url:
            rows.append({"dataset": key, "due": False, "reason": "disabled or no confirmed endpoint"})
            continue
        decision = _decision(metadata, run_store, now)
        rows.append(
            {
                "dataset": key,
                "website": host_of(metadata.base_url),
                "due": decision.due,
                "reason": decision.reason,
                "priority": metadata.priority,
            }
        )
    print(json.dumps({"ghana_time": now.astimezone(UTC).strftime("%Y-%m-%d %H:%M"), "sources": rows},
                     indent=2))
    return 0


def _refresh_status(work: Path) -> dict[str, Any]:
    """Writes `<work>/status.json` (crawler_status.py) for the screening engine's admin area."""
    root = _repository_root()
    sources = [SourceConfig.from_path(root / "datasets" / key / "metadata.yml")
               for key in _iter_machine_dataset_keys(root)]
    status = build_status(sources, CrawlRunStore(work / "runs"), HostGate(work / "hosts"))
    write_status(work, status)
    return status


def _status(args: argparse.Namespace) -> int:
    """The crawler's state at a glance; also written to <work>/status.json after every pass."""
    print(json.dumps(_refresh_status(args.work), indent=2, sort_keys=True))
    return 0


def _prune(args: argparse.Namespace) -> int:
    """Superseded releases and old downloaded originals (retention.py); a dry run by default."""
    from .retention import prune

    result = prune(args.work, args.output, keep_originals_days=args.keep_originals_days,
                   apply=args.apply)
    print(json.dumps({"applied": args.apply, **result.to_dict()}, indent=2, sort_keys=True))
    return 0


def _traffic_status(args: argparse.Namespace) -> int:
    """Per website: paused until, why, consecutive failures, last status, robots.txt state."""
    gate = HostGate(args.work / "hosts")
    print(json.dumps({"user_agent": gate.user_agent, "websites": gate.status()}, indent=2))
    return 0


def _survey(args: argparse.Namespace) -> int:
    """Check every lead once through the traffic gate (survey.py); resumable."""
    leads = read_leads(args.leads)
    if args.limit:
        leads = leads[: args.limit]
    survey = Survey(HostGate(args.work / "hosts"), args.out, timeout=args.timeout)
    try:
        result = survey.run(leads)
    except NetworkDown as exc:
        print(json.dumps({"error": "NetworkDown", "message": str(exc)}), file=sys.stderr)
        return 3
    result["table"] = str(args.out / "survey.csv")
    write_table(survey.results, args.leads, args.out / "survey.csv")
    print(json.dumps(result, indent=2))
    return 0


def _source_health(args: argparse.Namespace) -> int:
    """Per-source connector health: one broken source is visible on its own, never masked by
    -- or capable of hiding -- an unrelated source's success. See docs/connectors.md
    "Connector isolation".
    """
    root = _repository_root()
    run_store = CrawlRunStore(args.work / "runs")
    rows = []
    for key in _iter_machine_dataset_keys(root):
        metadata = SourceConfig.from_path(root / "datasets" / key / "metadata.yml")
        last = run_store.most_recent(key)
        rows.append(
            {
                "source_key": key,
                "enabled": metadata.enabled,
                "status": "NEVER_RUN" if last is None else ("HEALTHY" if last.healthy else "FAILED"),
                "last_run_id": last.run_id if last else None,
                "last_state": last.state if last else None,
                "last_finished_at": last.finished_at if last else None,
                "error_code": last.error_code if last else None,
                "error_message": last.error_message if last else None,
            }
        )
    print(json.dumps(rows, sort_keys=True, indent=2))
    return 0


def _list_runs(args: argparse.Namespace) -> int:
    run_store = CrawlRunStore(args.work / "runs")
    runs = run_store.list_runs(args.source)
    print(
        json.dumps(
            [
                {
                    "run_id": run.run_id,
                    "source_key": run.source_key,
                    "state": run.state,
                    "trigger": run.trigger,
                    "started_at": run.started_at,
                    "finished_at": run.finished_at,
                    "records_produced": run.records_produced,
                    "diff_summary": run.diff_summary,
                    "release_id": run.release_id,
                    "error_code": run.error_code,
                }
                for run in runs
            ],
            sort_keys=True,
            indent=2,
        )
    )
    return 0


def _inspect_run(args: argparse.Namespace) -> int:
    run_store = CrawlRunStore(args.work / "runs")
    if args.source:
        run = run_store.load(args.source, args.run_id)
    else:
        candidates = [run for run in run_store.list_runs() if run.run_id == args.run_id]
        if not candidates:
            raise ValueError(f"no run {args.run_id!r} found under {args.work / 'runs'}")
        run = candidates[0]
    print(json.dumps(run.to_dict(), sort_keys=True, indent=2))
    return 0


def _list_releases(args: argparse.Namespace) -> int:
    rows = []
    for entry in sorted(args.output.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            continue
        manifest = read_manifest(entry)
        if args.dataset and args.dataset not in {item["key"] for item in manifest["datasets"]}:
            continue
        rows.append(
            {
                "release_id": manifest["release_id"],
                "generated_at": manifest["generated_at"],
                "status": manifest["status"],
                "datasets": [item["key"] for item in manifest["datasets"]],
                "record_count": sum(int(item["record_count"]) for item in manifest["datasets"]),
                "crawler_revision": manifest["crawler_revision"],
                "path": str(entry),
            }
        )
    print(json.dumps(rows, sort_keys=True, indent=2))
    return 0


def _compare_releases(args: argparse.Namespace) -> int:
    old_rows = list(read_raw_records(args.old_release))
    new_rows = list(read_raw_records(args.new_release))
    delta = diff_raw_records(old_rows, new_rows)
    output: dict[str, object] = {
        "old_release": str(args.old_release),
        "new_release": str(args.new_release),
        "summary": delta.as_summary_dict(),
    }
    if args.detail:
        output["added"] = [{"record_type": kind, "source_record_id": key} for kind, key in delta.added]
        output["removed"] = [{"record_type": kind, "source_record_id": key} for kind, key in delta.removed]
        output["amended"] = [{"record_type": kind, "source_record_id": key} for kind, key in delta.amended]
    print(json.dumps(output, sort_keys=True, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    root = _repository_root()
    parser = argparse.ArgumentParser(prog="screening-crawler")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(required=True)

    validate = commands.add_parser(
        "validate-release",
        help="verify schema, checksums, counts, and provenance",
    )
    validate.add_argument("bundle", type=Path)
    validate.add_argument("--schemas", type=Path, default=root / "schemas")
    validate.set_defaults(handler=_validate_release)

    fixture = commands.add_parser(
        "build-fixture-release",
        help="build an offline synthetic UN release",
    )
    fixture.add_argument(
        "--fixture",
        type=Path,
        default=root / "tests/fixtures/un_sc_consolidated/synthetic.xml",
    )
    fixture.add_argument("--work", type=Path, required=True)
    fixture.add_argument("--output", type=Path, required=True)
    fixture.add_argument("--schemas", type=Path, default=root / "schemas")
    fixture.set_defaults(handler=_fixture_release)

    crawl = commands.add_parser(
        "crawl-dataset",
        help="fetch a dataset's confirmed live source endpoint and publish a release",
    )
    crawl.add_argument("dataset", help="dataset key, e.g. un_sc_consolidated")
    crawl.add_argument("--work", type=Path, required=True)
    crawl.add_argument("--output", type=Path, required=True)
    crawl.add_argument("--schemas", type=Path, default=root / "schemas")
    crawl.add_argument("--timeout", type=float, default=30.0)
    crawl.add_argument("--retries", type=int, default=3)
    crawl.add_argument("--if-none-match", dest="if_none_match", default=None)
    crawl.add_argument("--if-modified-since", dest="if_modified_since", default=None)
    crawl.set_defaults(handler=_crawl_dataset)

    pep = commands.add_parser(
        "build-pep-release",
        help="build a release from a PEP-shaped dataset's reviewed intake file",
    )
    pep.add_argument("dataset", help="dataset key, e.g. gh_parliament")
    pep.add_argument(
        "--intake", type=Path, default=None, help="defaults to datasets/<dataset>/intake/current.yml"
    )
    pep.add_argument("--work", type=Path, required=True)
    pep.add_argument("--output", type=Path, required=True)
    pep.add_argument("--schemas", type=Path, default=root / "schemas")
    pep.set_defaults(handler=_build_pep_release)

    review_package = commands.add_parser(
        "generate-pep-review-package",
        help="render a deterministic human-review Markdown package from a PEP-shaped dataset's intake file",
    )
    review_package.add_argument("dataset", help="dataset key, e.g. gh_article71")
    review_package.add_argument(
        "--intake", type=Path, default=None, help="defaults to datasets/<dataset>/intake/current.yml"
    )
    review_package.add_argument(
        "--output", type=Path, default=None, help="write to this path instead of stdout"
    )
    review_package.set_defaults(handler=_generate_pep_review_package)

    record = commands.add_parser(
        "record-fixture",
        help="capture a live response to disk for local fixture development",
    )
    record.add_argument("dataset", help="dataset key, e.g. un_sc_consolidated")
    record.add_argument("--url", default=None, help="override metadata.yml's base_url")
    record.add_argument("--output", type=Path, required=True)
    record.add_argument("--filename", default="capture.bin")
    record.add_argument("--timeout", type=float, default=30.0)
    record.add_argument("--retries", type=int, default=3)
    record.set_defaults(handler=_record_fixture)

    dataset = commands.add_parser(
        "validate-dataset",
        help="validate dataset metadata without acquisition",
    )
    dataset.add_argument("metadata", type=Path)
    dataset.set_defaults(handler=_validate_dataset)

    sources = commands.add_parser(
        "list-sources",
        help="list every machine-crawled dataset's registry metadata",
    )
    sources.set_defaults(handler=_list_sources)

    live_crawl = commands.add_parser(
        "crawl",
        help=(
            "orchestrated live crawl: acquire, parse/validate, diff against the dataset's "
            "previous release, gate on catastrophic change, and publish"
        ),
    )
    live_crawl.add_argument(
        "dataset", nargs="?", default=None, help="dataset key, e.g. un_sc_consolidated (omit with --all)"
    )
    live_crawl.add_argument(
        "--all", action="store_true", help="crawl every enabled dataset with a configured base_url"
    )
    live_crawl.add_argument("--work", type=Path, required=True)
    live_crawl.add_argument("--output", type=Path, required=True)
    live_crawl.add_argument("--schemas", type=Path, default=root / "schemas")
    live_crawl.add_argument("--timeout", type=float, default=30.0)
    live_crawl.add_argument("--retries", type=int, default=3)
    live_crawl.add_argument(
        "--no-traffic-gate",
        action="store_true",
        help="skip per-website pacing, robots.txt and back-off (local fixtures only)",
    )
    live_crawl.set_defaults(handler=_crawl)

    crawl_due = commands.add_parser(
        "crawl-due",
        help="crawl every enabled source whose schedule says it is due -- the cron/systemd entry point",
    )
    crawl_due.add_argument("--work", type=Path, required=True)
    crawl_due.add_argument("--output", type=Path, required=True)
    crawl_due.add_argument("--schemas", type=Path, default=root / "schemas")
    crawl_due.add_argument("--timeout", type=float, default=30.0)
    crawl_due.add_argument("--retries", type=int, default=3)
    crawl_due.add_argument(
        "--no-traffic-gate",
        action="store_true",
        help="skip per-website pacing, robots.txt and back-off (local fixtures only)",
    )
    crawl_due.set_defaults(handler=_crawl_due)

    plan = commands.add_parser(
        "crawl-plan", help="show which sources crawl-due would run now, and why (fetches nothing)"
    )
    plan.add_argument("--work", type=Path, required=True)
    plan.add_argument("--at", default=None, help="ISO time to plan for instead of now")
    plan.set_defaults(handler=_crawl_plan)

    status = commands.add_parser(
        "status", help="the crawler at a glance: each source's last run and each website's state"
    )
    status.add_argument("--work", type=Path, required=True)
    status.set_defaults(handler=_status)

    prune = commands.add_parser(
        "prune",
        help="remove superseded releases and old downloaded originals (a dry run without --apply)",
    )
    prune.add_argument("--work", type=Path, required=True)
    prune.add_argument("--output", type=Path, required=True)
    prune.add_argument("--keep-originals-days", type=int, default=90)
    prune.add_argument("--apply", action="store_true")
    prune.set_defaults(handler=_prune)

    traffic = commands.add_parser(
        "traffic-status", help="per website: paused, failures, robots.txt; and our User-Agent"
    )
    traffic.add_argument("--work", type=Path, required=True)
    traffic.set_defaults(handler=_traffic_status)

    survey = commands.add_parser(
        "survey", help="check each lead in a leads CSV once through the traffic gate (resumable)"
    )
    survey.add_argument("--leads", type=Path, required=True, help="CSV: lead_id, url, ...")
    survey.add_argument("--out", type=Path, required=True, help="private folder for results")
    survey.add_argument("--work", type=Path, required=True)
    survey.add_argument("--limit", type=int, default=0, help="survey only the first N leads")
    survey.add_argument("--timeout", type=float, default=20.0)
    survey.set_defaults(handler=_survey)

    health = commands.add_parser(
        "source-health", help="report HEALTHY/FAILED/NEVER_RUN per registered source"
    )
    health.add_argument("--work", type=Path, required=True)
    health.set_defaults(handler=_source_health)

    runs = commands.add_parser("list-runs", help="list recorded crawl runs")
    runs.add_argument("--work", type=Path, required=True)
    runs.add_argument("--source", default=None, help="restrict to one dataset key")
    runs.set_defaults(handler=_list_runs)

    inspect_run = commands.add_parser("inspect-run", help="show one crawl run's full record")
    inspect_run.add_argument("run_id")
    inspect_run.add_argument("--work", type=Path, required=True)
    inspect_run.add_argument("--source", default=None, help="dataset key, speeds up lookup")
    inspect_run.set_defaults(handler=_inspect_run)

    releases = commands.add_parser("list-releases", help="list published releases under an output root")
    releases.add_argument("--output", type=Path, required=True)
    releases.add_argument("--dataset", default=None, help="restrict to releases containing this dataset key")
    releases.set_defaults(handler=_list_releases)

    compare = commands.add_parser(
        "compare-releases", help="deterministic RawRecord-level diff between two release directories"
    )
    compare.add_argument("old_release", type=Path)
    compare.add_argument("new_release", type=Path)
    compare.add_argument("--detail", action="store_true", help="include per-record added/amended/removed rows")
    compare.set_defaults(handler=_compare_releases)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except Exception as exc:
        print(
            json.dumps({"error": type(exc).__name__, "message": str(exc)}),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
