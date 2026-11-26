"""MyJoyOnline RSS parser and connector -- the first live media acquisition vertical slice.

The feed (https://www.myjoyonline.com/feed/) is a standard WordPress RSS 2.0 document: each
<item> carries the full article body inline via <content:encoded>, so this connector needs no
second fetch of the canonical article page to get complete text (see
docs/media-source-myjoyonline.md's "Discovery strategy" for why that decision was made, and
what it deliberately gives up -- modified_at, richer canonical metadata -- for a later
iteration). This module stops exactly where every other connector in this repository stops: a
RawRecord-ready native payload per article. No entity schema, no adverse/PEP/sanctions
interpretation, no identity resolution -- see docs/architecture.md's responsibility boundary.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from xml.etree import ElementTree

from screening_crawler.connectors import SourceConfig
from screening_crawler.errors import QuarantineRequired
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.mediaparse import (
    html_to_paragraph_text,
    reject_xml_doctype,
    rfc822_to_utc_iso,
)
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent

_NS = {
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "media": "http://search.yahoo.com/mrss/",
}

# Query parameters that carry no article identity -- stripped so a shared link with different
# tracking decoration doesn't get treated as a different article. Deliberately not an attempt
# to collapse every conceivable duplicate; MyJoy's own links have never carried a query string
# this session (verified 2026-09-01), so this exists as a documented, testable safety margin
# rather than a mechanism actively exercised by the live feed today.
_TRACKING_PARAMS = frozenset(
    {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid"}
)


def _normalize_canonical_url(raw_url: str) -> str:
    """Strip tracking query parameters and lowercase scheme/host; see the module-level
    docstring on _TRACKING_PARAMS for why this exists even though MyJoy's own links have
    never needed it this session."""
    parsed = urlparse(raw_url.strip())
    kept_query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (parsed.scheme.lower(), parsed.netloc.lower(), path, "", urlencode(kept_query), "")
    )


class GhMyJoyOnlineRssParserV1:
    version = "gh-myjoyonline-rss-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        records: list[ParsedRecord] = []
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            reject_xml_doctype(body)
            try:
                root = ElementTree.fromstring(body)
            except ElementTree.ParseError as exc:
                raise QuarantineRequired(f"MyJoyOnline feed is not well-formed XML: {exc}") from exc
            channel = root.find("channel")
            if channel is None:
                raise QuarantineRequired("MyJoyOnline feed has no <channel> element")
            language = (channel.findtext("language") or "").strip() or "unknown"
            items = channel.findall("item")
            if not items:
                raise QuarantineRequired("MyJoyOnline feed contained zero <item> entries")
            total = len(items)
            for index, item in enumerate(items):
                # A single malformed item (missing headline, unparseable date, a publisher
                # markup glitch) must not sink the other ~49 good articles in the same fetch --
                # it is skipped, not raised. The whole feed only quarantines if every item fails
                # (validate_source's "produced zero article records" finding, below) or if the
                # document itself is structurally broken (caught above/below this loop).
                record = self._record_for(item, index, total, language, artifact.id)
                if record is not None:
                    records.append(record)
        return records

    def _record_for(
        self,
        item: ElementTree.Element,
        index: int,
        total: int,
        language: str,
        artifact_id: str,
    ) -> ParsedRecord | None:
        headline = (item.findtext("title") or "").strip()
        discovered_url = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or "").strip()
        pub_date_raw = (item.findtext("pubDate") or "").strip()
        content_html = item.findtext("content:encoded", namespaces=_NS) or ""
        if not (headline and discovered_url and guid and pub_date_raw and content_html.strip()):
            return None
        try:
            published_at = rfc822_to_utc_iso(pub_date_raw)
        except (TypeError, ValueError, IndexError):
            return None

        canonical_url = _normalize_canonical_url(discovered_url)
        # No multi-author byline splitting is attempted -- the live feed has only ever shown
        # one dc:creator value per item this session (see fields.yml's $.authors[] reason).
        creator = (item.findtext("dc:creator", namespaces=_NS) or "").strip()
        authors = [creator] if creator else []
        tags = [
            (element.text or "").strip()
            for element in item.findall("category")
            if (element.text or "").strip()
        ]
        image_urls = [
            url
            for element in item.findall("media:content", namespaces=_NS)
            if (url := element.get("url"))
        ]

        native: dict[str, Any] = {
            "canonical_url": canonical_url,
            "discovered_url": discovered_url,
            "source_native_id": guid,
            "headline": headline,
            "published_at": published_at,
            "article_text": html_to_paragraph_text(content_html),
            "language": language,
        }
        if authors:
            native["authors"] = authors
        if tags:
            native["tags"] = tags
        if image_urls:
            native["lead_image_url"] = image_urls[0]
            native["image_urls"] = image_urls

        return ParsedRecord(
            record_kind="NewsArticle",
            publisher_native_key=canonical_url,
            locator=f"MyJoyOnline RSS feed, item {index + 1} of {total} (guid {guid})",
            native=native,
            artifact_ids=(artifact_id,),
            asserted_valid_from=published_at,
            asserted_valid_to=None,
            precision="exact",
        )


class GhMyJoyOnlineNewsConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GhMyJoyOnlineRssParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        findings: list[str] = []
        if not records:
            findings.append("gh_myjoyonline_news produced zero article records from a fetched feed")
        return findings


connector = GhMyJoyOnlineNewsConnector()
