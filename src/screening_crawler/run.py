"""The common live-crawler engine: run lifecycle/state, duplicate-run locking, conditional
HTTP reuse, raw artifact persistence, release-to-release diffing, statistical validation, and
release construction -- all wired together once here so that adding a new machine-crawled
source is "point a new connector/metadata.yml at this engine", not "reimplement a run loop".

State machine (module docstring, not enforced by an ORM/DB -- run records are plain JSON,
matching this repo's "no database driver in this repo" boundary):

    SCHEDULED -> FETCHING -> FETCHED -> PARSING -> DIFFING -> READY -> PUBLISHED
                          |-> UNCHANGED (304, terminal, no release built)
              -> FETCH_FAILED (terminal)
    FETCHED   -> PARSE_FAILED | VALIDATION_FAILED (terminal; `pipeline.process_snapshot`
                 performs extraction and field-inventory validation as one call, with no seam
                 this module could observe independently -- documented here, not pretended away)
    DIFFING   -> QUARANTINED (terminal; catastrophic release-over-release change)
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from . import __version__
from .acquisition import Acquirer, FetchRequest, FetchResponse, SnapshotAssembler
from .canonical import canonical_json_bytes
from .connectors import Connector, load_connector
from .errors import FetchError, QuarantineRequired
from .locking import run_lock
from .metering import TrafficMeter
from .model import CompletenessEvidence, CompletenessKind
from .pipeline import process_snapshot
from .record_diff import CatastrophicChangeDetected, diff_raw_records, evaluate_statistical_gate
from .release import ReleaseBuilder, ReleaseInput, ReleaseVersions
from .release_reader import dataset_entry, read_manifest, read_raw_records, read_release_pointer
from .storage import LocalBlobStore
from .traffic import HostGate
from .transport import HttpFetchTransport

RunState = Literal[
    "SCHEDULED",
    "FETCHING",
    "FETCHED",
    "UNCHANGED",
    "PARSING",
    "VALIDATING",
    "DIFFING",
    "READY",
    "PUBLISHED",
    "FETCH_FAILED",
    "PARSE_FAILED",
    "VALIDATION_FAILED",
    "QUARANTINED",
]

TERMINAL_STATES: frozenset[RunState] = frozenset(
    {"UNCHANGED", "PUBLISHED", "FETCH_FAILED", "PARSE_FAILED", "VALIDATION_FAILED", "QUARANTINED"}
)
FAILURE_STATES: frozenset[RunState] = frozenset(
    {"FETCH_FAILED", "PARSE_FAILED", "VALIDATION_FAILED", "QUARANTINED"}
)

# Deterministic process exit codes so a systemd timer/cron caller can distinguish success,
# unchanged, quarantine, and hard failure without parsing output. Never reuse 1 for more than
# one meaning.
EXIT_PUBLISHED = 0
EXIT_UNCHANGED = 0  # "nothing to do" is success, not failure, for a scheduled caller
EXIT_QUARANTINED = 3
EXIT_VALIDATION_FAILED = 4
EXIT_PARSE_FAILED = 5
EXIT_FETCH_FAILED = 6
EXIT_LOCKED = 7
EXIT_UNEXPECTED = 1


def exit_code_for(run: CrawlRun) -> int:
    return {
        "PUBLISHED": EXIT_PUBLISHED,
        "UNCHANGED": EXIT_UNCHANGED,
        "QUARANTINED": EXIT_QUARANTINED,
        "VALIDATION_FAILED": EXIT_VALIDATION_FAILED,
        "PARSE_FAILED": EXIT_PARSE_FAILED,
        "FETCH_FAILED": EXIT_FETCH_FAILED,
    }.get(run.state, EXIT_UNEXPECTED)


_SECRET_LIKE = re.compile(
    r"(?i)(token|sig|signature|authorization|password|secret|api[_-]?key)=[^&\s\"']+"
)


def sanitize_error(message: str, *, max_length: int = 500) -> str:
    """Strip query-string-embedded credentials (eu_fsf's base_url carries a `token=` query
    parameter; other sources may carry signed-URL `sig=`/`signature=` parameters) before a raw
    exception message is ever written to a run record. Bounded length so a pathological error
    can't blow up run-record storage.
    """
    redacted = _SECRET_LIKE.sub(r"\1=REDACTED", str(message))
    if len(redacted) > max_length:
        redacted = redacted[: max_length - 3] + "..."
    return redacted


@dataclass(slots=True)
class RunTransition:
    state: RunState
    at: str
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state, "at": self.at, "detail": self.detail}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunTransition:
        return cls(state=data["state"], at=data["at"], detail=data.get("detail"))


@dataclass(slots=True)
class CrawlRun:
    run_id: str
    source_key: str
    trigger: str
    started_at: str
    transitions: list[RunTransition] = field(default_factory=list)
    finished_at: str | None = None
    http_status: int | None = None
    etag: str | None = None
    last_modified: str | None = None
    content_type: str | None = None
    byte_size: int | None = None
    raw_sha256: str | None = None
    artifact_storage_key: str | None = None
    records_discovered: int | None = None
    records_produced: int | None = None
    warnings: list[str] = field(default_factory=list)
    validation_result: dict[str, Any] | None = None
    diff_summary: dict[str, Any] | None = None
    previous_release_id: str | None = None
    release_id: str | None = None
    # The SHA-256 of the published release's own on-disk manifest.json, hex-encoded -- computed
    # from the real bytes after ReleaseBuilder writes them, so screening-engine's ingestion
    # boundary can cross-check that a sidecar genuinely observed this release's real content,
    # not just that it claims a matching release_id.
    release_manifest_sha256: str | None = None
    parser_version: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    # metering.TrafficMeter.to_dict(): requests, bytes in and out, response codes, waiting time.
    traffic: dict[str, Any] | None = None

    @property
    def state(self) -> RunState:
        return self.transitions[-1].state if self.transitions else "SCHEDULED"

    @property
    def healthy(self) -> bool:
        """The connector-health signal `source-health` (cli.py) reports per source: the last
        run either succeeded or found nothing new -- never a failure/quarantine state."""
        return self.state in {"PUBLISHED", "UNCHANGED"}

    def transition(self, state: RunState, *, detail: str | None = None, now: datetime | None = None) -> None:
        self.transitions.append(RunTransition(state=state, at=(now or datetime.now(UTC)).isoformat(), detail=detail))

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "source_key": self.source_key,
            "trigger": self.trigger,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "state": self.state,
            "transitions": [t.to_dict() for t in self.transitions],
            "http_status": self.http_status,
            "etag": self.etag,
            "last_modified": self.last_modified,
            "content_type": self.content_type,
            "byte_size": self.byte_size,
            "raw_sha256": self.raw_sha256,
            "artifact_storage_key": self.artifact_storage_key,
            "records_discovered": self.records_discovered,
            "records_produced": self.records_produced,
            "warnings": self.warnings,
            "validation_result": self.validation_result,
            "diff_summary": self.diff_summary,
            "previous_release_id": self.previous_release_id,
            "release_id": self.release_id,
            "release_manifest_sha256": self.release_manifest_sha256,
            "parser_version": self.parser_version,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "traffic": self.traffic,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CrawlRun:
        run = cls(
            run_id=data["run_id"],
            source_key=data["source_key"],
            trigger=data["trigger"],
            started_at=data["started_at"],
            finished_at=data.get("finished_at"),
            http_status=data.get("http_status"),
            etag=data.get("etag"),
            last_modified=data.get("last_modified"),
            content_type=data.get("content_type"),
            byte_size=data.get("byte_size"),
            raw_sha256=data.get("raw_sha256"),
            artifact_storage_key=data.get("artifact_storage_key"),
            records_discovered=data.get("records_discovered"),
            records_produced=data.get("records_produced"),
            warnings=list(data.get("warnings", [])),
            validation_result=data.get("validation_result"),
            diff_summary=data.get("diff_summary"),
            previous_release_id=data.get("previous_release_id"),
            release_id=data.get("release_id"),
            release_manifest_sha256=data.get("release_manifest_sha256"),
            parser_version=data.get("parser_version"),
            error_code=data.get("error_code"),
            error_message=data.get("error_message"),
            traffic=data.get("traffic"),
        )
        run.transitions = [RunTransition.from_dict(t) for t in data.get("transitions", [])]
        return run


class CrawlRunStore:
    """Local JSON run-record persistence -- `runs/<source_key>/<run_id>.json`. This is the
    crawler's own operational history, independent of whether a run ever produces a release
    that crosses into screening-engine; a FETCH_FAILED run is never transferred anywhere
    (there is nothing to transfer), so it must remain inspectable here or nowhere at all.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def _dir(self, source_key: str) -> Path:
        return self.root / source_key

    def _path(self, source_key: str, run_id: str) -> Path:
        return self._dir(source_key) / f"{run_id}.json"

    def save(self, run: CrawlRun) -> None:
        directory = self._dir(run.source_key)
        directory.mkdir(parents=True, exist_ok=True)
        path = self._path(run.source_key, run.run_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_bytes(canonical_json_bytes(run.to_dict(), newline=True))
        tmp.replace(path)

    def load(self, source_key: str, run_id: str) -> CrawlRun:
        data = self._path(source_key, run_id).read_text(encoding="utf-8")
        return CrawlRun.from_dict(json.loads(data))

    def list_runs(self, source_key: str | None = None) -> list[CrawlRun]:
        runs: list[CrawlRun] = []
        sources = [source_key] if source_key else [p.name for p in self.root.iterdir() if p.is_dir()] if self.root.is_dir() else []
        for key in sources:
            directory = self._dir(key)
            if not directory.is_dir():
                continue
            for run_file in directory.glob("*.json"):
                runs.append(CrawlRun.from_dict(json.loads(run_file.read_text(encoding="utf-8"))))
        return sorted(runs, key=lambda r: r.started_at, reverse=True)

    def last_successful(self, source_key: str) -> CrawlRun | None:
        for run in self.list_runs(source_key):
            if run.state == "PUBLISHED":
                return run
        return None

    def most_recent(self, source_key: str) -> CrawlRun | None:
        runs = self.list_runs(source_key)
        return runs[0] if runs else None


def _release_pointer_path(output: Path, source_key: str) -> Path:
    return output / ".pointers" / f"{source_key}.json"


def _write_release_pointer(output: Path, source_key: str, release_dir: Path) -> None:
    pointer_dir = _release_pointer_path(output, source_key).parent
    pointer_dir.mkdir(parents=True, exist_ok=True)
    path = _release_pointer_path(output, source_key)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(canonical_json_bytes({"release_id": release_dir.name}, newline=True))
    tmp.replace(path)


def _git_revision(repository_root: Path) -> str:
    """The commit this crawler runs from, recorded in every release (crawler_revision). A
    container image has no git checkout and carries it in CRAWLER_REVISION instead."""
    import os
    import re
    import subprocess

    baked = os.environ.get("CRAWLER_REVISION", "")
    if baked:
        if not re.fullmatch(r"[0-9a-f]{7,64}", baked):
            raise RuntimeError("CRAWLER_REVISION must be 7-64 lowercase hex characters")
        return baked
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repository_root, capture_output=True, text=True, check=True, timeout=5
    )
    revision = result.stdout.strip()
    if not revision:
        raise RuntimeError("git rev-parse HEAD returned no revision")
    return revision


