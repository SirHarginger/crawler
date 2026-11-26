"""Ghanaian Times WordPress-REST parser and connector -- the sixth live media source.

Ghanaian Times (https://ghanaiantimes.com.gh/, New Times Corporation) is a WordPress site with
a working core REST API: `GET /wp-json/wp/v2/posts?per_page=40&_embed=1` returns the newest 40
posts, each already carrying its FULL body (`content.rendered`), `date_gmt` / `modified_gmt`,
category/tag terms and the featured image.

SINGLE-PHASE -- one JSON request per run, no `NewsArticleRef` bootstrap, no article-page
refetch (the same shape as `gh_citi_news`). Two source-specific wrinkles: (1) the WordPress
`_embedded.author` is always the generic posting account "Admin1", so the real journalist
byline is read from the trailing "By: <name>" paragraph the newsroom appends to staff-written
bodies; (2) `content.rendered` ends with a "GTimeslogo" chrome image and, on some posts, a
"You can now read ... digitally on TimesNewsPlus" cross-promo -- both trimmed here.

Stops at a RawRecord-ready native payload per article -- no entity schema, no adverse/PEP/
sanctions interpretation, no identity resolution (docs/architecture.md's boundary).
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
_ALLOWED_HOSTS = ("ghanaiantimes.com.gh", "www.ghanaiantimes.com.gh")
# Ghanaian Times permalinks are a single slug segment with a trailing slash:
# https://ghanaiantimes.com.gh/<slug>/ -- no date, no section. The WordPress `link` field is
# already this exact form; a `www.` variant 301-redirects to the apex. The slug also allows
# percent-escapes (WordPress URL-encodes a non-ASCII character in the title rather than
# dropping it).
_ARTICLE_URL_RE = re.compile(
    r"^https://(?:www\.)?ghanaiantimes\.com\.gh/[a-z0-9%][a-z0-9%\-]*/$"
)

_MAX_JSON_BYTES = 4_000_000
_MAX_ARTICLES_PER_RUN = 40
_MIN_BODY_CHARS = 120
_MAX_IMAGE_URLS = 10

# Stable Ghanaian Times chrome that follows the article prose, in the order it appears: a
# trailing "GTimeslogo" placeholder <figure>, then (on staff articles) the byline paragraph,
# then a "#TimesNewsPlus" digital-edition promo + a "Follow our WhatsApp Channel" line, and
# sometimes a bare "Read More" link. All removed at acquisition level -- never summarised.
_FIGURE_RE = re.compile(r"<figure\b.*?</figure>", re.IGNORECASE | re.DOTALL)
_IFRAME_RE = re.compile(r"<iframe\b[^>]*>.*?</iframe>", re.IGNORECASE | re.DOTALL)
_EMBED_BLOCK_RE = re.compile(
    r"<(blockquote|iframe)\b[^>]*\bclass=\"[^\"]*wp-embedded-content[^\"]*\"[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
# "Read More" as a bare paragraph, and as an inline `<a href="…timesnewsplus…">Read More</a>`
# link that ends a paragraph on teaser posts (where the REST API returns only the lead).
_READ_MORE_P_RE = re.compile(
    r"<p\b[^>]*>\s*(?:<[^>]+>\s*)*read\s+more\s*(?:</[a-z]+>\s*)*</p>", re.IGNORECASE
)
_READ_MORE_A_RE = re.compile(r"\s*<a\b[^>]*>\s*read\s+more\s*</a>", re.IGNORECASE)
# Substrings whose enclosing <p> (and everything after it) is cross-promo chrome, not prose.
_CHROME_MARKERS = (
    "You can now read the", "#TimesNewsPlus", "TimesNewsPlus",
    "Follow our WhatsApp Channel", "ALSO READ", "READ ALSO", "Read also",
    "RELATED STORIES", "RELATED STORY",
)
# The newsroom appends the real byline as the last text paragraph of staff-written articles:
# "<p ...>By: Jacob Aggrey</p>", also "By ROBERT DUNDAS WHIGHAM & BINTA MAHAMA" (caps, a
# second name after "&"/"&amp;", a trailing comma). Wire copy has no such paragraph.
_TRAILING_BYLINE_RE = re.compile(
    r"<p\b[^>]*>\s*(?:<[^>]+>\s*)*"
    r"(?:by|story|source|compiled by|reported by)\b\s*[:\-–]?\s*"
    r"(?P<name>[A-Za-z][A-Za-z0-9 .,'()\-]*?"
    r"(?:\s*(?:&amp;|&|\band\b)\s*[A-Za-z][A-Za-z0-9 .,'()\-]*?)?)"
    r"\s*(?:</[a-z]+>\s*)*</p>"
    r"(?:\s*<p\b[^>]*>\s*(?:&nbsp;|\s)*</p>)*\s*$",
    re.IGNORECASE | re.DOTALL,
)
# Names that are the newsroom itself, not a person.
_HOUSE_BYLINES = frozenset(
    {"times reporter", "times reporters", "ghanaian times", "gt", "our reporter",
     "staff reporter", "admin1", "admin"}
)
# In-body <img> under the site's uploads dir, EXCLUDING the trailing "GTimeslogo" chrome image.
_INBODY_IMG_RE = re.compile(
    r"<img\b[^>]*\bsrc=\"(https://(?:www\.)?ghanaiantimes\.com\.gh/wp-content/uploads/"
    r"(?![^\"]*GTimeslogo)[^\"]+)\"",
    re.IGNORECASE,
)


class _UnsafeApiResponse(QuarantineRequired):
    """The REST response was not a usable JSON array of posts -- refused before extraction."""


def _canonicalize(url: str) -> str:
    """Ghanaian Times's WordPress `link` is already the canonical single-slug form with a
    trailing slash; this only lowercases scheme/host (mapping www -> apex), drops any
    query/fragment, and re-adds the trailing slash if a variant lacks it. Names and the slug
    are never rewritten."""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    if host == "www.ghanaiantimes.com.gh":
        host = "ghanaiantimes.com.gh"
    path = parsed.path if parsed.path.endswith("/") else parsed.path + "/"
    return f"{parsed.scheme.lower()}://{host}{path}"


def _is_article_url(url: str) -> bool:
    return bool(_ARTICLE_URL_RE.match(url.split("#", 1)[0].split("?", 1)[0]))


def _cut_trailing_chrome(html: str) -> str:
    """Truncate `html` at the start of the first `<p>` (or block element) that carries a
    cross-promo marker."""
    cut = len(html)
    for marker in _CHROME_MARKERS:
        i = html.find(marker)
        if i == -1:
            continue
        start = max(
            html.rfind("<p", 0, i),
            html.rfind("<blockquote", 0, i),
            html.rfind("<figure", 0, i),
            html.rfind("<div", 0, i),
        )
        cut = min(cut, start if start != -1 else i)
    return html[:cut]


def _byline_and_body(content_html: str) -> tuple[list[str], str]:
    """Split `content.rendered` into (authors, cleaned body text): drop the trailing GTimeslogo
    figure and every embed, cut any cross-promo / "Read More" chrome, pull the trailing
    "By: <name>" paragraph into `authors` (dropping house bylines), then reduce to plain
    paragraph text. Acquisition-level cleanup only -- never summarised or rewritten."""
    html = _FIGURE_RE.sub("", content_html)
    html = _EMBED_BLOCK_RE.sub("", _IFRAME_RE.sub("", html))
    html = _READ_MORE_A_RE.sub("", _READ_MORE_P_RE.sub("", html))
    html = _cut_trailing_chrome(html).rstrip()

    authors: list[str] = []
    m = _TRAILING_BYLINE_RE.search(html)
    if m:
        raw = strip_tags(m.group("name")).replace("&amp;", "&")
        for name in re.split(r"\s*(?:&|\bAND\b)\s*", raw, flags=re.IGNORECASE):
            name = name.strip(" .,")
            name = name.title() if name.isupper() else name
            if name and name.casefold() not in _HOUSE_BYLINES:
                authors.append(name)
        html = html[: m.start()]

    return authors[:5], html_to_paragraph_text(html).strip()


def _embedded_of(post: dict[str, Any]) -> dict[str, Any]:
    value = post.get("_embedded")
    return value if isinstance(value, dict) else {}


def _post_tags(embedded: dict[str, Any]) -> list[str]:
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


def _featured_image(embedded: dict[str, Any]) -> str | None:
    for media in embedded.get("wp:featuredmedia") or []:
        if not isinstance(media, dict):
            continue
        src = str(media.get("source_url") or "").strip()
        if src.lower().startswith(("http://", "https://")) and "GTimeslogo" not in src:
            return src
    return None


def parse_post(post: dict[str, Any], *, request_url: str) -> dict[str, Any] | None:
    """RawRecord-ready native payload for one WordPress REST post object, or None if it lacks a
    field an Article genuinely needs (canonical URL, headline, publication date, body) or is
    not a Ghanaian Times article permalink. A single unusable post is skipped, never raised."""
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
    authors, article_text = _byline_and_body(content_html)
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


class GhGhanaianTimesNewsParserV1:
    version = "gh-ghanaian-times-news-wp-json-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        if len(snapshot.artifacts) != 1:
            raise QuarantineRequired(
                f"Ghanaian Times snapshot has {len(snapshot.artifacts)} artifacts, expected 1"
            )
        artifact = snapshot.artifacts[0]
        body = store.get(artifact.storage_key)
        artifact.verify(body)
        if len(body) > _MAX_JSON_BYTES:
            raise _UnsafeApiResponse(
                f"Ghanaian Times REST response is implausibly large ({len(body)} bytes)"
            )
        try:
            posts = json.loads(body)
        except json.JSONDecodeError as exc:
            raise _UnsafeApiResponse(
                f"Ghanaian Times REST response is not valid JSON: {exc}"
            ) from exc
        if not isinstance(posts, list):
            raise _UnsafeApiResponse(
                "Ghanaian Times REST response was not a JSON array of posts"
            )
        if not posts:
            raise QuarantineRequired("Ghanaian Times REST response contained zero posts")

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
                    locator=f"Ghanaian Times REST post {native['canonical_url']}",
                    native=native,
                    artifact_ids=(artifact.id,),
                    asserted_valid_from=native["published_at"],
                    asserted_valid_to=None,
                    precision="exact",
                )
            )
        return records


class GhGhanaianTimesNewsConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GhGhanaianTimesNewsParserV1()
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
            findings.append(
                "gh_ghanaian_times_news parsed zero NewsArticle records from the REST response"
            )
        keys = [r.publisher_native_key for r in records]
        if len(keys) != len(set(keys)):
            findings.append("gh_ghanaian_times_news emitted a duplicate article key")
        return findings


connector = GhGhanaianTimesNewsConnector()
