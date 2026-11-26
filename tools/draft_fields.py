"""Draft a `fields.yml` for a configured source from what it really publishes.

    .venv/bin/python tools/draft_fields.py <dataset_key> --work <work dir>

Collects the source once, live, through the traffic gate (per-website pace, robots.txt), parses
it with its configured collector, and writes `datasets/<key>/fields.yml.draft`: every observed
field path with its observed type, cardinality and coverage, disposition `retained`. A draft is
a starting point for the reviewed field inventory (docs/field-inventory.md), never a
substitute: rename it to fields.yml only after reviewing every path, and add `known_values`,
`required` and `safety_critical` where the publisher's meaning warrants them.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from screening_crawler.acquisition import Acquirer, SnapshotAssembler
from screening_crawler.collectors.connector import connector_for
from screening_crawler.field_inventory import _flatten, _value_type
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.storage import MemoryBlobStore
from screening_crawler.traffic import HostGate
from screening_crawler.transport import HttpFetchTransport

ROOT = Path(__file__).resolve().parents[1]


def draft(key: str, work: Path) -> dict[str, Any]:
    root = ROOT / "datasets" / key
    connector = connector_for(root)
    transport = HttpFetchTransport(gate=HostGate(work / "hosts"), max_retries=2)
    acquisition = connector.acquire(transport.fetch, work=work / "draft")  # type: ignore[attr-defined]
    store = MemoryBlobStore()
    acquirer = Acquirer(store, crawler_version="draft", parser_version=connector.parser.version)
    assembler = SnapshotAssembler(key, expected_parts=len(acquisition.responses))
    for response in acquisition.responses:
        assembler.add(acquirer.capture_response(
            source_key=key, response=response, retrieved_at=datetime.now(UTC),
            restriction=DistributionRestriction.PUBLIC,
        ))
    snapshot = assembler.finalize(CompletenessEvidence(CompletenessKind.DECLARED_PAGES_FETCHED, {"draft": True}))
    records = connector.parser.parse(snapshot, store)
    per_record = [_flatten(record.native) for record in records]
    kinds = [record.record_kind for record in records]
    paths: dict[str, dict[str, Any]] = {}
    for path in sorted({p for flat in per_record for p in flat}):
        holders = [i for i, flat in enumerate(per_record) if path in flat]
        holder_kinds = sorted({kinds[i] for i in holders})
        scope = [i for i, kind in enumerate(kinds) if kind in holder_kinds]
        types = Counter(_value_type(v) for i in holders for v in per_record[i][path])
        counts = [len(per_record[i].get(path, [])) for i in scope]
        rule: dict[str, Any] = {
            "expected_type": types.most_common(1)[0][0] if types else "string",
            "cardinality": {"min": 0, "max": max(max(counts, default=1) * 2, 1)},
            "required": False,
            "disposition": "retained",
            "reason": "Kept as published by the configured collector; not yet mapped by the engine (draft, review before use).",
            "coverage": {"min": 0.0, "max": 1.0},
        }
        if len(holder_kinds) < len(set(kinds)):
            rule["record_kinds"] = holder_kinds
        paths[path] = rule
    summary: defaultdict[str, int] = defaultdict(int)
    for kind in kinds:
        summary[kind] += 1
    print(f"{key}: {len(acquisition.responses)} pages fetched, {len(acquisition.skipped)} skipped, "
          f"records {dict(summary)}, {len(paths)} field paths")
    return {"version": f"{key}-fields-draft-v1", "fields": paths}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dataset_key")
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()
    document = draft(args.dataset_key, args.work)
    target = ROOT / "datasets" / args.dataset_key / "fields.yml.draft"
    target.write_text(yaml.safe_dump(document, sort_keys=False, width=100), encoding="utf-8")
    print(f"wrote {target.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
