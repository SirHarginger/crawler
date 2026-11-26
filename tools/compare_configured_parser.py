"""Compare a source's hand-written parser with its configured collector on a real artifact.

    .venv/bin/python tools/compare_configured_parser.py <dataset_key> <artifact_file>

Prints the parity summary as JSON (screening_crawler/collectors/parity.py) and exits 0 only when
nothing the hand-written parser produced is lost or changed. Run it on a captured artifact from
the blob store before removing a dataset's crawler.py
(docs/decisions/collectors-from-configuration.md, "Migration and evaluation").
"""

from __future__ import annotations

import importlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from screening_crawler.acquisition import Acquirer, FetchResponse, SnapshotAssembler
from screening_crawler.collectors.connector import build_parser
from screening_crawler.collectors.parity import compare
from screening_crawler.model import CompletenessEvidence, CompletenessKind, DistributionRestriction
from screening_crawler.storage import MemoryBlobStore


def main(key: str, artifact: Path) -> int:
    legacy = importlib.import_module(f"datasets.{key}.crawler").connector
    store = MemoryBlobStore()
    captured = Acquirer(
        store,
        crawler_version="parity",
        parser_version=legacy.parser.version,
        runtime_version="parity",
    ).capture_response(
        source_key=key,
        response=FetchResponse(
            request_url=f"file://{artifact.name}",
            status=200,
            headers={"content-type": "application/octet-stream"},
            body=artifact.read_bytes(),
        ),
        retrieved_at=datetime.now(UTC),
        restriction=DistributionRestriction.PUBLIC,
    )
    assembler = SnapshotAssembler(key, expected_parts=1)
    assembler.add(captured)
    snapshot = assembler.finalize(CompletenessEvidence(CompletenessKind.SINGLE_FILE, {"parity": True}))

    old = legacy.parser.parse(snapshot, store)
    new = build_parser(legacy.metadata).parse(snapshot, store)
    report = compare(old, new)
    print(json.dumps({"dataset": key, **report.summary()}, indent=2, ensure_ascii=False))
    return 0 if report.passes else 1


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1], Path(sys.argv[2])))
