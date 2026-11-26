"""Record-by-record comparison of a hand-written parser and a configured collector.

The migration rule (docs/decisions/collectors-from-configuration.md): on the same artifact, the
configured source must produce the same records, or every difference must be data the
hand-written parser did not keep. `covers(old, new)` is that rule: everything the old record
holds is present and equal in the new one; anything extra is reported as newly kept data.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from ..canonical import sha256_json
from ..source import ParsedRecord


def missing_from(old: Any, new: Any, path: str = "$") -> list[str]:
    """Paths where `new` lacks or changes something `old` has. Empty means `new` covers `old`."""
    if isinstance(old, dict):
        if not isinstance(new, dict):
            return [f"{path}: was an object, now {type(new).__name__}"]
        problems: list[str] = []
        for name, value in old.items():
            if name not in new:
                problems.append(f"{path}.{name}: missing")
            else:
                problems.extend(missing_from(value, new[name], f"{path}.{name}"))
        return problems
    if isinstance(old, list):
        if not isinstance(new, list):
            return [f"{path}: was a list, now {type(new).__name__}"]
        if len(old) != len(new):
            return [f"{path}: {len(old)} items before, {len(new)} now"]
        problems = []
        for index, (before, after) in enumerate(zip(old, new, strict=True)):
            problems.extend(missing_from(before, after, f"{path}[{index}]"))
        return problems
    if isinstance(new, list) and new and new[0] == old:
        # A field the publisher can repeat is now always a list; the old single value is its
        # first item, so nothing was lost (any further items are newly kept data).
        return []
    return [] if old == new else [f"{path}: {old!r} became {new!r}"]


def added_in(old: Any, new: Any, path: str = "$") -> list[str]:
    """Paths `new` holds that `old` did not: data the old parser did not keep."""
    if isinstance(new, list) and not isinstance(old, list | dict) and new and new[0] == old:
        return [f"{path}[] (now a list)"] + ([f"{path}[] (further items)"] if len(new) > 1 else [])
    if isinstance(new, dict) and isinstance(old, dict):
        added: list[str] = []
        for name, value in new.items():
            if name not in old:
                added.append(f"{path}.{name}")
            else:
                added.extend(added_in(old[name], value, f"{path}.{name}"))
        return added
    if isinstance(new, list) and isinstance(old, list) and len(new) == len(old):
        added = []
        for before, after in zip(old, new, strict=True):
            added.extend(added_in(before, after, f"{path}[]"))
        return added
    return []


@dataclass
class ParityReport:
    old_count: int
    new_count: int
    identical: int = 0
    covered_with_additions: int = 0
    only_in_old: list[str] = field(default_factory=list)
    only_in_new: list[str] = field(default_factory=list)
    kind_or_locator_changed: list[str] = field(default_factory=list)
    lost: dict[str, list[str]] = field(default_factory=dict)
    added_paths: Counter[str] = field(default_factory=Counter)

    @property
    def passes(self) -> bool:
        """True when nothing the old parser produced is lost or changed."""
        return not (self.only_in_old or self.only_in_new or self.kind_or_locator_changed or self.lost)

    def summary(self) -> dict[str, Any]:
        return {
            "passes": self.passes,
            "records_before": self.old_count,
            "records_now": self.new_count,
            "identical": self.identical,
            "same_plus_newly_kept_data": self.covered_with_additions,
            "only_before": self.only_in_old[:20],
            "only_now": self.only_in_new[:20],
            "kind_or_locator_changed": self.kind_or_locator_changed[:20],
            "lost_or_changed": dict(list(self.lost.items())[:20]),
            "newly_kept_paths": dict(self.added_paths.most_common(40)),
        }


def compare(old: list[ParsedRecord], new: list[ParsedRecord]) -> ParityReport:
    before = {(r.record_kind, r.publisher_native_key): r for r in old}
    after = {(r.record_kind, r.publisher_native_key): r for r in new}
    report = ParityReport(old_count=len(old), new_count=len(new))
    # A record whose kind changed shows up as missing on one side and new on the other; match by
    # native key alone to report it as a kind change instead.
    by_key_after = {r.publisher_native_key: r for r in new}
    for key, record in before.items():
        other = after.get(key)
        if other is None:
            moved = by_key_after.get(record.publisher_native_key)
            if moved is not None:
                report.kind_or_locator_changed.append(
                    f"{record.publisher_native_key}: kind {record.record_kind!r} -> {moved.record_kind!r}"
                )
            else:
                report.only_in_old.append(f"{record.record_kind}/{record.publisher_native_key}")
            continue
        if record.locator != other.locator:
            report.kind_or_locator_changed.append(
                f"{record.publisher_native_key}: locator {record.locator!r} -> {other.locator!r}"
            )
        if sha256_json(record.native) == sha256_json(other.native):
            report.identical += 1
            continue
        lost = missing_from(record.native, other.native)
        if lost:
            report.lost[f"{record.record_kind}/{record.publisher_native_key}"] = lost[:10]
            continue
        report.covered_with_additions += 1
        report.added_paths.update(added_in(record.native, other.native))
    old_keys = {r.publisher_native_key for r in old}
    report.only_in_new = [
        f"{r.record_kind}/{r.publisher_native_key}"
        for k, r in after.items()
        if k not in before and r.publisher_native_key not in old_keys
    ]
    return report
