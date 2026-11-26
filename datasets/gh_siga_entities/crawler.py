"""SIGA Specified Entities Directory -- Ghana's state-owned enterprises, joint-venture companies
and other state entities, each with the chief executive SIGA names for it.

The State Interests and Governance Authority (SIGA, Act 990) is the statutory body that oversees
Ghana's specified entities. Its directory (https://siga.gov.gh/entities/) gives every entity a
page with structured fields: name, chief executive, sector, entity type (SOE, JVC or OSE) and
website. That makes SIGA the official source for who leads each public enterprise now.

Two-phase acquisition, one connector (the pattern datasets/gh_3news_news/ uses):

  run 1    the entity sitemap -> one `specified_entity_ref` record per entity page
  run 2+   the sitemap again, plus every entity page the previous release listed ->
           one `specified_entity` record per page that names its fields

What this source is not: a history. The directory states the CURRENT chief executive only, with
no appointment dates; a name that disappears from a later fetch is a change SIGA published, not
an end date. Board membership is not published per entity. No classification, identity
resolution or PEP assessment happens here (docs/architecture.md's boundary).
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

from screening_crawler.acquisition import FetchRequest
from screening_crawler.connectors import SourceConfig
from screening_crawler.errors import QuarantineRequired
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.release_reader import read_raw_records, read_release_pointer
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent
# The endpoint is configuration: metadata.yml's base_url, read once here (docs/adding-a-source.md).
SITEMAP_URL = SourceConfig.from_path(ROOT / "metadata.yml").base_url or ""

_ENTITY_URL = re.compile(r"^https://siga\.gov\.gh/entity/[a-z0-9][a-z0-9-]*/$")
_MAX_SITEMAP_BYTES = 2_000_000
_MAX_PAGE_BYTES = 3_000_000
_MAX_ENTITIES = 400
_SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
_HEADING = re.compile(r"(?s)<h2[^>]*elementor-heading-title[^>]*>(.*?)</h2>")
_WEBSITE = re.compile(r'(?s)<strong>\s*Website:\s*</strong>\s*<a href="(https?://[^"]+)"')
_TITLE = re.compile(r"(?s)<title>(.*?)</title>")
_ENTITY_TYPES = {"SOE", "JVC", "OSE"}


def _text(raw: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", raw)).split())


def extract_entity_urls(body: bytes) -> list[str]:
    """Entity page URLs from the WordPress entity sitemap, in sitemap order."""
    if b"<!DOCTYPE" in body[:1000].upper():
        raise QuarantineRequired("SIGA sitemap carries a DOCTYPE; refusing to parse it")
    root = ElementTree.fromstring(body)
    urls = []
    for loc in root.iter(f"{_SITEMAP_NS}loc"):
        url = (loc.text or "").strip()
        if _ENTITY_URL.fullmatch(url) and url not in urls:
            urls.append(url)
    return urls


def parse_entity_page(page: str, *, url: str) -> dict[str, Any] | None:
    """The fields SIGA publishes for one entity, or None when the page names no entity.
    Only published values are recorded: an absent field stays absent."""
    title = _TITLE.search(page)
    name = _text(title.group(1)).split(" – State Interests", 1)[0].strip() if title else ""
    if not name:
        return None
    fields: dict[str, str] = {}
    for heading in _HEADING.findall(page):
        label, _, value = _text(heading).partition(":")
        if value.strip():
            fields[label.strip().casefold()] = value.strip()
    native: dict[str, Any] = {
        "entity_url": url,
        "entity_key": url.rstrip("/").rsplit("/", 1)[1],
        "name": name,
    }
    if fields.get("ceo"):
        native["chief_executive"] = fields["ceo"]
    if fields.get("sector"):
        native["sector"] = fields["sector"]
    entity_type = fields.get("entity type", "").upper()
    if entity_type in _ENTITY_TYPES:
        native["entity_type"] = entity_type
    website = _WEBSITE.search(page)
    if website:
        native["website"] = website.group(1)
    return native


class GhSigaEntitiesParserV1:
    version = "gh-siga-entities-html-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        refs: list[ParsedRecord] = []
        entities: list[ParsedRecord] = []
        saw_sitemap = False
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            if artifact.request_url == SITEMAP_URL:
                if len(body) > _MAX_SITEMAP_BYTES:
                    raise QuarantineRequired(f"SIGA sitemap is implausibly large ({len(body)})")
                saw_sitemap = True
                for rank, url in enumerate(extract_entity_urls(body)):
                    refs.append(ParsedRecord(
                        record_kind="specified_entity_ref",
                        publisher_native_key=url,
                        locator=f"SIGA entity sitemap -> {url}",
                        native={"entity_url": url, "discovery_rank": rank},
                        artifact_ids=(artifact.id,),
                    ))
                continue
            if len(body) > _MAX_PAGE_BYTES:
                raise QuarantineRequired(
                    f"SIGA entity page {artifact.request_url} is implausibly large")
            native = parse_entity_page(body.decode("utf-8", errors="replace"),
                                       url=artifact.request_url)
            if native is None:
                continue
            entities.append(ParsedRecord(
                record_kind="specified_entity",
                publisher_native_key=native["entity_url"],
                locator=f"SIGA Specified Entities Directory page {native['entity_url']}",
                native=native,
                artifact_ids=(artifact.id,),
            ))
        if not saw_sitemap:
            raise QuarantineRequired("SIGA snapshot contained no entity sitemap")
        fetched = {r.publisher_native_key for r in entities}
        return [r for r in refs if r.publisher_native_key not in fetched] + entities


def _previous_entity_urls(output_root: Path) -> tuple[str, ...]:
    """Entity page URLs from this source's last published release, read off local disk."""
    release = read_release_pointer(output_root, "gh_siga_entities")
    if release is None:
        return ()
    try:
        rows = list(read_raw_records(release))
    except Exception:  # noqa: BLE001 -- a stale pointer never blocks discovery
        return ()
    urls = [str((row.get("payload") or {}).get("entity_url")) for row in rows
            if row.get("record_type") in ("specified_entity_ref", "specified_entity")]
    return tuple(sorted({u for u in urls if _ENTITY_URL.fullmatch(u)}))[:_MAX_ENTITIES]


class GhSigaEntitiesConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GhSigaEntitiesParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")
        self.entity_targets: tuple[str, ...] = ()
        self.anomaly_threshold_override: float | None = None

    def prepare_for_run(self, *, output_root: Path) -> None:
        previous = read_release_pointer(output_root, self.metadata.key)
        self.entity_targets = _previous_entity_urls(output_root)
        if self.entity_targets and previous is not None:
            had_pages = any(row.get("record_type") == "specified_entity"
                            for row in read_raw_records(previous))
            if not had_pages:
                # Discovery-only release -> first enriched release: record kinds change by design.
                self.anomaly_threshold_override = 10.0

    def acquisition_requests(self) -> tuple[FetchRequest, ...]:
        return (FetchRequest(url=SITEMAP_URL, headers={}),
                *(FetchRequest(url=url, headers={}) for url in self.entity_targets))

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        findings: list[str] = []
        refs = [r for r in records if r.record_kind == "specified_entity_ref"]
        pages = [r for r in records if r.record_kind == "specified_entity"]
        if len(refs) + len(pages) < 20:
            findings.append(
                f"gh_siga_entities found only {len(refs) + len(pages)} entities; the directory "
                "lists around 80 -- the sitemap selector has almost certainly broken")
        if self.entity_targets and len(pages) < len(self.entity_targets) // 2:
            findings.append(
                f"gh_siga_entities parsed {len(pages)} of {len(self.entity_targets)} entity "
                "pages -- the page structure has probably changed")
        if pages and sum(1 for r in pages if r.parsed.get("chief_executive")) < len(pages) // 2:
            findings.append("most SIGA entity pages parsed without a chief executive")
        return findings


connector = GhSigaEntitiesConnector()
