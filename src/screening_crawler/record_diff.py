"""Release-to-release RawRecord comparison and the catastrophic-change gate.

Replaces the old FollowTheMoney-entity diff (`diff.py`, retired when projection moved to
screening-engine -- see docs/decisions/crawler-engine-boundary.md). Comparison now happens one
layer earlier, directly on RawRecords, keyed on `(record_type, source_record_id)` -- the
publisher-native identity every record already carries -- never on `event_id` (that is
snapshot-scoped by design, see `ids.source_record_id`, so it changes every crawl even when the
underlying record did not).

Memory: only `(key -> content_hash)` pairs are held for the previous release, not its full
`payload` bodies -- a dict entry per record, not a copy of the record. `tests/test_record_diff.py`
demonstrates this bound directly rather than asserting it in prose.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

RecordKey = tuple[str, str]


@dataclass(frozen=True, slots=True)
class RecordDelta:
    added: tuple[RecordKey, ...]
    amended: tuple[RecordKey, ...]
    removed: tuple[RecordKey, ...]
    unchanged_count: int

    @property
    def previous_count(self) -> int:
        return len(self.removed) + len(self.amended) + self.unchanged_count

    @property
    def new_count(self) -> int:
        return len(self.added) + len(self.amended) + self.unchanged_count

    def as_summary_dict(self) -> dict[str, Any]:
        previous = self.previous_count
        new = self.new_count
        return {
            "previous_record_count": previous,
            "new_record_count": new,
            "absolute_delta": new - previous,
            "percentage_delta": None if previous == 0 else round((new - previous) / previous, 6),
            "added": len(self.added),
            "amended": len(self.amended),
            "removed": len(self.removed),
            "unchanged": self.unchanged_count,
        }


def _index(rows: Iterable[Mapping[str, Any]]) -> dict[RecordKey, str]:
    """`(record_type, source_record_id) -> content_hash` only -- never the row itself.
    A raw_records.ndjson row also carries `payload`, which this never touches or retains.
    """
    return {(row["record_type"], row["source_record_id"]): row["content_hash"] for row in rows}


def diff_raw_records(
    previous_rows: Iterable[Mapping[str, Any]],
    current_rows: Iterable[Mapping[str, Any]],
) -> RecordDelta:
    previous = _index(previous_rows)
    current = _index(current_rows)
    previous_keys = set(previous)
    current_keys = set(current)

    added = tuple(sorted(current_keys - previous_keys))
    removed = tuple(sorted(previous_keys - current_keys))
    amended: list[RecordKey] = []
    unchanged_count = 0
    for key in sorted(previous_keys & current_keys):
        if previous[key] == current[key]:
            unchanged_count += 1
        else:
            amended.append(key)

    return RecordDelta(added=added, amended=tuple(amended), removed=removed, unchanged_count=unchanged_count)


class CatastrophicChangeDetected(Exception):
    """Raised by `evaluate_statistical_gate` when a release-to-release change exceeds the
    dataset's configured anomaly threshold. Not a `QuarantineRequired` (crawler.errors) --
    that hierarchy is for Layer 1/field-inventory findings; this is a release-level, post-diff
    gate the run engine assigns a distinct terminal state to (QUARANTINED).
    """


def evaluate_statistical_gate(
    delta: RecordDelta,
    *,
    anomaly_threshold: float,
    is_first_release: bool,
) -> None:
    """The "previous=700, new=12 must not publish" gate. A first-ever release for a dataset has
    no previous release to compare against -- nothing "catastrophic" to detect yet, so this is a
    deliberate bootstrap no-op, not an accidental divide-by-zero pass.
    """
    if is_first_release:
        return
    previous = delta.previous_count
    if previous == 0:
        return
    change = abs(delta.new_count - previous) / previous
    if change > anomaly_threshold:
        raise CatastrophicChangeDetected(
            f"record count changed by {change:.4f} (previous={previous}, "
            f"new={delta.new_count}) which exceeds anomaly_threshold={anomaly_threshold:.4f}"
        )
