"""Citi Newsroom WordPress-REST parser and connector -- the fourth live media source.

Citi Newsroom (https://citinewsroom.com/) is a WordPress site with every RSS/Atom feed
disabled (all /feed URLs 302-redirect to the home page, verified live 2026-09-02). Its
WordPress core REST API is public, though: `GET /wp-json/wp/v2/posts?per_page=40&_embed=1`
returns the newest 40 posts, each already carrying its FULL body (`content.rendered`),
`date_gmt` / `modified_gmt`, the byline, tags and the featured image.

So this connector is SINGLE-PHASE -- one JSON request per run, no `NewsArticleRef` bootstrap,
no article-page refetch (contrast gh_gna_news / gh_graphic_news, whose feeds/pages carry only
an excerpt). It stops exactly where every connector here stops: a RawRecord-ready native
payload per article. No entity schema, no adverse/PEP/sanctions interpretation, no identity
resolution -- docs/architecture.md's responsibility boundary.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from screening_crawler.acquisition import FetchRequest
from screening_crawler.connectors import SourceConfig
from screening_crawler.errors import QuarantineRequired
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.mediaparse import html_to_paragraph_text, iso8601_to_utc_iso, strip_tags
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent

# The endpoint is configuration: metadata.yml's base_url, read once here (docs/adding-a-source.md).
API_URL = SourceConfig.from_path(ROOT / "metadata.yml").base_url or ""
_ALLOWED_HOSTS = ("citinewsroom.com", "www.citinewsroom.com")
# Citi's dated-permalink article shape: https://www.citinewsroom.com/YYYY/MM/<slug>/ . The
# WordPress `link` field and the page's own <link rel=canonical> are always this exact form
# (trailing slash; a slash-less URL 301-redirects to it -- verified live). The slug is
# lowercase [a-z0-9-] plus percent-escapes: WordPress URL-encodes a non-ASCII character in the
# title rather than dropping it (e.g. "GH¢" -> "gh%c2%a2"), so `%` and hex digits are
# allowed in the slug too.
_ARTICLE_URL_RE = re.compile(
    r"^https://(?:www\.)?citinewsroom\.com/(20\d{2})/(0[1-9]|1[0-2])/"
    r"[a-z0-9%][a-z0-9%-]*/$"
)

# JSON, not XML: the crawler-wide dangerous-XML guard (`reject_xml_doctype`) does not apply.
# The equivalent here is "parses as a JSON array of objects, non-empty" -- anything else
# quarantines the whole snapshot.
_MAX_JSON_BYTES = 3_000_000
_MAX_ARTICLES_PER_RUN = 40
_MIN_BODY_CHARS = 120

# Generic house bylines Citi attributes routine desk copy to -- dropped, never stored as a
# person (the same rule gh_graphic_news applies to "GraphicOnline").
_HOUSE_BYLINES = frozenset({"citinewsroom", "citi newsroom", "citinewsroom.com", "web manager"})

# In-body chrome the JNews theme injects into `content.rendered`: a "Read Also:" / "READ ALSO:"
# internal-link promo (a <p><strong>Read Also:</strong></p> heading followed by a
# <blockquote class="wp-embedded-content"> card + its hidden oEmbed <iframe>). The article
# prose is cut at the first such marker -- acquisition-level chrome removal only
# (docs/media-source-citi.md), never summarisation.
_EMBED_BLOCK_RE = re.compile(
    r"<(blockquote|iframe)\b[^>]*\bclass=\"[^\"]*wp-embedded-content[^\"]*\"[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_IFRAME_RE = re.compile(r"<iframe\b[^>]*>.*?</iframe>", re.IGNORECASE | re.DOTALL)
_READ_ALSO_RE = re.compile(
    r"<p>\s*(?:<[^>]+>\s*)*read\s+also\s*:?.*", re.IGNORECASE | re.DOTALL
)
_INBODY_IMG_RE = re.compile(
    r"<img\b[^>]*\bsrc=\"(https://(?:www\.)?citinewsroom\.com/wp-content/uploads/[^\"]+)\"",
    re.IGNORECASE,
)
_MAX_IMAGE_URLS = 10


class _UnsafeApiResponse(QuarantineRequired):
    """The REST response was not a usable JSON array of posts -- refused before extraction."""


def _canonicalize(url: str) -> str:
    """Citi's WordPress `link` is already the canonical dated-permalink form with a trailing
    slash; this only lowercases scheme/host, drops any query/fragment, and re-adds the trailing
    slash if a variant lacks it. Names, dates and the slug are never rewritten."""
    parsed = urlparse(url.strip())
    path = parsed.path if parsed.path.endswith("/") else parsed.path + "/"
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}"


def _is_article_url(url: str) -> bool:
    return bool(_ARTICLE_URL_RE.match(url.split("#", 1)[0].split("?", 1)[0]))


def _clean_body_html(content_html: str) -> str:
    without_embeds = _IFRAME_RE.sub("", _EMBED_BLOCK_RE.sub("", content_html))
    trimmed = _READ_ALSO_RE.sub("", without_embeds)
    return html_to_paragraph_text(trimmed).strip()


def _embedded_of(post: dict[str, Any]) -> dict[str, Any]:
    value = post.get("_embedded")
    return value if isinstance(value, dict) else {}


def _post_tags(embedded: dict[str, Any]) -> list[str]:
    """The post's own tag terms (taxonomy `post_tag`) from `_embedded['wp:term']`, verbatim.
    The layout-only `category` terms (Featured / Slider / Top Stories) are deliberately left
    out -- they are not a topical taxonomy."""
    out: list[str] = []
    for group in embedded.get("wp:term") or []:
        if not isinstance(group, list):
            continue
        for term in group:
            if not isinstance(term, dict) or term.get("taxonomy") != "post_tag":
                continue
            name = strip_tags(str(term.get("name") or ""))
            if name and name not in out:
                out.append(name)
    return out[:20]


def _primary_author(embedded: dict[str, Any]) -> list[str]:
    for author in embedded.get("author") or []:
        if not isinstance(author, dict):
            continue
        name = strip_tags(str(author.get("name") or ""))
        if name and name.casefold() not in _HOUSE_BYLINES:
            return [name]
    return []


def _featured_image(embedded: dict[str, Any]) -> str | None:
    for media in embedded.get("wp:featuredmedia") or []:
        if not isinstance(media, dict):
            continue
        src = str(media.get("source_url") or "").strip()
        if src.lower().startswith(("http://", "https://")):
            return src
    return None


def parse_post(post: dict[str, Any], *, request_url: str) -> dict[str, Any] | None:
    """The RawRecord-ready native payload for one WordPress REST post object, or None if it
    lacks a field an Article genuinely needs (canonical URL, headline, publication date, body)
    or is not a dated Citi article permalink. A single unusable post is skipped, never raised.
    """
    if not isinstance(post, dict) or post.get("type") not in (None, "post"):
        return None

    link = str(post.get("link") or "").strip()
    if not link or not _is_article_url(link):
        return None
    canonical_url = _canonicalize(link)

    rendered = post.get("title")
    headline = strip_tags(str(rendered.get("rendered") if isinstance(rendered, dict) else "") or "")
    if not headline:
        return None

    published_at = iso8601_to_utc_iso(str(post.get("date_gmt") or ""))
    if not published_at:
        return None
    modified_at = None
    modified_raw = str(post.get("modified_gmt") or "")
    if modified_raw and modified_raw != str(post.get("date_gmt") or ""):
        modified_at = iso8601_to_utc_iso(modified_raw)

    content = post.get("content")
    content_html = str(content.get("rendered") if isinstance(content, dict) else "") or ""
    article_text = _clean_body_html(content_html)
    if len(article_text) < _MIN_BODY_CHARS:
        return None

    embedded = _embedded_of(post)
    native: dict[str, Any] = {
        "canonical_url": canonical_url,
        "discovered_url": request_url,
        "source_native_id": str(post.get("id") or canonical_url),
        "headline": headline,
        "published_at": published_at,
        "article_text": article_text,
        "language": "en",
    }
    if modified_at:
        native["modified_at"] = modified_at
    authors = _primary_author(embedded)
    if authors:
        native["authors"] = authors
    tags = _post_tags(embedded)
    if tags:
        native["tags"] = tags

    images: list[str] = []
    lead = _featured_image(embedded)
    if lead:
        images.append(lead)
    for match in _INBODY_IMG_RE.finditer(content_html):
        if match.group(1) not in images:
            images.append(match.group(1))
    images = images[:_MAX_IMAGE_URLS]
    if images:
        native["lead_image_url"] = images[0]
        native["image_urls"] = images
    return native


class GhCitiNewsParserV1:
    version = "gh-citi-news-wp-json-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        if len(snapshot.artifacts) != 1:
            raise QuarantineRequired(
                f"Citi Newsroom snapshot has {len(snapshot.artifacts)} artifacts, expected 1"
            )
        artifact = snapshot.artifacts[0]
        body = store.get(artifact.storage_key)
        artifact.verify(body)
        if len(body) > _MAX_JSON_BYTES:
            raise _UnsafeApiResponse(
                f"Citi Newsroom REST response is implausibly large ({len(body)} bytes)"
            )
        try:
            posts = json.loads(body)
        except json.JSONDecodeError as exc:
            raise _UnsafeApiResponse(
                f"Citi Newsroom REST response is not valid JSON: {exc}"
            ) from exc
        if not isinstance(posts, list):
            raise _UnsafeApiResponse(
                "Citi Newsroom REST response was not a JSON array of posts"
            )
        if not posts:
            raise QuarantineRequired("Citi Newsroom REST response contained zero posts")

        records: list[ParsedRecord] = []
        seen: set[str] = set()
        for post in posts[:_MAX_ARTICLES_PER_RUN]:
            native = parse_post(post, request_url=artifact.request_url)
            if native is None or native["canonical_url"] in seen:
                continue
            seen.add(native["canonical_url"])
            records.append(
                ParsedRecord(
                    record_kind="NewsArticle",
                    publisher_native_key=native["canonical_url"],
                    locator=f"Citi Newsroom REST post {native['canonical_url']}",
                    native=native,
                    artifact_ids=(artifact.id,),
                    asserted_valid_from=native["published_at"],
                    asserted_valid_to=None,
                    precision="exact",
                )
            )
        return records


class GhCitiNewsConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GhCitiNewsParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")

    def acquisition_requests(self) -> tuple[FetchRequest, ...]:
        return (FetchRequest(url=API_URL, headers={}),)

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        findings: list[str] = []
        articles = [r for r in records if r.record_kind == "NewsArticle"]
        if not articles:
            findings.append("gh_citi_news parsed zero NewsArticle records from the REST response")
        keys = [r.publisher_native_key for r in records]
        if len(keys) != len(set(keys)):
            findings.append("gh_citi_news emitted a duplicate article key")
        return findings


connector = GhCitiNewsConnector()
