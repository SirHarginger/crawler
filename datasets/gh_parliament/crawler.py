"""Official Parliament of Ghana current-members roster connector.

The crawler records only what the publisher exposes on the roster cards and, once a roster
release has been published at least once, on each member's own official profile page. PEP
classification, position identity and current/former derivation remain engine concerns.
All seven declared roster pages are acquired before a snapshot can be complete.

Two-phase acquisition, one connector, one `source_key`: the roster stays a pure, static,
network-free 7-request plan (`acquisition_requests()` with no enrichment targets set is
byte-for-byte what it always was). `prepare_for_run` -- an optional hook the shared run engine
(`run.py`) calls before building the acquisition plan -- reads the *previous* published release
of this same source from local disk (never a live pre-fetch) to learn which members to enrich
this run. The very first run for a fresh environment therefore captures the roster only; the
next run captures roster + profile + portrait for every member the previous roster named. This
keeps `identity_links` resolution on a single `source_key` (see docs/decisions -- a second
dataset key here would silently fork canonical persons in screening-engine) and keeps this
module testable without any network access.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from screening_crawler.acquisition import FetchRequest
from screening_crawler.connectors import SourceConfig
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.release_reader import read_raw_records, read_release_pointer
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

from . import portrait as portrait_module
from . import profile_crawler

ROOT = Path(__file__).parent
# The endpoint is configuration: metadata.yml's base_url, read once here (docs/adding-a-source.md).
MEMBERS_URL = SourceConfig.from_path(ROOT / "metadata.yml").base_url or ""
DECLARED_PAGE_COUNT = 7


def _clean(value: str) -> str:
    return " ".join(value.split())


class _RosterHtmlParser(HTMLParser):
    """Extract official member cards without adding an HTML parsing dependency."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[tuple[str, str, str, str]] = []
        self._depth = 0
        self._href: str | None = None
        self._member_id: str | None = None
        self._heading_depth = 0
        self._paragraph_depth = 0
        self._heading: list[str] = []
        self._paragraph_lines: list[list[str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if self._depth == 0 and tag == "a":
            href = values.get("href") or ""
            classes = (values.get("class") or "").split()
            member_ids = parse_qs(urlparse(href).query).get("mp", [])
            if "col-10" in classes and len(member_ids) == 1 and member_ids[0].isdigit():
                self._depth = 1
                self._href = href
                self._member_id = member_ids[0]
                self._heading = []
                self._paragraph_lines = []
                return
        if self._depth:
            if tag == "br":
                if self._paragraph_depth:
                    self._paragraph_lines.append([])
                return
            self._depth += 1
            if tag == "h5":
                self._heading_depth = self._depth
            elif tag == "p":
                self._paragraph_depth = self._depth
                self._paragraph_lines = [[]]

    def handle_endtag(self, tag: str) -> None:
        if not self._depth:
            return
        if tag == "h5" and self._heading_depth == self._depth:
            self._heading_depth = 0
        elif tag == "p" and self._paragraph_depth == self._depth:
            self._paragraph_depth = 0
        self._depth -= 1
        if self._depth == 0:
            name = _clean(" ".join(self._heading))
            lines = [_clean(" ".join(line)) for line in self._paragraph_lines]
            lines = [line for line in lines if line]
            if self._member_id and self._href and name and len(lines) >= 2:
                self.cards.append((self._member_id, self._href, name, "\n".join(lines)))
            self._href = None
            self._member_id = None
            self._heading_depth = 0
            self._paragraph_depth = 0

    def handle_data(self, data: str) -> None:
        if self._heading_depth:
            self._heading.append(data)
        if self._paragraph_depth and self._paragraph_lines:
            self._paragraph_lines[-1].append(data)


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "committee"


def _classify(url: str) -> str:
    if "cspics/mps/" in url:
        return "portrait"
    if "mp" in parse_qs(urlparse(url).query):
        return "profile"
    return "roster"


class GhParliamentRosterParserV1:
    # v2: classifies artifacts by URL shape (roster/profile/portrait) and, for profile and
    # portrait artifacts, emits the richer member_profile/member_committee/member_portrait
    # record kinds -- a real behavior change from v1's roster-cards-only extraction, even
    # though roster-card extraction itself is untouched. See docs/versioning.md.
    version = "gh-parliament-roster-html-v2"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        records: list[ParsedRecord] = []
        roster_member_ids: set[str] = set()
        deferred_enrichment: list[ParsedRecord] = []

        for artifact in snapshot.artifacts:
            kind = _classify(artifact.request_url)
            if kind == "roster":
                records.extend(self._parse_roster(artifact, store, roster_member_ids))
            elif kind == "profile":
                deferred_enrichment.extend(self._parse_profile(artifact, store))
            else:
                portrait_record = self._parse_portrait(artifact, store)
                if portrait_record is not None:
                    deferred_enrichment.append(portrait_record)

        # Defensive cross-check: only keep enrichment records for members the *real* roster
        # fetch in this same snapshot actually named -- closes the (rare) window where a
        # member left between the previous release (which sourced this run's enrichment
        # targets) and this run's fresh roster fetch.
        records.extend(
            record
            for record in deferred_enrichment
            if record.native.get("member_id") in roster_member_ids
        )
        return records

    def _parse_roster(
        self, artifact: Any, store: BlobStore, roster_member_ids: set[str]
    ) -> list[ParsedRecord]:
        body = store.get(artifact.storage_key)
        artifact.verify(body)
        parser = _RosterHtmlParser()
        parser.feed(body.decode("utf-8", errors="strict"))
        records: list[ParsedRecord] = []
        for member_id, href, name, published_lines in parser.cards:
            roster_member_ids.add(member_id)
            constituency, party = published_lines.split("\n", maxsplit=1)
            profile_url = urljoin(MEMBERS_URL, href)
            records.append(
                ParsedRecord(
                    record_kind="occupancy",
                    publisher_native_key=f"parliament-9-member-{member_id}",
                    locator=profile_url,
                    native={
                        "member_id": member_id,
                        "published_name": name,
                        "constituency": constituency,
                        "party": party,
                        "profile_url": profile_url,
                        "roster_kind": "current_members",
                        "parliament_term": "9",
                    },
                    artifact_ids=(artifact.id,),
                )
            )
        return records

    def _parse_profile(self, artifact: Any, store: BlobStore) -> list[ParsedRecord]:
        member_id = profile_crawler.member_id_from_profile_url(artifact.request_url)
        if member_id is None:
            return []
        body = store.get(artifact.storage_key)
        artifact.verify(body)
        parsed = profile_crawler.parse_profile_page(body.decode("utf-8", errors="strict"))

        records = [
            ParsedRecord(
                record_kind="member_profile",
                publisher_native_key=f"parliament-9-member-{member_id}-profile",
                locator=artifact.request_url,
                native={
                    "member_id": member_id,
                    "full_name": parsed["full_name"],
                    "hometown": parsed["hometown"],
                    "date_of_birth": parsed["date_of_birth"],
                    "prior_parliaments": parsed["prior_parliaments"],
                    "education": parsed["education"],
                    "employment_history": parsed["employment_history"],
                },
                artifact_ids=(artifact.id,),
            )
        ]
        for committee in parsed["committees"]:
            records.append(
                ParsedRecord(
                    record_kind="member_committee",
                    publisher_native_key=(
                        f"parliament-9-member-{member_id}-committee-{_slug(committee['name'])}"
                    ),
                    locator=artifact.request_url,
                    native={
                        "member_id": member_id,
                        "committee_name": committee["name"],
                        "committee_role": committee["role"],
                    },
                    artifact_ids=(artifact.id,),
                )
            )
        return records

    def _parse_portrait(self, artifact: Any, store: BlobStore) -> ParsedRecord | None:
        member_id = _member_id_from_portrait_url(artifact.request_url)
        if member_id is None:
            return None
        try:
            portrait_module.validate_same_host(
                request_url=artifact.request_url,
                redirects=artifact.redirects,
                allowed_host=urlparse(MEMBERS_URL).hostname or "",
            )
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            content_type = artifact.response_headers.get(
                "content-type"
            ) or artifact.response_headers.get("Content-Type")
            image = portrait_module.decode_and_validate(body, declared_content_type=content_type)
        except portrait_module.PortraitRejected:
            # A failed portrait must never fail the surrounding person record (AGENTS.md's
            # media rule) -- skip this one image, nothing else.
            return None
        return ParsedRecord(
            record_kind="member_portrait",
            publisher_native_key=f"parliament-9-member-{member_id}-portrait",
            locator=artifact.request_url,
            native={
                "member_id": member_id,
                "image_sha256": artifact.sha256,
                "image_storage_key": artifact.storage_key,
                "mime_type": image.mime_type,
                "byte_size": artifact.byte_length,
                "width": image.width,
                "height": image.height,
            },
            artifact_ids=(artifact.id,),
        )


def _member_id_from_portrait_url(url: str) -> str | None:
    match = re.search(r"cspics/mps/(\d+)\.jpg", url)
    return match.group(1) if match else None


class GhParliamentConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GhParliamentRosterParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")
        self.enrichment_targets: tuple[tuple[str, str], ...] = ()
        # Set only for the one run that transitions a fresh environment from roster-only to
        # roster+profile+portrait -- see prepare_for_run. None (the default, every other run)
        # means pipeline.py's generic per-dataset anomaly_threshold applies unchanged.
        self.anomaly_threshold_override: float | None = None

    def prepare_for_run(self, *, output_root: Path) -> None:
        """Optional hook the run engine calls before building the acquisition plan (see
        run.py). Reads this dataset's own previously published release -- a local disk read,
        never a live fetch -- to learn which members to enrich this run. No previous release
        (a fresh environment's very first run) means no enrichment targets: that run captures
        the roster only, and the *next* run enriches every member it named."""
        previous = read_release_pointer(output_root, self.metadata.key)
        if previous is None:
            self.enrichment_targets = ()
            return
        rows = self._raw_rows_from_release(previous)
        self.enrichment_targets = profile_crawler.enrichment_targets_from_occupancy_rows(rows)
        previously_enriched = any(row.get("record_type") == "member_profile" for row in rows)
        if self.enrichment_targets and not previously_enriched:
            # The one-time transition: every member goes from contributing 1 record (occupancy)
            # to 3-5 (occupancy + profile + committees + portrait), a large, real, and fully
            # expected jump that has nothing to do with a publisher-side data anomaly.
            self.anomaly_threshold_override = 10.0

    @staticmethod
    def _raw_rows_from_release(release_dir: Path) -> list[dict[str, Any]]:
        try:
            return list(read_raw_records(release_dir))
        except Exception:  # best-effort enrichment; never block the roster crawl
            return []

    def acquisition_requests(self) -> tuple[FetchRequest, ...]:
        roster = tuple(
            FetchRequest(
                url=MEMBERS_URL if page == 1 else f"{MEMBERS_URL}?page={page}",
                headers={},
            )
            for page in range(1, DECLARED_PAGE_COUNT + 1)
        )
        enrichment: list[FetchRequest] = []
        for member_id, profile_url in self.enrichment_targets:
            enrichment.append(FetchRequest(url=profile_url, headers={}))
            enrichment.append(
                FetchRequest(
                    url=profile_crawler.portrait_url_for(member_id, base_url=MEMBERS_URL),
                    headers={},
                )
            )
        return roster + tuple(enrichment)

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del store
        findings: list[str] = []
        roster_artifacts = [a for a in snapshot.artifacts if _classify(a.request_url) == "roster"]
        if len(roster_artifacts) != DECLARED_PAGE_COUNT:
            findings.append(
                f"expected {DECLARED_PAGE_COUNT} Parliament roster pages, "
                f"received {len(roster_artifacts)}"
            )
        occupancy = [record for record in records if record.record_kind == "occupancy"]
        # A structural floor catches an error page or selector drift without hard-coding a
        # political headcount (vacancies and membership can legitimately change).
        if len(occupancy) < 200:
            findings.append(f"official roster yielded only {len(occupancy)} member cards")
        native_ids = [record.publisher_native_key for record in occupancy]
        if len(native_ids) != len(set(native_ids)):
            findings.append("official roster contains duplicate Parliament member identifiers")
        if any(not re.fullmatch(r"parliament-9-member-\d+", key) for key in native_ids):
            findings.append("official roster emitted an invalid member identifier")
        return findings


connector = GhParliamentConnector()
