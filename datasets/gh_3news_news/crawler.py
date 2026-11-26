"""3News RSS + article-page (RSC) parser and connector -- the fifth live media source.

3News (https://3news.com/, Media General Ghana) publishes a working RSS 2.0 feed, but a feed
<item> carries only a one-sentence <description> excerpt -- never the full body. The site is a
Next.js App Router front end with the WordPress REST API disabled, so discovery is the RSS feed
and article bodies come from each article page's React Server Components stream: a
length-prefixed text blob (`<ref>:T<hexlen>,<html>`) inside `self.__next_f.push([1,"..."])`.
The `<meta property="article:published_time">` / `article:modified_time` and the JSON-LD
NewsArticle node supply the timestamps and byline.

Two-phase acquisition, one connector, one source_key -- the pattern datasets/gh_gna_news/ and
datasets/gh_graphic_news/ already use. Stops at a RawRecord-ready native payload per article --
no entity schema, no adverse/PEP/sanctions interpretation, no identity resolution
(docs/architecture.md's boundary).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.etree import ElementTree

from screening_crawler.acquisition import FetchRequest
from screening_crawler.connectors import SourceConfig
from screening_crawler.errors import QuarantineRequired
from screening_crawler.field_inventory import FieldInventory
from screening_crawler.mediaparse import (
    html_to_paragraph_text,
    iso8601_to_utc_iso,
    rank_prior_release_targets,
    reject_xml_doctype,
    rfc822_to_utc_iso,
    strip_tags,
)
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.release_reader import read_release_pointer
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent

# The endpoint is configuration: metadata.yml's base_url, read once here (docs/adding-a-source.md).
FEED_URL = SourceConfig.from_path(ROOT / "metadata.yml").base_url or ""
_ALLOWED_HOSTS = ("3news.com", "www.3news.com")
# 3News article-URL shape: https://3news.com/<section>/<slug> -- no trailing slash, no .html,
# no date in the path. Sections seen live: news, business, sports, football, showbiz, world.
# robots.txt disallows /api/, /admin/, /_next/, /callback, /sign-in, /my-account for `*`; the
# author/tag/video/section index routes are excluded here too, defensively.
_NON_ARTICLE_PREFIXES = (
    "/api/", "/admin/", "/_next/", "/callback", "/sign-in", "/my-account",
    "/author/", "/tag/", "/tags/", "/category/", "/section/", "/video/", "/videos/",
    "/live", "/search", "/newsletter", "/about", "/contact", "/privacy", "/terms",
)
_CANONICAL_RE = re.compile(
    r'<link\b[^>]*\brel="canonical"[^>]*\bhref="([^"]+)"'
    r'|<link\b[^>]*\bhref="([^"]+)"[^>]*\brel="canonical"',
    re.IGNORECASE,
)
_PUBLISHED_RE = re.compile(
    r'<meta\b[^>]*\bproperty="article:published_time"[^>]*\bcontent="([^"]+)"', re.IGNORECASE
)
_MODIFIED_RE = re.compile(
    r'<meta\b[^>]*\bproperty="article:modified_time"[^>]*\bcontent="([^"]+)"', re.IGNORECASE
)
_OG_IMAGE_RE = re.compile(
    r'<meta\b[^>]*\bproperty="og:image"[^>]*\bcontent="([^"]+)"', re.IGNORECASE
)
_LD_JSON_RE = re.compile(
    r'<script\b[^>]*\btype="application/ld\+json"[^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL
)
# The RSC payload is streamed as a sequence of `self.__next_f.push([1,"<json-string>"])` calls;
# concatenating the decoded strings reconstructs it. An article-body chunk is a length-prefixed
# text blob: a newline, a hex ref, ":T", a hex byte-length, a comma, then that many UTF-8 bytes
# of HTML.
_NEXT_F_PUSH_RE = re.compile(
    r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.DOTALL
)
_RSC_TEXT_BLOB_RE = re.compile(r'(?:^|\n)([0-9a-f]+):T([0-9a-f]+),')

_MAX_ARTICLES_PER_RUN = 25
_MAX_FEED_BYTES = 2_000_000
_MAX_HTML_BYTES = 5_000_000
_MIN_BODY_CHARS = 120

_HOUSE_BYLINES = frozenset(
    {"3news", "3news editorial team", "3news.com", "editorial team", "publishing desk",
     "publishing", "web team", "3news web team"}
)


class _UnsafeArticleContent(QuarantineRequired):
    """An article document was implausibly large -- refused before parsing."""


def _canonicalize(url: str) -> str:
    """Lowercase scheme/host, drop query and fragment, keep the path exactly (3News uses no
    trailing slash and no .html suffix -- its own <link rel=canonical> is already this form)."""
    parsed = urlparse(url.strip())
    host = parsed.netloc.lower()
    if host == "www.3news.com":
        host = "3news.com"
    return f"{parsed.scheme.lower()}://{host}{parsed.path.rstrip('/') or '/'}"


def _is_article_url(url: str) -> bool:
    parsed = urlparse(url.split("#", 1)[0].split("?", 1)[0])
    if parsed.netloc.lower() not in _ALLOWED_HOSTS:
        return False
    path = parsed.path.lower().rstrip("/")
    if any(path.startswith(p) for p in _NON_ARTICLE_PREFIXES):
        return False
    # a real article path is /<section>/<slug> -- at least two non-empty segments
    return len([s for s in path.split("/") if s]) >= 2


def _byline_name(raw: str) -> str:
    """A feed <author> is "email (Name)"; a page byline is just the name. Return the display
    name, or "" for a generic house byline."""
    text = strip_tags(raw or "")
    m = re.search(r"\(([^)]+)\)\s*$", text)
    name = (m.group(1) if m else text).strip()
    if "@" in name and not m:  # a bare email with no "(Name)" -- not a usable byline
        return ""
    return "" if name.lower() in _HOUSE_BYLINES else name


def extract_feed_articles(body: bytes) -> list[dict[str, Any]]:
    """Every <item> in 3News's RSS feed as a discovery dict (canonical_url, headline,
    published_at, byline, tags, lead_image_url, discovery_rank). Deterministic; a single
    malformed item is skipped."""
    reject_xml_doctype(body)
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as exc:
        raise QuarantineRequired(f"3News feed is not well-formed XML: {exc}") from exc
    channel = root.find("channel")
    if channel is None:
        raise QuarantineRequired("3News feed has no <channel> element")
    items = channel.findall("item")
    if not items:
        raise QuarantineRequired("3News feed contained zero <item> entries")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rank, item in enumerate(items):
        link = (item.findtext("link") or "").strip()
        headline = strip_tags(item.findtext("title") or "")
        if not link or not headline or not _is_article_url(link):
            continue
        url = _canonicalize(link)
        if url in seen:
            continue
        seen.add(url)
        enclosure = item.find("enclosure")
        image = (enclosure.get("url") or "").strip() if enclosure is not None else ""
        out.append(
            {
                "canonical_url": url,
                "headline": headline,
                "published_at": rfc822_to_utc_iso((item.findtext("pubDate") or "").strip()),
                "byline": _byline_name(item.findtext("author") or ""),
                "tags": [
                    strip_tags(el.text or "")
                    for el in item.findall("category")
                    if (el.text or "").strip()
                ],
                "lead_image_url": image if image.lower().startswith(("http://", "https://")) else "",
                "discovery_rank": rank,
            }
        )
    return out


def _ld_news_article(html: str) -> dict[str, Any]:
    for match in _LD_JSON_RE.finditer(html):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        nodes = data.get("@graph") if isinstance(data, dict) else None
        for node in nodes or ([data] if isinstance(data, dict) else []):
            if not isinstance(node, dict):
                continue
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if any(t in ("NewsArticle", "Article", "ReportageNewsArticle") for t in types):
                return node
    return {}


def _rsc_article_body(html: str) -> str:
    """The article body HTML from the Next.js RSC stream: reconstruct the stream from the
    `self.__next_f.push([1,"..."])` calls, then take the longest length-prefixed text blob
    (`<ref>:T<hexlen>,<html>`) whose payload begins with a paragraph tag."""
    parts = [json.loads(m.group(1)) for m in _NEXT_F_PUSH_RE.finditer(html)]
    if not parts:
        return ""
    stream = "".join(parts)
    stream_bytes = stream.encode("utf-8")
    best = ""
    for m in _RSC_TEXT_BLOB_RE.finditer(stream):
        n = int(m.group(2), 16)
        byte_start = len(stream[: m.end()].encode("utf-8"))
        payload = stream_bytes[byte_start : byte_start + n].decode("utf-8", "ignore")
        if payload.lstrip()[:2].lower() in ("<p", "<h", "<d", "<u", "<o", "<b") and len(payload) > len(best):
            best = payload
    return best


def parse_article_page(
    html: str, *, request_url: str, feed_meta: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """RawRecord-ready native payload for one 3News article page, or None if it lacks a field
    an Article genuinely needs (canonical URL, headline, publication date, body). A single
    unparseable page is skipped, never raised."""
    meta = feed_meta or {}
    m = _CANONICAL_RE.search(html)
    canonical_url = _canonicalize(m.group(1) or m.group(2)) if m else None
    if not canonical_url or not _is_article_url(canonical_url):
        canonical_url = _canonicalize(request_url) if _is_article_url(request_url) else None
    if not canonical_url:
        return None

    ld = _ld_news_article(html)
    headline = str(meta.get("headline") or "").strip() or strip_tags(str(ld.get("headline") or ""))
    if not headline:
        return None

    published_at = meta.get("published_at")
    pm = _PUBLISHED_RE.search(html)
    if pm:
        published_at = iso8601_to_utc_iso(pm.group(1)) or published_at
    elif ld.get("datePublished"):
        published_at = iso8601_to_utc_iso(str(ld["datePublished"])) or published_at
    if not published_at:
        return None

    modified_at = None
    mm = _MODIFIED_RE.search(html)
    if mm:
        modified_at = iso8601_to_utc_iso(mm.group(1))
    elif ld.get("dateModified"):
        modified_at = iso8601_to_utc_iso(str(ld["dateModified"]))

    body_html = _rsc_article_body(html)
    if not body_html:
        return None
    article_text = html_to_paragraph_text(body_html).strip()
    if len(article_text) < _MIN_BODY_CHARS:
        return None

    author = str(meta.get("byline") or "")
    if not author:
        ld_author = ld.get("author")
        ld_author = ld_author[0] if isinstance(ld_author, list) and ld_author else ld_author
        if isinstance(ld_author, dict):
            author = _byline_name(str(ld_author.get("name") or ""))
    authors = [author] if author else []

    tags = [str(t).strip() for t in (meta.get("tags") or []) if str(t).strip()]

    native: dict[str, Any] = {
        "canonical_url": canonical_url,
        "discovered_url": request_url,
        "source_native_id": canonical_url,
        "headline": headline,
        "published_at": published_at,
        "article_text": article_text,
        "language": "en",
        "discovery_rank": meta.get("discovery_rank", 999),
    }
    if modified_at:
        native["modified_at"] = modified_at
    if authors:
        native["authors"] = authors
    if tags:
        native["tags"] = tags

    image = str(meta.get("lead_image_url") or "")
    if not image:
        ogm = _OG_IMAGE_RE.search(html)
        if ogm:
            image = ogm.group(1).strip()
        elif isinstance(ld.get("image"), dict):
            image = str(ld["image"].get("url") or "")
    if image.lower().startswith(("http://", "https://")):
        native["lead_image_url"] = image
        native["image_urls"] = [image]
    return native


class Gh3NewsRssParserV1:
    version = "gh-3news-news-rss-rsc-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        feed_meta: dict[str, dict[str, Any]] = {}
        refs: list[ParsedRecord] = []
        articles: list[ParsedRecord] = []
        article_artifacts: list[tuple[Any, str]] = []
        saw_feed = False

        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            if _canonicalize(artifact.request_url) == _canonicalize(FEED_URL) or (
                artifact.request_url == FEED_URL
            ):
                if len(body) > _MAX_FEED_BYTES:
                    raise QuarantineRequired(
                        f"3News feed is implausibly large ({len(body)} bytes)"
                    )
                saw_feed = True
                for meta in extract_feed_articles(body):
                    feed_meta[meta["canonical_url"]] = meta
                    refs.append(
                        ParsedRecord(
                            record_kind="NewsArticleRef",
                            publisher_native_key=meta["canonical_url"],
                            locator=f"3News RSS feed -> {meta['canonical_url']}",
                            native={
                                "canonical_url": meta["canonical_url"],
                                "headline": meta["headline"],
                                "discovery_rank": meta["discovery_rank"],
                            },
                            artifact_ids=(artifact.id,),
                        )
                    )
            else:
                if len(body) > _MAX_HTML_BYTES:
                    raise _UnsafeArticleContent(
                        f"3News article at {artifact.request_url} is implausibly large "
                        f"({len(body)} bytes)"
                    )
                article_artifacts.append((artifact, body.decode("utf-8", errors="replace")))

        if not saw_feed:
            raise QuarantineRequired("3News snapshot contained no RSS feed artifact")

        for artifact, text in article_artifacts:
            native = parse_article_page(
                text,
                request_url=artifact.request_url,
                feed_meta=feed_meta.get(_canonicalize(artifact.request_url)),
            )
            if native is None or native["canonical_url"] not in feed_meta:
                continue
            articles.append(
                ParsedRecord(
                    record_kind="NewsArticle",
                    publisher_native_key=native["canonical_url"],
                    locator=f"3News article page {native['canonical_url']}",
                    native=native,
                    artifact_ids=(artifact.id,),
                    asserted_valid_from=native["published_at"],
                    asserted_valid_to=None,
                    precision="exact",
                )
            )

        article_keys = {r.publisher_native_key for r in articles}
        refs = [r for r in refs if r.publisher_native_key not in article_keys]
        return refs + articles


class Gh3NewsConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = Gh3NewsRssParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")
        self.article_targets: tuple[str, ...] = ()
        self.anomaly_threshold_override: float | None = None

    def prepare_for_run(self, *, output_root: Path) -> None:
        self.article_targets, previously_had_articles = rank_prior_release_targets(
            read_release_pointer(output_root, self.metadata.key),
            is_article_url=_is_article_url,
            max_targets=_MAX_ARTICLES_PER_RUN,
        )
        if self.article_targets and not previously_had_articles:
            self.anomaly_threshold_override = 10.0

    def acquisition_requests(self) -> tuple[FetchRequest, ...]:
        plan = [FetchRequest(url=FEED_URL, headers={})]
        plan.extend(FetchRequest(url=url, headers={}) for url in self.article_targets)
        return tuple(plan)

    def validate_source(
        self, snapshot: Snapshot, records: list[SourceRecord], store: BlobStore
    ) -> list[str]:
        del snapshot, store
        findings: list[str] = []
        refs = [r for r in records if r.record_kind == "NewsArticleRef"]
        articles = [r for r in records if r.record_kind == "NewsArticle"]
        if not refs and not articles:
            findings.append("gh_3news_news produced no article links from a fetched feed")
        if self.article_targets and not articles:
            findings.append(
                f"gh_3news_news fetched {len(self.article_targets)} article pages but parsed "
                "zero NewsArticle records"
            )
        keys = [r.publisher_native_key for r in records]
        if len(keys) != len(set(keys)):
            findings.append("gh_3news_news emitted a duplicate article key")
        return findings


connector = Gh3NewsConnector()
