"""The Source Registry: one `SourceConfig` per publisher, and the `Connector` contract every
dataset package's module-level `connector` satisfies.

This is the "add a source without rewriting the crawler" promise made concrete: `crawl-due`
(cli.py) and every other entry point discovers what to run entirely from `SourceConfig` plus
`datasets/<key>/metadata.yml` -- never from a hard-coded list of dataset keys.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import yaml

from .collectors.settings import CollectorSettings, parse_settings
from .field_inventory import FieldInventory
from .model import DistributionRestriction, Snapshot, SourceRecord
from .scheduling import Timing, parse_timing
from .source import SourceParser
from .storage import BlobStore

CATEGORIES = frozenset(
    {
        "sanctions",
        "pep_official",
        "public_office",
        "government_release",
        "regulatory",
        "news",
        "foreign_pep",
    }
)
CONNECTOR_TYPES = frozenset({"xml", "html", "rss", "json", "csv", "pdf", "custom"})
CHANGE_DETECTION_KINDS = frozenset({"etag_last_modified", "content_hash", "manual"})

# The one deterministic trust rule this repository enforces: only a source whose publisher
# itself is the authority for the fact (a government, court, regulator, or official sanctions
# publisher) can make a canonical claim on its own say-so. Everything else -- however
# reliable -- can only ever support a claim, never establish one; screening-engine's PEP
# classification policy (docs/decisions/pep-sanctions-separation.md) depends on this exact
# rule and reads it from `SourceConfig.authority_tier` via the release manifest, not by
# re-deriving trust from the publisher name itself.
AUTHORITY_TIERS = frozenset({"AUTHORITATIVE", "RELIABLE_MEDIA", "OPEN_DATA", "UNVERIFIED"})


@dataclass(frozen=True, slots=True)
class SourceConfig:
    key: str
    name: str
    publisher: str
    jurisdiction: str
    category: str
    legal_basis: str
    distribution_restriction: DistributionRestriction
    redistribution_basis: str
    dataset_scope: str
    connector_type: str
    schedule: str
    priority: int
    enabled: bool
    authority_tier: str
    official: bool
    change_detection: str
    freshness_slo_hours: int
    anomaly_threshold: float
    parser_version: str
    base_url: str | None
    expected_content_type: str | None
    # Politeness delay upper bound (seconds) applied per HTTP request; see
    # `transport.HttpFetchTransport.jitter_seconds`. Zero for every source that hasn't opted
    # in -- only a source whose acquisition plan grows well beyond a handful of requests
    # (e.g. gh_parliament's per-member profile/portrait fetches) needs this.
    request_pacing_seconds: float = 0.0
    # Further named URLs a source fetches beyond base_url (a second roster page, an API the
    # parser follows). Configuration, like base_url: no endpoint is written into crawler code
    # (tests/test_source_configuration.py holds that).
    endpoints: dict[str, str] = field(default_factory=dict)
    # The `acquire`/`extract` sections (docs/decisions/collectors-from-configuration.md),
    # schema-checked on load. None for a source that still has only a hand-written crawler.py.
    collector: CollectorSettings | None = None
    # `schedule` parsed for the planner (scheduling.py): Ghana time, windows, ready_by.
    # `schedule` above stays the human-readable label.
    timing: Timing | None = None

    @classmethod
    def from_path(cls, path: Path) -> SourceConfig:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        collector = None
        if "acquire" in raw or "extract" in raw:
            collector = parse_settings(raw.get("acquire") or {}, raw.get("extract") or {})
        timing = parse_timing(raw["schedule"])
        return cls(
            key=str(raw["key"]),
            name=str(raw["name"]),
            publisher=str(raw["publisher"]),
            jurisdiction=str(raw["jurisdiction"]),
            category=str(raw["category"]),
            legal_basis=str(raw["legal_basis"]),
            distribution_restriction=DistributionRestriction(raw["distribution_restriction"]),
            redistribution_basis=str(raw["redistribution_basis"]),
            dataset_scope=str(raw["dataset_scope"]),
            connector_type=str(raw["connector_type"]),
            schedule=timing.label,
            priority=int(raw.get("priority", 100)),
            enabled=bool(raw.get("enabled", True)),
            authority_tier=str(raw["authority_tier"]),
            official=bool(raw["official"]),
            change_detection=str(raw["change_detection"]),
            freshness_slo_hours=int(raw["freshness_slo_hours"]),
            anomaly_threshold=float(raw["anomaly_threshold"]),
            parser_version=str(raw["parser_version"]),
            base_url=raw.get("base_url"),
            expected_content_type=raw.get("expected_content_type"),
            request_pacing_seconds=float(raw.get("request_pacing_seconds", 0.0)),
            endpoints={str(k): str(v) for k, v in (raw.get("endpoints") or {}).items()},
            collector=collector,
            timing=timing,
        )

    def validate(self) -> None:
        if self.legal_basis not in {"binding", "contractual", "informational"}:
            raise ValueError("unsupported legal basis")
        if self.category not in CATEGORIES:
            raise ValueError(f"unsupported category; must be one of {sorted(CATEGORIES)}")
        if self.connector_type not in CONNECTOR_TYPES:
            raise ValueError(f"unsupported connector_type; must be one of {sorted(CONNECTOR_TYPES)}")
        if self.change_detection not in CHANGE_DETECTION_KINDS:
            raise ValueError(
                f"unsupported change_detection; must be one of {sorted(CHANGE_DETECTION_KINDS)}"
            )
        if self.authority_tier not in AUTHORITY_TIERS:
            raise ValueError(f"unsupported authority_tier; must be one of {sorted(AUTHORITY_TIERS)}")
        if not 0 <= self.anomaly_threshold <= 1:
            raise ValueError("anomaly threshold must be between zero and one")
        for name, url in self.endpoints.items():
            if not url.startswith("https://"):
                raise ValueError(f"endpoint {name!r} must be an https URL")

    @property
    def can_establish_canonical_fact(self) -> bool:
        """The one rule docs/decisions/pep-sanctions-separation.md depends on: news and open
        data can support a claim about a person, never independently establish one."""
        return self.authority_tier == "AUTHORITATIVE"


class Connector(Protocol):
    """Structural contract every dataset package's module-level ``connector`` satisfies.

    Members are read-only properties, not plain attributes: a concrete connector's more
    specific attribute types (e.g. its own parser subclass) would otherwise fail strict
    mypy's invariant matching for a plain-attribute Protocol member.
    """

    @property
    def metadata(self) -> SourceConfig: ...
    @property
    def parser(self) -> SourceParser: ...
    @property
    def inventory(self) -> FieldInventory: ...

    def validate_source(self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore) -> list[str]: ...


def _configured_root(key: str) -> Path | None:
    """The dataset directory when `key` is read by a reusable collector: a metadata.yml naming
    one, and either no hand-written crawler.py or `acquire.replaces_crawler_py: true` (the
    crawler.py is then left on disk, unused, for its owner to remove)."""
    import datasets

    root = Path(next(iter(datasets.__path__))) / key
    metadata = root / "metadata.yml"
    if not metadata.exists():
        return None
    acquire = (yaml.safe_load(metadata.read_text(encoding="utf-8")) or {}).get("acquire") or {}
    if acquire.get("collector") in (None, "custom"):
        return None
    if (root / "crawler.py").exists() and not acquire.get("replaces_crawler_py"):
        return None
    return root


def load_connector(key: str) -> Connector:
    """Import ``datasets.<key>.crawler`` and return its module-level ``connector``.

    Routing every dataset key through this one lookup means adding a source never requires a
    change here -- only a new ``datasets/<key>/`` package (see docs/adding-a-source.md).
    """
    module_name = f"datasets.{key}.crawler"
    configured = _configured_root(key)
    if configured is not None:
        # A source read by a reusable collector (docs/decisions/collectors-from-configuration.md).
        from .collectors.connector import connector_for

        return connector_for(configured)
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        raise ValueError(f"no dataset package registered for {key!r}") from exc
    try:
        connector: Connector = module.connector
    except AttributeError as exc:
        raise ValueError(f"{module_name} does not expose a 'connector'") from exc
    if connector.metadata.key != key:
        raise ValueError(
            f"{module_name}.connector.metadata.key is {connector.metadata.key!r}, expected {key!r}"
        )
    return connector
