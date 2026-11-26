"""prepare_for_run's anomaly_threshold_override: set only for the one-time roster-only ->
roster+profile+portrait transition, never for any other run.
"""

from __future__ import annotations

import json
from pathlib import Path

from datasets.gh_parliament.crawler import GhParliamentConnector


def _write_release(root: Path, release_id: str, rows: list[dict]) -> None:
    release_dir = root / release_id
    release_dir.mkdir(parents=True)
    manifest = {
        "release_id": release_id,
        "files": [{"path": "raw_records.ndjson", "role": "raw_records"}],
    }
    (release_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (release_dir / "raw_records.ndjson").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    pointers = root / ".pointers"
    pointers.mkdir(exist_ok=True)
    (pointers / "gh_parliament.json").write_text(
        json.dumps({"release_id": release_id}), encoding="utf-8"
    )


def _occupancy_row(member_id: str) -> dict:
    return {
        "record_type": "occupancy",
        "payload": {"member_id": member_id, "profile_url": f"https://x/?mp={member_id}"},
    }


def test_first_transition_to_enrichment_sets_a_generous_override(tmp_path: Path) -> None:
    _write_release(tmp_path, "release-1", [_occupancy_row("1"), _occupancy_row("2")])
    connector = GhParliamentConnector()
    connector.prepare_for_run(output_root=tmp_path)
    assert connector.enrichment_targets  # targets were discovered
    assert connector.anomaly_threshold_override == 10.0


def test_no_previous_release_leaves_the_default_threshold_untouched(tmp_path: Path) -> None:
    connector = GhParliamentConnector()
    connector.prepare_for_run(output_root=tmp_path)
    assert connector.enrichment_targets == ()
    assert connector.anomaly_threshold_override is None


def test_a_run_that_was_already_enriched_does_not_get_the_override_again(tmp_path: Path) -> None:
    _write_release(
        tmp_path,
        "release-1",
        [
            _occupancy_row("1"),
            {"record_type": "member_profile", "payload": {"member_id": "1"}},
        ],
    )
    connector = GhParliamentConnector()
    connector.prepare_for_run(output_root=tmp_path)
    assert connector.anomaly_threshold_override is None
