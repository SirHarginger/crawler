"""The crawler_revision every release records: the git commit, or CRAWLER_REVISION in a
container image (src/screening_crawler/run.py::_git_revision)."""

from __future__ import annotations

from pathlib import Path

import pytest

from screening_crawler.run import _git_revision


def test_a_container_revision_is_used_without_git(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CRAWLER_REVISION", "1006623f92ce421a7595ada94ef5a5a0bb95c5f8")
    assert _git_revision(tmp_path) == "1006623f92ce421a7595ada94ef5a5a0bb95c5f8"


def test_a_malformed_container_revision_is_refused(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CRAWLER_REVISION", "not-a-commit")
    with pytest.raises(RuntimeError, match="hex"):
        _git_revision(tmp_path)
