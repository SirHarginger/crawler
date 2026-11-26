"""Ghana News Agency HTML parser and connector -- the second live media acquisition slice.

GNA (https://gna.org.gh/) is a WordPress site with all RSS/Atom feeds disabled (every /feed URL
301-redirects to the home page, verified live 2026-09-02) and a WordPress core sitemap that
lists posts oldest-first with no <lastmod>. So discovery is the publisher's own front page, and
article bodies come from the individual dated article pages.

Two-phase acquisition, one connector, one source_key -- the exact pattern
datasets/gh_parliament/crawler.py uses for its roster then per-member profile pages: the very
first run for a fresh environment captures the front page only (emitting lightweight
`NewsArticleRef` records -- URL + headline, no body), and every run after that fetches the
newest front-page article pages the previous run named and emits full `NewsArticle` records.
`prepare_for_run` reads the previous release off local disk (never a live pre-fetch).

This module stops exactly where every other connector in this repository stops: a
RawRecord-ready native payload per article. No entity schema, no adverse/PEP/sanctions
interpretation, no identity resolution -- see docs/architecture.md's responsibility boundary.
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
from screening_crawler.mediaparse import (
    html_to_paragraph_text,
    iso8601_to_utc_iso,
    rank_prior_release_targets,
    strip_tags,
)
from screening_crawler.model import Snapshot, SourceRecord
from screening_crawler.release_reader import read_release_pointer
from screening_crawler.source import ParsedRecord
from screening_crawler.storage import BlobStore

ROOT = Path(__file__).parent

# The endpoint is configuration: metadata.yml's base_url, read once here (docs/adding-a-source.md).
FRONT_PAGE_URL = SourceConfig.from_path(ROOT / "metadata.yml").base_url or ""
_ALLOWED_HOST = "gna.org.gh"
# GNA's dated article-URL shape: https://gna.org.gh/YYYY/MM/<slug>/ . The front page also links
# category/section pages (/politics/, /business/, ...) and static pages; only this shape is an
# article.
_ARTICLE_URL_RE = re.compile(r"^https://gna\.org\.gh/(20\d{2})/(0[1-9]|1[0-2])/[a-z0-9][a-z0-9-]*/$")
# Front-page article links live in the theme's <h2/h3/h4 class="entry-title"><a href> blocks.
_ENTRY_TITLE_RE = re.compile(
    r'<h[2-4][^>]*class="entry-title"[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_YOAST_LD_RE = re.compile(
    r'<script[^>]*type="application/ld\+json"[^>]*class="yoast-schema-graph"[^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_CANONICAL_RE = re.compile(
    r'<link[^>]*rel="canonical"[^>]*href="([^"]+)"', re.IGNORECASE
)
_OG_IMAGE_RE = re.compile(
    r'<meta[^>]*property="og:image"[^>]*content="([^"]+)"', re.IGNORECASE
)
_MODIFIED_META_RE = re.compile(
    r'<meta[^>]*property="article:modified_time"[^>]*content="([^"]+)"', re.IGNORECASE
)
_ENTRY_CONTENT_RE = re.compile(
    r'<div[^>]*class="entry-content[^"]*"[^>]*>(.*?)</div>\s*'
    r'(?:<(?:footer|section|nav|aside)\b|<div[^>]*class="(?:post-|entry-footer|sharedaddy|'
    r'yarpp|related|wp-block-|jp-relatedposts))',
    re.IGNORECASE | re.DOTALL,
)

# The newest N front-page articles whose bodies this connector fetches per run. Half of
# gh_myjoyonline_news's ~50-item RSS window on purpose: GNA needs one HTTP request per article
# (no inline feed body), so the acquisition plan is deliberately kept small and polite.
_MAX_ARTICLES_PER_RUN = 20
_MAX_HTML_BYTES = 4_000_000



class _UnsafeArticleContent(QuarantineRequired):
    """An article document was implausibly large or empty -- refused before parsing."""


def _is_article_url(url: str) -> bool:
    return bool(_ARTICLE_URL_RE.match(url.split("#", 1)[0].split("?", 1)[0]))


def _canonicalize(url: str) -> str:
    """GNA's own <link rel=canonical> is always the dated-path form with a trailing slash; this
    only lowercases scheme/host and drops any query/fragment, never rewrites the path."""
    parsed = urlparse(url.strip())
    path = parsed.path
    if not path.endswith("/"):
        path = path + "/"
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}"


def extract_front_page_articles(html: str) -> list[tuple[str, str]]:
    """Every distinct dated GNA article URL linked from the front page, with its link text, in
    document order (the front page leads with the newest). Deterministic, linear-time, no DOM."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for href, inner in _ENTRY_TITLE_RE.findall(html):
        if not _is_article_url(href):
            continue
        url = _canonicalize(href)
        if url in seen:
            continue
        seen.add(url)
        out.append((url, strip_tags(inner)))
    return out


