"""Small, stateless helpers shared by the media (`news`) connectors -- each extracted only once
it had a genuine third adopter, never before (see docs/media-crawler-architecture.md's
"generalize from real duplication"): the text/date helpers when `gh_graphic_news` became the
third connector to copy them, and `rank_prior_release_targets` when `gh_3news_news` became the
third two-phase connector (with `gh_gna_news` / `gh_graphic_news`) to copy its `prepare_for_run`
body verbatim.

Deliberately NOT a base connector class or a plugin framework: each connector still owns its
own discovery mechanism, canonical-URL rule, body extraction and field set. These are only the
lines that were copied character-for-character.
"""

from __future__ import annotations

import email.utils
import html as _html
import re
from collections.abc import Callable
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

from .errors import QuarantineRequired
from .release_reader import read_raw_records

__all__ = [
    "html_to_paragraph_text",
    "iso8601_to_utc_iso",
    "rank_prior_release_targets",
    "reject_xml_doctype",
    "rfc822_to_utc_iso",
    "strip_tags",
]


def rank_prior_release_targets(
    previous_release_dir: Path | None,
    *,
    is_article_url: Callable[[str], bool],
    max_targets: int,
) -> tuple[tuple[str, ...], bool]:
    """The two-phase `prepare_for_run` body shared verbatim by every RSS/HTML media connector
    that fetches article bodies on the run *after* discovery (`gh_gna_news`, `gh_graphic_news`,
    `gh_3news_news`): read this dataset's previously published release off local disk (never a
    live pre-fetch), collect its distinct article URLs ordered by `discovery_rank`, and return
    `(the newest `max_targets`, whether that release already carried NewsArticle bodies)`. The
    caller uses the second value to decide the one-time bootstrap -> enriched anomaly-threshold
    override. No previous release (or an unreadable one) -> `((), False)`: the next run
    captures discovery only."""
    if previous_release_dir is None:
        return (), False
    try:
        rows = list(read_raw_records(previous_release_dir))
    except Exception:  # best-effort; never block the discovery crawl over a stale pointer
        return (), False
    ranked: list[tuple[int, str]] = []
    seen: set[str] = set()
    for row in rows:
        if row.get("record_type") not in ("NewsArticleRef", "NewsArticle"):
            continue
        url = (row.get("payload") or {}).get("canonical_url")
        if not (isinstance(url, str) and is_article_url(url)) or url in seen:
            continue
        seen.add(url)
        rank = (row.get("payload") or {}).get("discovery_rank")
        ranked.append((rank if isinstance(rank, int) else 10_000, url))
    ranked.sort()
    targets = tuple(url for _, url in ranked[:max_targets])
    previously_had_articles = any(r.get("record_type") == "NewsArticle" for r in rows)
    return targets, previously_had_articles


def strip_tags(fragment: str) -> str:
    """Markup out, entities decoded, whitespace collapsed. For short values (a headline, a
    byline, a category) -- never for article bodies (use `html_to_paragraph_text`)."""
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", "", fragment)).split())


class _ParagraphTextExtractor(HTMLParser):
    _BREAK_TAGS = frozenset(
        {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr", "br"}
    )
    _SKIP_TAGS = frozenset({"script", "style", "figcaption", "figure"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._paragraphs: list[list[str]] = [[]]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "br" or (tag in self._BREAK_TAGS and self._paragraphs[-1]):
            self._paragraphs.append([])

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        text = " ".join(data.split())
        if text:
            self._paragraphs[-1].append(text)

    def text(self) -> str:
        return "\n\n".join(" ".join(words) for words in self._paragraphs if words)


def html_to_paragraph_text(html: str) -> str:
    """An article-body HTML fragment reduced to plain, blank-line-separated paragraph text:
    strip markup, drop `script`/`style`/`figure`/`figcaption`, decode entities. Acquisition
    normalisation only -- paragraph boundaries, names, dates, money values, negation and quoted
    source meaning are all preserved verbatim; never summarised or rewritten."""
    extractor = _ParagraphTextExtractor()
    extractor.feed(html)
    extractor.close()
    return extractor.text()


def _to_utc_iso(parsed: datetime | None) -> str | None:
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def rfc822_to_utc_iso(value: str) -> str | None:
    """An RSS `<pubDate>` (RFC 2822, e.g. "Tue, 02 Sep 2026 15:40:59 +0000") -> the UTC ISO 8601
    shape every dataset in this repo uses ("2026-09-02T15:40:59Z"), or None if unparseable."""
    try:
        return _to_utc_iso(email.utils.parsedate_to_datetime(value))
    except (TypeError, ValueError, IndexError):
        return None


def iso8601_to_utc_iso(value: str) -> str | None:
    """An ISO 8601 timestamp (a JSON-LD `datePublished`, a `<time datetime>`), possibly with a
    trailing "Z", -> the same UTC ISO 8601 shape, or None if unparseable."""
    try:
        return _to_utc_iso(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


def reject_xml_doctype(body: bytes) -> None:
    """A real, well-formed RSS 2.0 document never declares its own DOCTYPE or custom entities.
    Rejecting one that does is a cheap, dependency-free defence against entity-expansion
    ("billion laughs") and external-entity payloads -- a hostile or compromised feed cannot get
    the parser to read further than this check. Scoped to the (less trusted) media feeds;
    government-source XML connectors are intentionally left unchanged."""
    head = body[:4096]
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise QuarantineRequired(
            "refusing to parse a feed document that declares a DOCTYPE or custom entity"
        )
