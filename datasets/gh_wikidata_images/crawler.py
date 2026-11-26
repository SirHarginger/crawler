"""Wikimedia Commons photographs and logos for the people and institutions gh_wikidata_offices
names -- an enrichment source with its own cadence, so media acquisition never waits on
discovery and discovery never waits on media.

Targets come from the latest gh_wikidata_offices release on local disk (never a live
pre-fetch): every person photo (P18) and institution logo (P154) it names, minus the files an
earlier release of this source already delivered under the same name. A file renamed or
replaced on Wikidata is a new name and is fetched again.

Each run first fetches upload.wikimedia.org/robots.txt -- the one required request -- and is
quarantined if it no longer permits thumbnail paths. Then, per file, two optional requests: a
330px thumbnail from upload.wikimedia.org and the Commons description page (/wiki/File:..., not
disallowed) for the licence and author. A failed or unlicensed image is skipped, never the run,
and an image is only ever attached through the Wikidata item that names it -- never found by
searching for a name.
"""

from __future__ import annotations

import hashlib
import re
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import quote

from screening_crawler.acquisition import FetchRequest
from screening_crawler.connectors import SourceConfig
from screening_crawler.errors import QuarantineRequired
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.imagevalidate import ImageRejected, decode_and_validate
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.release_reader import (
    dataset_entry,
    read_manifest,
    read_raw_records,
    read_release_pointer,
)
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent
DISCOVERY_SOURCE = "gh_wikidata_offices"
# The endpoint is configuration: metadata.yml's base_url, read once here (docs/adding-a-source.md).
ROBOTS_URL = SourceConfig.from_path(ROOT / "metadata.yml").base_url or ""
COMMONS_UPLOAD = "https://upload.wikimedia.org/wikipedia/commons/thumb"
COMMONS_PAGES = "https://commons.wikimedia.org/wiki"
THUMB_WIDTH = 330
_HEADERS = {"User-Agent": "screening-crawler (Risk360 compliance screening; public-office connector)"}
_TAG_RE = re.compile(r"<[^>]+>")


def thumbnail_url(file_name: str) -> str:
    digest = hashlib.md5(file_name.encode("utf-8")).hexdigest()  # noqa: S324 -- Commons path scheme
    quoted = quote(file_name)
    suffix = ".png" if file_name.lower().endswith(".svg") else ""
    return f"{COMMONS_UPLOAD}/{digest[0]}/{digest[:2]}/{quoted}/{THUMB_WIDTH}px-{quoted}{suffix}"


def file_page_url(file_name: str) -> str:
    return f"{COMMONS_PAGES}/File:{quote(file_name)}"


def thumbnails_permitted(robots: str) -> bool:
    """False when a User-agent: * group disallows the Commons thumbnail path (or everything)."""
    applies = False
    for raw in robots.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            applies = value == "*"
        elif (
            key == "disallow"
            and applies
            and value
            and ("/wikipedia/commons/thumb".startswith(value) or value == "/")
        ):
            return False
    return True


def _license_field(html: str, name: str) -> str | None:
    match = re.search(rf'class="licensetpl_{name}"[^>]*>(.*?)</span>', html, re.DOTALL)
    if not match:
        return None
    return " ".join(unescape(_TAG_RE.sub(" ", match.group(1))).split()) or None


def parse_file_page(html: str) -> dict[str, str]:
    """The machine-readable licence block Commons renders on every file page, plus the author
    cell. Missing pieces stay missing; an image without a licence is not published."""
    out: dict[str, str] = {}
    for key, name in (
        ("license", "short"),
        ("license_url", "link"),
        ("attribution_required", "attr_req"),
        ("attribution", "attr"),
    ):
        value = _license_field(html, name)
        if value:
            out[key] = value
    author = re.search(r'id="fileinfotpl_aut"[^>]*>.*?</td>\s*<td[^>]*>(.*?)</td>', html, re.DOTALL)
    if author:
        text = " ".join(unescape(_TAG_RE.sub(" ", author.group(1))).split())
        if text:
            out["author"] = text[:300]
    return out