def _news_article_node(ld_text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(ld_text)
    except json.JSONDecodeError:
        return None
    graph = data.get("@graph") if isinstance(data, dict) else None
    for node in graph or ([data] if isinstance(data, dict) else []):
        if not isinstance(node, dict):
            continue
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(t in ("NewsArticle", "Article", "ReportageNewsArticle") for t in types):
            result: dict[str, Any] = node
            return result
    return None


def parse_article_page(html: str, *, request_url: str) -> dict[str, Any] | None:
    """The RawRecord-ready native payload for one GNA article page, or None if the page is
    missing the fields an Article genuinely needs (headline, canonical URL, publication date,
    body). A single unparseable article is skipped, never raised -- see the parser loop."""
    canonical_match = _CANONICAL_RE.search(html)
    canonical_url = _canonicalize(canonical_match.group(1)) if canonical_match else None
    if not canonical_url or not _is_article_url(canonical_url):
        canonical_url = _canonicalize(request_url) if _is_article_url(request_url) else None
    if not canonical_url:
        return None

    ld_match = _YOAST_LD_RE.search(html)
    node = _news_article_node(ld_match.group(1)) if ld_match else None
    if node is None:
        return None
    headline = strip_tags(str(node.get("headline") or ""))
    published_at = iso8601_to_utc_iso(str(node.get("datePublished") or ""))
    if not headline or not published_at:
        return None

    content_match = _ENTRY_CONTENT_RE.search(html)
    if not content_match:
        return None
    article_text = html_to_paragraph_text(content_match.group(1)).strip()
    if len(article_text) < 120:  # a real GNA article is never this short
        return None

    author = node.get("author")
    author_name = author.get("name") if isinstance(author, dict) else author
    authors = [str(author_name).strip()] if author_name and str(author_name).strip() else []

    section = node.get("articleSection")
    section = section if isinstance(section, list) else ([section] if section else [])
    tags = [t for s in section if (t := strip_tags(str(s)))]

    language = str(node.get("inLanguage") or "").strip() or "en"

    modified_at = None
    if node.get("dateModified"):
        modified_at = iso8601_to_utc_iso(str(node["dateModified"]))
    if modified_at is None:
        mm = _MODIFIED_META_RE.search(html)
        if mm:
            modified_at = iso8601_to_utc_iso(mm.group(1))

    native: dict[str, Any] = {
        "canonical_url": canonical_url,
        "discovered_url": request_url,
        "source_native_id": canonical_url,
        "headline": headline,
        "published_at": published_at,
        "article_text": article_text,
        "language": language,
    }
    if modified_at:
        native["modified_at"] = modified_at
    if authors:
        native["authors"] = authors
    if tags:
        native["tags"] = tags
    og = _OG_IMAGE_RE.search(html)
    if og and og.group(1).strip().lower().startswith(("http://", "https://")):
        native["lead_image_url"] = og.group(1).strip()
        native["image_urls"] = [og.group(1).strip()]
    return native


class GhGnaNewsHtmlParserV1:
    version = "gh-gna-news-html-v1"

    def parse(self, snapshot: Snapshot, store: BlobStore) -> list[ParsedRecord]:
        front_page_urls: set[str] = set()
        refs: list[ParsedRecord] = []
        articles: list[ParsedRecord] = []
        article_artifacts: list[tuple[Any, str]] = []
        saw_front_page = False

        front_page_rank: dict[str, int] = {}
        for artifact in snapshot.artifacts:
            body = store.get(artifact.storage_key)
            artifact.verify(body)
            if len(body) > _MAX_HTML_BYTES:
                raise _UnsafeArticleContent(
                    f"GNA document at {artifact.request_url} is implausibly large "
                    f"({len(body)} bytes)"
                )
            text = body.decode("utf-8", errors="replace")
            if _canonicalize(artifact.request_url) == FRONT_PAGE_URL or artifact.request_url in (
                FRONT_PAGE_URL,
                FRONT_PAGE_URL.rstrip("/"),
            ):
                saw_front_page = True
                for rank, (url, link_text) in enumerate(extract_front_page_articles(text)):
                    front_page_urls.add(url)
                    front_page_rank.setdefault(url, rank)
                    refs.append(
                        ParsedRecord(
                            record_kind="NewsArticleRef",
                            publisher_native_key=url,
                            locator=f"GNA front page link -> {url}",
                            native={
                                "canonical_url": url,
                                "headline": link_text,
                                # 0 = top of the front page this run. The next run reads these
                                # ranks off disk to fetch the newest article pages first.
                                "discovery_rank": rank,
                            },
                            artifact_ids=(artifact.id,),
                        )
                    )
            else:
                article_artifacts.append((artifact, text))

        if not saw_front_page:
            raise QuarantineRequired("GNA snapshot contained no front-page artifact")

        for artifact, text in article_artifacts:
            native = parse_article_page(text, request_url=artifact.request_url)
            if native is None:
                continue
            # Defensive cross-check (mirrors gh_parliament): only keep an article whose
            # canonical URL the *real* front page linked this run -- never one only the stale
            # prior release named.
            if native["canonical_url"] not in front_page_urls:
                continue
            native["discovery_rank"] = front_page_rank.get(native["canonical_url"], 999)
            articles.append(
                ParsedRecord(
                    record_kind="NewsArticle",
                    publisher_native_key=native["canonical_url"],
                    locator=f"GNA article page {native['canonical_url']}",
                    native=native,
                    artifact_ids=(artifact.id,),
                    asserted_valid_from=native["published_at"],
                    asserted_valid_to=None,
                    precision="exact",
                )
            )

        # A URL that is now a full NewsArticle does not also need a NewsArticleRef this run.
        article_keys = {record.publisher_native_key for record in articles}
        refs = [record for record in refs if record.publisher_native_key not in article_keys]
        return refs + articles


class GhGnaNewsConnector:
    def __init__(self) -> None:
        self.metadata = SourceConfig.from_path(ROOT / "metadata.yml")
        self.metadata.validate()
        self.parser = GhGnaNewsHtmlParserV1()
        self.inventory = FieldInventory.from_path(ROOT / "fields.yml")
        self.article_targets: tuple[str, ...] = ()
        # Set only for the one run that transitions a fresh environment from front-page-only to
        # front-page + article bodies -- a large, real, expected jump, not a publisher anomaly.
        self.anomaly_threshold_override: float | None = None

    def prepare_for_run(self, *, output_root: Path) -> None:
        """Local-disk read of this dataset's previously published release to learn which article
        pages to fetch this run (never a live pre-fetch). No previous release -> no targets: the
        first run captures the front page only, the next run fetches the articles it named."""
        self.article_targets, previously_had_articles = rank_prior_release_targets(
            read_release_pointer(output_root, self.metadata.key),
            is_article_url=_is_article_url,
            max_targets=_MAX_ARTICLES_PER_RUN,
        )
        if self.article_targets and not previously_had_articles:
            self.anomaly_threshold_override = 10.0

    def acquisition_requests(self) -> tuple[FetchRequest, ...]:
        plan = [FetchRequest(url=FRONT_PAGE_URL, headers={})]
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
            findings.append("gh_gna_news produced no article links from a fetched front page")
        if self.article_targets and not articles:
            findings.append(
                f"gh_gna_news fetched {len(self.article_targets)} article pages but parsed "
                "zero NewsArticle records"
            )
        keys = [r.publisher_native_key for r in records]
        if len(keys) != len(set(keys)):
            findings.append("gh_gna_news emitted a duplicate article key")
        return findings


connector = GhGnaNewsConnector()