def run_source(
    dataset_key: str,
    *,
    work: Path,
    output: Path,
    schemas: Path,
    repository_root: Path,
    run_store: CrawlRunStore,
    trigger: str = "cli",
    timeout: float = 30.0,
    retries: int = 3,
    now: Callable[[], datetime] | None = None,
    gate: HostGate | None = None,
) -> CrawlRun:
    """Run one full crawl of `dataset_key` end to end: acquire, parse/validate, diff against
    the dataset's previous release, gate on catastrophic change, and -- only if every gate
    passes -- publish an immutable release. Returns the finished `CrawlRun` record (already
    persisted) whether the run succeeded, was unchanged, or failed/quarantined; raises only
    for a duplicate-run lock conflict or a genuinely unexpected bug (anything else is captured
    as a terminal run state instead of an exception -- a scheduler driving many sources must be
    able to move on to the next one; see `crawl-due`).
    """
    clock = now or (lambda: datetime.now(UTC))
    connector: Connector = load_connector(dataset_key)
    metadata = connector.metadata
    metadata.validate()
    if not metadata.enabled:
        raise ValueError(f"datasets/{dataset_key}/metadata.yml has enabled: false")
    if not metadata.base_url:
        raise ValueError(
            f"datasets/{dataset_key}/metadata.yml has no base_url configured; "
            "confirm the current publisher URL before enabling live acquisition."
        )

    run = CrawlRun(run_id=str(uuid.uuid4()), source_key=dataset_key, trigger=trigger, started_at=clock().isoformat())
    run.transition("SCHEDULED", now=clock())
    run_store.save(run)

    with run_lock(work / "locks", dataset_key):
        try:
            return _run_pipeline(
                run,
                connector=connector,
                work=work,
                output=output,
                schemas=schemas,
                repository_root=repository_root,
                run_store=run_store,
                timeout=timeout,
                retries=retries,
                clock=clock,
                gate=gate,
            )
        except Exception as exc:  # last-resort: an unanticipated bug, not a typed gate failure
            run.transition("VALIDATION_FAILED", detail=sanitize_error(str(exc)), now=clock())
            run.error_code = "UNEXPECTED_ERROR"
            run.error_message = sanitize_error(str(exc))
            run.finished_at = clock().isoformat()
            run_store.save(run)
            raise


