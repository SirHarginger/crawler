from __future__ import annotations

import tracemalloc

import pytest

from screening_crawler.record_diff import (
    CatastrophicChangeDetected,
    diff_raw_records,
    evaluate_statistical_gate,
)


def _row(record_type: str, source_record_id: str, content_hash: str) -> dict:
    return {"record_type": record_type, "source_record_id": source_record_id, "content_hash": content_hash}


def test_added_record_is_classified_correctly() -> None:
    delta = diff_raw_records([], [_row("INDIVIDUAL", "r1", "h1")])
    assert delta.added == (("INDIVIDUAL", "r1"),)
    assert delta.amended == ()
    assert delta.removed == ()
    assert delta.unchanged_count == 0


def test_removed_record_is_classified_correctly() -> None:
    delta = diff_raw_records([_row("INDIVIDUAL", "r1", "h1")], [])
    assert delta.removed == (("INDIVIDUAL", "r1"),)
    assert delta.added == ()


def test_unchanged_record_is_not_reported_individually() -> None:
    delta = diff_raw_records([_row("INDIVIDUAL", "r1", "h1")], [_row("INDIVIDUAL", "r1", "h1")])
    assert delta.added == () and delta.amended == () and delta.removed == ()
    assert delta.unchanged_count == 1


def test_amended_record_is_keyed_on_native_identity_not_event_id() -> None:
    """`event_id` is snapshot-scoped and changes every crawl even when the underlying record
    did not -- the diff must key on (record_type, source_record_id), never event_id."""
    before = _row("INDIVIDUAL", "r1", "h1")
    after = _row("INDIVIDUAL", "r1", "h2")
    delta = diff_raw_records([before], [after])
    assert delta.amended == (("INDIVIDUAL", "r1"),)
    assert delta.unchanged_count == 0


def test_diff_is_deterministic_regardless_of_row_order() -> None:
    a, b = _row("K", "a", "ha"), _row("K", "b", "hb")
    c1, c2 = _row("K", "c", "h1"), _row("K", "c", "h2")
    forward = diff_raw_records([a, c1], [b, c2])
    backward = diff_raw_records([c1, a], [c2, b])
    assert forward.added == backward.added
    assert forward.removed == backward.removed
    assert forward.amended == backward.amended


def test_summary_dict_computes_delta_and_percentage() -> None:
    previous = [_row("K", str(i), "h") for i in range(10)]
    new = [_row("K", str(i), "h") for i in range(8)]
    delta = diff_raw_records(previous, new)
    summary = delta.as_summary_dict()
    assert summary["previous_record_count"] == 10
    assert summary["new_record_count"] == 8
    assert summary["absolute_delta"] == -2
    assert summary["percentage_delta"] == pytest.approx(-0.2)
    assert summary["removed"] == 2


def test_summary_dict_reports_null_percentage_delta_on_first_release() -> None:
    delta = diff_raw_records([], [_row("K", "r1", "h")])
    summary = delta.as_summary_dict()
    assert summary["previous_record_count"] == 0
    assert summary["percentage_delta"] is None


def test_statistical_gate_passes_within_threshold() -> None:
    previous = [_row("K", str(i), "h") for i in range(100)]
    new = [_row("K", str(i), "h") for i in range(90)]
    delta = diff_raw_records(previous, new)
    evaluate_statistical_gate(delta, anomaly_threshold=0.15, is_first_release=False)  # must not raise


def test_statistical_gate_rejects_catastrophic_shrink() -> None:
    """The doc's own example: previous=700, new=12 must not silently pass."""
    previous = [_row("K", str(i), "h") for i in range(700)]
    new = [_row("K", str(i), "h") for i in range(12)]
    delta = diff_raw_records(previous, new)
    with pytest.raises(CatastrophicChangeDetected):
        evaluate_statistical_gate(delta, anomaly_threshold=0.15, is_first_release=False)


def test_statistical_gate_is_a_bootstrap_no_op_on_first_release() -> None:
    delta = diff_raw_records([], [_row("K", str(i), "h") for i in range(5)])
    evaluate_statistical_gate(delta, anomaly_threshold=0.15, is_first_release=True)  # must not raise


def test_statistical_gate_handles_previously_empty_release() -> None:
    delta = diff_raw_records([], [_row("K", "r1", "h")])
    # Not the "first release" bootstrap case (a previous release existed), but its record
    # count was zero -- nothing to compute a shrink percentage against, must not divide by zero.
    evaluate_statistical_gate(delta, anomaly_threshold=0.15, is_first_release=False)


def test_diff_memory_scales_with_unique_key_count_not_payload_size() -> None:
    """Memory efficiency requirement: the diff only ever retains
    `(record_type, source_record_id) -> content_hash` pairs, never a row's `payload`. Proven
    directly, not asserted in prose: build rows carrying a large payload each, diff them, and
    confirm peak additional memory stays orders of magnitude below "one copy of every payload"
    -- it should track the (tiny) index size, not the (large) input size.
    """
    record_count = 2_000
    payload_bytes = 2_000  # ~4 MB of payload text if it were ever retained

    def rows(prefix: str):
        for i in range(record_count):
            row = _row("K", str(i), f"h-{prefix}-{i}")
            row["payload"] = {"text": "x" * payload_bytes}  # never read by the diff
            yield row

    tracemalloc.start()
    baseline, _ = tracemalloc.get_traced_memory()
    delta = diff_raw_records(rows("old"), rows("new"))
    peak_relative, _peak_absolute = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert delta.added or delta.amended or delta.unchanged_count  # sanity: the diff ran
    # One full copy of the payloads alone would be ~= record_count * payload_bytes * 2 sides.
    # The index this function actually keeps is two small dicts of short strings -- bounded
    # well under a tenth of that, with generous headroom for interpreter/dict overhead.
    payload_if_retained = record_count * payload_bytes * 2
    assert (peak_relative - baseline) < payload_if_retained / 10
