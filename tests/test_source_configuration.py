"""Every source's endpoint lives in its metadata.yml, nowhere else (docs/adding-a-source.md):
changing a source's URL is a configuration edit, never a code change."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

DATASETS = Path(__file__).resolve().parents[1] / "datasets"
SOURCES = sorted(p.parent for p in DATASETS.glob("*/metadata.yml"))


@pytest.mark.parametrize("source", SOURCES, ids=lambda p: p.name)
def test_the_configured_endpoint_is_not_repeated_in_code(source: Path) -> None:
    meta = yaml.safe_load((source / "metadata.yml").read_text())
    urls = [u for u in [meta.get("base_url"), *(meta.get("endpoints") or {}).values()] if u]
    if not urls:
        pytest.skip("no fetched endpoint (manual intake)")
    for module, url in ((m, u) for m in source.glob("*.py") for u in urls):
        code = "\n".join(line for line in module.read_text().splitlines()
                         if not line.lstrip().startswith("#"))
        assert f'"{url}"' not in code, (
            f"{module.relative_to(DATASETS)} repeats its metadata.yml base_url; read it from "
            "SourceConfig instead")


def test_every_source_declares_the_settings_the_scheduler_needs() -> None:
    for source in SOURCES:
        meta = yaml.safe_load((source / "metadata.yml").read_text())
        for key in ("key", "category", "authority_tier", "schedule", "priority", "enabled",
                    "change_detection", "connector_type"):
            assert key in meta, f"{source.name}/metadata.yml lacks {key}"
        assert meta["key"] == source.name