class WikidataImagesParserV1:
    version = "gh-wikidata-images-v1"

    def __init__(self) -> None:
        # file name -> [(subject qid, image role)] for this run's targets
        self.image_subjects: dict[str, list[tuple[str, str]]] = {}

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        thumb_urls = {thumbnail_url(f) for f in self.image_subjects}
        page_files = {file_page_url(f): f for f in self.image_subjects}
        thumbs: dict[str, Any] = {}
        pages: dict[str, dict[str, str]] = {}
        robots_seen = False
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            if artifact.request_url == ROBOTS_URL:
                robots_seen = True
                if not thumbnails_permitted(body.decode("utf-8", errors="replace")):
                    raise QuarantineRequired("upload.wikimedia.org robots.txt now disallows thumbnails")
            elif artifact.request_url in thumb_urls:
                thumbs[artifact.request_url] = artifact
            elif artifact.request_url in page_files:
                pages[page_files[artifact.request_url]] = parse_file_page(
                    body.decode("utf-8", errors="replace")
                )
        if not robots_seen:
            raise QuarantineRequired("gh_wikidata_images snapshot lacks the robots.txt check")
        return self._image_records(thumbs, pages, store)

    def _image_records(
        self, thumbs: dict[str, Any], pages: dict[str, dict[str, str]], store: BlobStore
    ) -> list[ParsedRecord]:
        records = []
        for file_name, subjects in sorted(self.image_subjects.items()):
            artifact = thumbs.get(thumbnail_url(file_name))
            licence = pages.get(file_name, {})
            if artifact is None or not licence.get("license"):
                continue  # no bytes or no stated licence: the image is not published
            body = store.get(artifact.storage_key)
            try:
                image = decode_and_validate(
                    body,
                    declared_content_type=artifact.response_headers.get("content-type")
                    or artifact.response_headers.get("Content-Type"),
                    min_bytes=1024,
                    max_bytes=5 * 1024 * 1024,
                )
            except ImageRejected:
                continue
            for subject_qid, role in subjects:
                native: dict[str, Any] = {
                    "subject_qid": subject_qid,
                    "subject_source": DISCOVERY_SOURCE,
                    "image_role": role,
                    "file_name": file_name,
                    "file_page_url": file_page_url(file_name),
                    "image_sha256": artifact.sha256,
                    "image_storage_key": artifact.storage_key,
                    "mime_type": image.mime_type,
                    "byte_size": artifact.byte_length,
                    **licence,
                }
                if image.width:
                    native["width"] = image.width
                if image.height:
                    native["height"] = image.height
                records.append(
                    ParsedRecord(
                        record_kind="entity_image",
                        publisher_native_key=f"wikidata-image-{subject_qid}-{role}",
                        locator=file_page_url(file_name),
                        native=native,
                        artifact_ids=(artifact.id,),
                    )
                )
        return records


class GhWikidataImagesConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = WikidataImagesParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")
        self.anomaly_threshold_override: float | None = None

    def prepare_for_run(self, *, output_root: Path) -> None:
        self.parser.image_subjects = {}
        discovery = read_release_pointer(output_root, DISCOVERY_SOURCE)
        if discovery is None:
            return
        published = self._published_images(output_root)
        for row in read_raw_records(discovery):
            payload = row.get("payload") or {}
            if row.get("record_type") == "person" and payload.get("image_file"):
                subject, file_name, role = payload["person_qid"], payload["image_file"], "portrait"
            elif row.get("record_type") == "entity" and payload.get("logo_file"):
                subject, file_name, role = payload["entity_qid"], payload["logo_file"], "logo"
            else:
                continue
            if (subject, file_name) not in published:
                self.parser.image_subjects.setdefault(file_name, []).append((subject, role))
        # Each release carries only the images its own run fetched; the record count therefore
        # follows how many new images there were, which is not a publisher anomaly.
        self.anomaly_threshold_override = 10.0

    def _published_images(self, output_root: Path) -> set[tuple[str, str]]:
        """(subject, file) pairs an earlier release already delivered -- of this source, or of
        the discovery source, which carried images itself before this source existed."""
        published: set[tuple[str, str]] = set()
        for release_dir in sorted(output_root.glob("release-*")):
            try:
                manifest = read_manifest(release_dir)
                if all(dataset_entry(manifest, k) is None for k in (self.metadata.key, DISCOVERY_SOURCE)):
                    continue
                for row in read_raw_records(release_dir):
                    if row.get("record_type") == "entity_image":
                        payload = row["payload"]
                        published.add((payload["subject_qid"], payload["file_name"]))
            except Exception:  # an unreadable old release only means a re-fetch
                continue
        return published

    def acquisition_requests(self) -> tuple[FetchRequest, ...]:
        requests = [FetchRequest(url=ROBOTS_URL, headers=dict(_HEADERS))]
        for file_name in sorted(self.parser.image_subjects):
            requests.append(FetchRequest(url=thumbnail_url(file_name), headers=dict(_HEADERS), optional=True))
            requests.append(FetchRequest(url=file_page_url(file_name), headers=dict(_HEADERS), optional=True))
        return tuple(requests)

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        keys = [r.publisher_native_key for r in records]
        return ["gh_wikidata_images emitted a duplicate image key"] if len(keys) != len(set(keys)) else []


connector = GhWikidataImagesConnector()