def _run_pipeline(
    run: CrawlRun,
    *,
    connector: Connector,
    work: Path,
    output: Path,
    schemas: Path,
    repository_root: Path,
    run_store: CrawlRunStore,
    timeout: float,
    retries: int,
    clock: Callable[[], datetime],
    gate: HostGate | None = None,
) -> CrawlRun:
    metadata = connector.metadata
    assert metadata.base_url is not None

    previous_release_dir = read_release_pointer(output, metadata.key)
    previous_run = run_store.last_successful(metadata.key)

    # Optional, duck-typed extension point (same style as `acquisition_requests` below): a
    # connector that needs to know its own dataset's previously published release before
    # building its acquisition plan -- e.g. gh_parliament deriving this run's per-member
    # profile/portrait requests from the roster release already on disk, without any live
    # "discovery" fetch or change to this engine's one-shot acquisition_requests() call --
    # implements `prepare_for_run`. It is a plain local-disk read, never network I/O, so it
    # cannot introduce the kind of flakiness a live pre-fetch inside acquisition_requests()
    # would (see docs/decisions -- two-phase acquisition).
    prepare = getattr(connector, "prepare_for_run", None)
    if callable(prepare):
        prepare(output_root=output)

    run.transition("FETCHING", now=clock())
    run_store.save(run)

    # A collector that discovers what to fetch from what it fetches (an index page, then the
    # items it links; an API page, then the next) implements `acquire(fetch, work=...)` and
    # does its own fetching through the same gated transport, all within this one run
    # (collectors/pages.py). Everyone else declares a fixed plan, as before.
    dynamic_acquire = getattr(connector, "acquire", None)
    request_factory = getattr(connector, "acquisition_requests", None)
    requests: tuple[FetchRequest, ...] = (
        ()
        if callable(dynamic_acquire)
        else tuple(request_factory())
        if callable(request_factory)
        else (FetchRequest(url=metadata.base_url, headers={}),)
    )
    if not requests and not callable(dynamic_acquire):
        raise ValueError(f"{metadata.key}: acquisition plan must contain at least one request")

    conditional_headers: dict[str, str] = {}
    # A conditional 304 is only an unambiguous whole-source result for a single artifact.
    # Paginated sources are fetched in full so a mixed old/new page set can never be published.
    if len(requests) == 1 and metadata.change_detection == "etag_last_modified":
        if previous_run and previous_run.etag:
            conditional_headers["If-None-Match"] = previous_run.etag
        if previous_run and previous_run.last_modified:
            conditional_headers["If-Modified-Since"] = previous_run.last_modified

    meter = TrafficMeter()
    transport = HttpFetchTransport(
        timeout=timeout,
        max_retries=retries,
        jitter_seconds=metadata.request_pacing_seconds,
        gate=gate,
        meter=meter,
    )
    responses: list[FetchResponse] = []
    skipped_optional: list[str] = []
    try:
        if callable(dynamic_acquire):
            acquisition = dynamic_acquire(transport.fetch, work=work)
            responses = list(acquisition.responses)
            skipped_optional = list(acquisition.skipped)
            requests = tuple(FetchRequest(url=r.request_url, headers={}) for r in responses) + tuple(
                FetchRequest(url=url, headers={}, optional=True) for url in skipped_optional
            )
            if not responses:
                raise FetchError(f"{metadata.key}: the collector fetched nothing")
        for request in () if callable(dynamic_acquire) else requests:
            headers = {**request.headers, **conditional_headers}
            try:
                responses.append(
                    transport.fetch(FetchRequest(url=request.url, headers=headers))
                )
            except FetchError:
                if not request.optional:
                    raise
                skipped_optional.append(request.url)
    except FetchError as exc:
        run.traffic = meter.to_dict()
        run.transition("FETCH_FAILED", detail=sanitize_error(str(exc)), now=clock())
        # FETCH_FAILED, or why the website was not asked at all: HOST_PAUSED,
        # ROBOTS_DISALLOWED, ROBOTS_UNREACHABLE (errors.py; traffic.py).
        run.error_code = exc.code
        run.error_message = sanitize_error(str(exc))
        run.finished_at = clock().isoformat()
        run_store.save(run)
        return run

    run.traffic = meter.to_dict()
    response = responses[0]
    run.http_status = response.status
    run.etag = response.headers.get("etag") or response.headers.get("ETag")
    run.last_modified = response.headers.get("last-modified") or response.headers.get("Last-Modified")
    run.content_type = response.headers.get("content-type") or response.headers.get("Content-Type")

    if response.status == 304:
        run.transition("UNCHANGED", now=clock())
        run.finished_at = clock().isoformat()
        run_store.save(run)
        return run

    run.transition("FETCHED", now=clock())
    run.byte_size = sum(len(item.body) for item in responses)
    run_store.save(run)

    retrieved_at = clock()
    store = LocalBlobStore(work / "capture_store")
    acquirer = Acquirer(store, crawler_version=__version__, parser_version=connector.parser.version)
    artifacts = [
        acquirer.capture_response(
            source_key=metadata.key,
            response=item,
            retrieved_at=retrieved_at,
            restriction=metadata.distribution_restriction,
        )
        for item in responses
    ]
    run.raw_sha256 = hashlib.sha256(
        "".join(sorted(item.sha256 for item in artifacts)).encode("ascii")
    ).hexdigest()
    run.artifact_storage_key = artifacts[0].storage_key if len(artifacts) == 1 else None

    # Skipped optional fetches are not parts of the snapshot: completeness is judged on the
    # requests that were actually captured, and the skipped URLs are kept as evidence.
    skipped = set(skipped_optional)
    fetched_requests = [r for r in requests if r.url not in skipped]
    assembler = SnapshotAssembler(metadata.key, expected_parts=len(fetched_requests))
    for artifact in artifacts:
        assembler.add(artifact)
    details: dict[str, Any] = {
        "http_statuses": [item.status for item in responses],
        "expected_parts": len(fetched_requests),
        "received_parts": len(artifacts),
        "request_urls": [request.url for request in fetched_requests],
    }
    if skipped_optional:
        details["skipped_optional_urls"] = skipped_optional
    evidence = CompletenessEvidence(
        CompletenessKind.SINGLE_FILE
        if len(requests) == 1
        else CompletenessKind.DECLARED_PAGES_FETCHED,
        details,
    )
    snapshot = assembler.finalize(evidence)

    run.transition("PARSING", now=clock())
    run_store.save(run)

    previous_record_count: int | None = None
    if previous_release_dir is not None:
        try:
            previous_manifest = read_manifest(previous_release_dir)
            entry = dataset_entry(previous_manifest, metadata.key)
            if entry is not None:
                previous_record_count = int(entry["record_count"])
        except Exception:  # best-effort enrichment; never block a run over a stale pointer
            previous_record_count = None

    try:
        build = process_snapshot(
            connector,
            snapshot,
            store,
            observed_at=retrieved_at,
            previous_record_count=previous_record_count,
        )
    except QuarantineRequired as exc:
        run.transition("VALIDATION_FAILED", detail=sanitize_error(str(exc)), now=clock())
        run.error_code = "VALIDATION_FAILED"
        run.error_message = sanitize_error(str(exc))
        run.finished_at = clock().isoformat()
        run_store.save(run)
        return run
    except Exception as exc:
        run.transition("PARSE_FAILED", detail=sanitize_error(str(exc)), now=clock())
        run.error_code = "PARSE_FAILED"
        run.error_message = sanitize_error(str(exc))
        run.finished_at = clock().isoformat()
        run_store.save(run)
        return run

    run.records_discovered = len(build.source_records)
    run.records_produced = len(build.source_records)
    run.parser_version = connector.parser.version
    run.transition("VALIDATING", now=clock())
    run.validation_result = {
        "technical": {
            "http_statuses": [item.status for item in responses],
            "byte_size": run.byte_size,
            "raw_sha256": run.raw_sha256,
        },
        "structural": {"records_produced": run.records_produced},
        "field_coverage_quarantined": build.field_coverage.quarantined,
    }
    run_store.save(run)

    run.transition("DIFFING", now=clock())
    is_first_release = previous_release_dir is None
    previous_raw_records = read_raw_records(previous_release_dir) if previous_release_dir is not None else []
    current_raw_records = [
        {"record_type": record.record_kind, "source_record_id": record.publisher_native_key, "content_hash": record.content_sha256}
        for record in build.source_records
    ]
    delta = diff_raw_records(previous_raw_records, current_raw_records)
    run.diff_summary = delta.as_summary_dict()
    run.previous_release_id = previous_release_dir.name if previous_release_dir is not None else None
    run_store.save(run)

    # A byte-stable upstream that did NOT answer with a 304 -- every `content_hash` source
    # (which never sends a conditional request), and any `etag_last_modified` source whose
    # publisher ignores `If-None-Match` -- still parses successfully and diffs to "nothing
    # changed". That is UNCHANGED: the same terminal outcome as a real 304, and NOT a reason to
    # build a second immutable Release whose content-derived id already exists on disk (which
    # `ReleaseBuilder.build` rightly refuses, turning a healthy no-op into a spurious
    # VALIDATION_FAILED -- the Gate 8C.1 defect). The `unchanged_count > 0` guard keeps this
    # strictly separate from a source that returned nothing or whose record volume collapsed:
    # that produces `removed` entries (or is caught earlier by `validate_source` / the field
    # inventory / `evaluate_statistical_gate`) and never reaches this branch.
    # `previous_release_id` is already recorded above, so the prior release stays auditable.
    if (
        previous_release_dir is not None
        and not delta.added
        and not delta.amended
        and not delta.removed
        and delta.unchanged_count > 0
    ):
        run.transition("UNCHANGED", now=clock())
        run.finished_at = clock().isoformat()
        run_store.save(run)
        return run

    # Same connector-owned override pipeline.py's own volume-anomaly check honors (see its
    # docstring) -- a connector that already knows this run's record volume will legitimately
    # differ substantially (gh_parliament's one-time roster-only -> enriched transition) can
    # declare that once, for this run only, without weakening the default gate for every other
    # run or every other connector.
    anomaly_threshold = getattr(connector, "anomaly_threshold_override", None)
    anomaly_threshold = metadata.anomaly_threshold if anomaly_threshold is None else anomaly_threshold
    try:
        evaluate_statistical_gate(delta, anomaly_threshold=anomaly_threshold, is_first_release=is_first_release)
    except CatastrophicChangeDetected as exc:
        run.transition("QUARANTINED", detail=sanitize_error(str(exc)), now=clock())
        run.error_code = "QUARANTINED"
        run.error_message = sanitize_error(str(exc))
        run.finished_at = clock().isoformat()
        run_store.save(run)
        return run

    run.transition("READY", now=clock())
    run_store.save(run)

    release_input = ReleaseInput(
        datasets=(metadata,),
        snapshots=(build.snapshot,),
        source_records=build.source_records,
        field_coverages={metadata.key: build.field_coverage},
        pep_assertions=build.pep_assertions,
        crawl_run_id=run.run_id,
        media_store=store,
    )
    builder = ReleaseBuilder(
        schemas,
        ReleaseVersions(
            release_schema_version="2.0",
            crawler_version=__version__,
            crawler_revision=_git_revision(repository_root),
        ),
    )
    destination = builder.build(release_input, output_root=output, generated_at=retrieved_at)

    run.release_id = destination.name
    run.release_manifest_sha256 = hashlib.sha256(
        (destination / "manifest.json").read_bytes()
    ).hexdigest()
    run.transition("PUBLISHED", now=clock())
    run.finished_at = clock().isoformat()
    run_store.save(run)

    # Sidecar, not a manifest["files"] entry: informational operational provenance for
    # screening-engine's ingestion API, deliberately outside the strict, schema-validated,
    # checksummed release contract -- the release verifier never looks at it, so this cannot
    # break or even touch the release consumer.
    (destination / "crawl_run.json").write_bytes(canonical_json_bytes(run.to_dict(), newline=True))

    _write_release_pointer(output, metadata.key, destination)
    # A collector that remembers what it has already collected (so an old article is never
    # fetched twice) records it only now, once the release that holds it is published.
    after_publish = getattr(connector, "after_publish", None)
    if callable(after_publish):
        after_publish(build.source_records, work=work)
    return run
