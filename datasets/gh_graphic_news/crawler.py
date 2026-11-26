"""Graphic Online RSS + article-page parser and connector -- the third live media source.

Graphic Online (`graphic.com.gh`, Joomla) publishes working RSS feeds, but a feed `<item>`
carries only a headline, excerpt, link, `pubDate` and `<category>` -- never `content:encoded`.
So discovery is the news RSS feed and article bodies come from each article page's
`itemprop="articleBody"` container.

Two-phase acquisition, one connector, one source_key -- the pattern
`datasets/gh_gna_news/crawler.py` already uses: the bootstrap run fetches the feed only and
emits lightweight `NewsArticleRef` records; every run after that fetches the feed plus the
newest 25 article pages the previous run named, emitting full `NewsArticle` records.

Stops at a RawRecord-ready native payload per article -- no entity schema, no adverse/PEP/
sanctions interpretation, no identity resolution (docs/architecture.md's boundary).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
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
_ALLOWED_HOST = "www.graphic.com.gh"
# A Graphic article URL is any `.html` page under an allowed content section. The publisher's
# robots.txt disallows /archive/, /item/, /date/, /general-news/, /monthlyarchive/, /blog/ and
# Joomla infra dirs -- those are excluded here too, defensively, even though the news RSS feed
# never links them.
_ROBOTS_DISALLOWED = (
    "/administrator/", "/bin/", "/cache/", "/cli/", "/includes/", "/installation/",
    "/language/", "/layouts/", "/libraries/", "/logs/", "/tmp/", "/xmlrpc/", "/monthlyarchive/",
    "/archive/", "/item/", "/worldcup/", "/testone/", "/blog/", "/date/", "/temp-asia/",
    "/general-news/", "/temp/", "/adan/", "/electiondev/",
)
_TRACKING_PARAMS = frozenset(
    {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "fbclid", "gclid"}
)
_CANONICAL_RE = re.compile(
    r'<link\b[^>]*\brel="canonical"[^>]*\bhref="([^"]+)"'
    r'|<link\b[^>]*\bhref="([^"]+)"[^>]*\brel="canonical"',
    re.IGNORECASE,
)
_ARTICLE_BODY_RE = re.compile(
    r'itemprop="articleBody"[^>]*>(.*?)'
    r'(?:</section>|</article>|<div[^>]*class="[^"]*(?:pagenavigation|article-info|'
    r'item-social|tags|related)|<footer|<aside)',
    re.IGNORECASE | re.DOTALL,
)
_TIME_RE = re.compile(r'<time\b[^>]*\bdatetime="([^"]+)"', re.IGNORECASE)
_AUTHOR_RE = re.compile(
    r'itemprop="author"[^>]*>(?:\s*<[^>]+>)*\s*([^<]{2,80})', re.IGNORECASE
)
# Graphic uses `<meta name="og:image">` on most articles and `property="og:image"` on some.
_OG_IMAGE_RE = re.compile(
    r'<meta\b[^>]*\b(?:name|property)="og:image"[^>]*\bcontent="([^"]+)"'
    r'|<img\b[^>]*\bitemprop="image"[^>]*\bsrc="([^"]+)"',
    re.IGNORECASE,
)

_MAX_ARTICLES_PER_RUN = 25
_MAX_FEED_BYTES = 2_000_000
_MAX_HTML_BYTES = 4_000_000


class _UnsafeArticleContent(QuarantineRequired):
    """An article document was implausibly large -- refused before parsing."""


# Stable Graphic Online in-body chrome that follows the real article prose: a newsletter CTA,
# an inline "Read also:" cross-link, an addtoany/share strip. The body is cut at the first of
# these -- acquisition-level chrome removal only (docs/media-source-graphic.md), never
# summarisation.
_TRAILING_CHROME = re.compile(
    r"\n\n(?:Our newsletter gives you access|Read also:|Read Also:|Sign Me Up|"
    r"Share on Facebook|Message\s*$)",
    re.IGNORECASE,
)


def _trim_trailing_chrome(text: str) -> str:
    m = _TRAILING_CHROME.search(text)
    return text[: m.start()].rstrip() if m else text


def _canonicalize(url: str) -> str:
    """Lowercase scheme/host, strip tracking query params and the fragment, keep the path
    (including its `.html` suffix) exactly. Graphic's own `<link rel=canonical>` is already the
    clean `.html` form."""
    parsed = urlparse(url.strip())
    kept = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS
    ]
    return urlunparse(
        (parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, "", urlencode(kept), "")
    )


def _is_article_url(url: str) -> bool:
    parsed = urlparse(url.split("#", 1)[0])
    if parsed.netloc.lower() not in (_ALLOWED_HOST, "graphic.com.gh"):
        return False
    path = parsed.path.lower()
    if not path.endswith(".html"):
        return False
    if any(path.startswith(p) for p in _ROBOTS_DISALLOWED):
        return False
    # a real article path has at least one section segment: /<section>/<slug>.html
    return path.count("/") >= 2


def extract_feed_articles(body: bytes) -> list[dict[str, Any]]:
    """Every `<item>` in Graphic's news RSS feed, as a discovery dict (`canonical_url`,
    `headline`, `published_at`, `tags`). Deterministic; a single malformed item is skipped."""
    reject_xml_doctype(body)
    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as exc:
        raise QuarantineRequired(f"Graphic Online feed is not well-formed XML: {exc}") from exc
    channel = root.find("channel")
    if channel is None:
        raise QuarantineRequired("Graphic Online feed has no <channel> element")
    items = channel.findall("item")
    if not items:
        raise QuarantineRequired("Graphic Online feed contained zero <item> entries")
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
        published_at = rfc822_to_utc_iso((item.findtext("pubDate") or "").strip())
        tags = [
            strip_tags(el.text or "") for el in item.findall("category") if (el.text or "").strip()
        ]
        out.append(
            {
                "canonical_url": url,
                "headline": headline,
                "published_at": published_at,
                "tags": tags,
                "discovery_rank": rank,
            }
        )
    return out


def parse_article_page(
    html: str, *, request_url: str, feed_meta: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """RawRecord-ready native payload for one Graphic article page, or None if it lacks the
    fields an Article genuinely needs (canonical URL, headline, publication date, body). A
    single unparseable page is skipped, never raised."""
    meta = feed_meta or {}
    m = _CANONICAL_RE.search(html)
    canonical_url = _canonicalize(m.group(1) or m.group(2)) if m else None
    if not canonical_url or not _is_article_url(canonical_url):
        canonical_url = _canonicalize(request_url) if _is_article_url(request_url) else None
    if not canonical_url:
        return None

    headline = str(meta.get("headline") or "").strip()
    if not headline:
        og = re.search(
            r'<meta\b[^>]*\bproperty="og:title"[^>]*\bcontent="([^"]+)"', html, re.IGNORECASE
        )
        title = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
        raw = (og.group(1) if og else (title.group(1) if title else "")).split(" | ")[0]
        headline = strip_tags(raw)
    if not headline:
        return None

    published_at = meta.get("published_at")
    if not published_at:
        tm = _TIME_RE.search(html)
        if tm:
            published_at = iso8601_to_utc_iso(tm.group(1))
    if not published_at:
        return None

    body_match = _ARTICLE_BODY_RE.search(html)
    if not body_match:
        return None
    article_text = _trim_trailing_chrome(html_to_paragraph_text(body_match.group(1)).strip())
    if len(article_text) < 120:
        return None

    author_match = _AUTHOR_RE.search(html)
    author = strip_tags(author_match.group(1)) if author_match else ""
    authors = (
        [author] if author and author.lower() not in ("graphiconline", "graphic online") else []
    )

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
    if authors:
        native["authors"] = authors
    if tags:
        native["tags"] = tags
    og = _OG_IMAGE_RE.search(html)
    if og:
        raw_img = (og.group(1) or og.group(2) or "").strip()
        if raw_img.startswith("/") and not raw_img.startswith("//"):
            raw_img = f"https://{_ALLOWED_HOST}{raw_img}"
        if raw_img.lower().startswith(("http://", "https://")):
            native["lead_image_url"] = raw_img
            native["image_urls"] = [raw_img]
    return native


class GhGraphicNewsParserV1:
    version = "gh-graphic-news-rss-html-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        feed_meta: dict[str, dict[str, Any]] = {}
        refs: list[ParsedRecord] = []
        articles: list[ParsedRecord] = []
        article_artifacts: list[tuple[Any, str]] = []
        saw_feed = False

        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            url = _canonicalize(artifact.request_url)
            if url == _canonicalize(FEED_URL) or artifact.request_url == FEED_URL:
                if len(body) > _MAX_FEED_BYTES:
                    raise QuarantineRequired(
                        f"Graphic feed is implausibly large ({len(body)} bytes)"
                    )
                saw_feed = True
                for meta in extract_feed_articles(body):
                    feed_meta[meta["canonical_url"]] = meta
                    refs.append(
                        ParsedRecord(
                            record_kind="NewsArticleRef",
                            publisher_native_key=meta["canonical_url"],
                            locator=f"Graphic news RSS feed -> {meta['canonical_url']}",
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
                        f"Graphic article at {artifact.request_url} is implausibly large "
                        f"({len(body)} bytes)"
                    )
                article_artifacts.append((artifact, body.decode("utf-8", errors="replace")))

        if not saw_feed:
            raise QuarantineRequired("Graphic Online snapshot contained no RSS feed artifact")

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
                    locator=f"Graphic article page {native['canonical_url']}",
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


class GhGraphicNewsConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GhGraphicNewsParserV1()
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
        del store
        findings: list[str] = []
        refs = [r for r in records if r.record_kind == "NewsArticleRef"]
        articles = [r for r in records if r.record_kind == "NewsArticle"]
        if not refs and not articles:
            findings.append("gh_graphic_news produced no article links from a fetched feed")
        if self.article_targets and not articles:
            findings.append(
                f"gh_graphic_news fetched {len(self.article_targets)} article pages but parsed "
                "zero NewsArticle records"
            )
        keys = [r.publisher_native_key for r in records]
        if len(keys) != len(set(keys)):
            findings.append("gh_graphic_news emitted a duplicate article key")
        return findings


connector = GhGraphicNewsConnector()
