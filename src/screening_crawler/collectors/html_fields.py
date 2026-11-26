"""Values out of an HTML page, described by settings instead of code.

A field spec (one mapping, or a list of them tried in order until one yields a value):

    {css: "h1"}                                   the text of the first match
    {css: "meta[property='og:image']", attr: content}
    {css: "div.entry-content", as: paragraphs}    article body, paragraphs kept
    {css: "span.tag", many: true}                 every match, as a list
    {jsonld: datePublished, as: utc_datetime}     from the page's Article JSON-LD node
    {jsonld: author.name, many: true}             dotted paths map over lists
    {request: url}                                the address the page was fetched from
    {field: canonical_url}                        a value another field already produced
    {value: en}                                   a fixed value (e.g. a default language)
    {index: title}                                the item's own entry on the index (feed title,
                                                  date, categories, author, image)
    {rsc: html}                                   the article HTML a Next.js page streams in its
                                                  `self.__next_f.push` data (the longest block)

`as`: text (default; whitespace collapsed), paragraphs, url (absolute, fragment dropped),
utc_datetime (ISO 8601 or RFC 822 to UTC), raw (as found). `pattern` keeps a regex's first
group (the first group that matched). `min_length` drops a shorter text. `exclude` removes
matching parts of the element before reading it (share strips, related links); `cut_at` ends
the text where a regex first matches (trailing page furniture); `reject` drops values that are
placeholders (a site's own name used as an author), compared case-insensitively. Nothing here interprets meaning: it only reads where
the publisher put each value (docs/architecture.md's responsibility boundary).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import lxml.html
from lxml.cssselect import CSSSelector

from ..errors import QuarantineRequired
from ..mediaparse import html_to_paragraph_text, iso8601_to_utc_iso, rfc822_to_utc_iso

ARTICLE_TYPES = frozenset({"Article", "NewsArticle", "ReportageNewsArticle", "BlogPosting", "Report"})
_MAX_HTML_BYTES = 8_000_000
_NEXT_F_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', re.DOTALL)
_RSC_TEXT_BLOB_RE = re.compile(r"(?:^|\n)([0-9a-f]+):T([0-9a-f]+),")
UrlNormalizer = Callable[[str], str]

Element = Any  # lxml.html.HtmlElement (lxml ships without type information)


def parse_page(body: bytes, url: str) -> Element:
    if len(body) > _MAX_HTML_BYTES:
        raise QuarantineRequired(f"page {url} is implausibly large ({len(body)} bytes)")
    if not body.strip():
        raise QuarantineRequired(f"page {url} is empty")
    return lxml.html.document_fromstring(body, base_url=url)


def canonical_url(url: str, *, keep_query: bool = True) -> str:
    """Scheme and host lowercased, fragment dropped; the path is never rewritten."""
    parts = urlsplit(url.strip())
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path or "/", parts.query if keep_query else "", "")
    )


def select(root: Element, css: str) -> list[Element]:
    try:
        return list(CSSSelector(css)(root))
    except Exception as exc:  # a malformed selector is a settings mistake
        raise QuarantineRequired(f"invalid CSS selector {css!r}: {exc}") from exc


def element_text(element: Element) -> str:
    return " ".join(str(element.text_content()).split())


def jsonld_article(root: Element) -> dict[str, Any] | None:
    """The page's first Article-type JSON-LD node (inside a @graph or not)."""
    for script in select(root, 'script[type="application/ld+json"]'):
        try:
            data = json.loads(script.text_content() or "")
        except json.JSONDecodeError:
            continue
        candidates = data if isinstance(data, list) else [data]
        nodes: list[Any] = []
        for candidate in candidates:
            if isinstance(candidate, dict) and isinstance(candidate.get("@graph"), list):
                nodes.extend(candidate["@graph"])
            else:
                nodes.append(candidate)
        for node in nodes:
            if not isinstance(node, dict):
                continue
            types = node.get("@type")
            types = types if isinstance(types, list) else [types]
            if ARTICLE_TYPES.intersection(t for t in types if isinstance(t, str)):
                return node
    return None


def _walk(value: Any, path: Sequence[str]) -> list[Any]:
    if not path:
        items = value if isinstance(value, list) else [value]
        return [item for item in items if item not in (None, "", [], {})]
    if isinstance(value, list):
        return [found for item in value for found in _walk(item, path)]
    if isinstance(value, dict) and path[0] in value:
        return _walk(value[path[0]], path[1:])
    return []


def _without(element: Element, css: str) -> Element:
    copy = deepcopy(element)
    for unwanted in select(copy, css):
        parent = unwanted.getparent()
        if parent is not None:
            unwanted.drop_tree()
    return copy


def _convert(value: Any, spec: Mapping[str, Any], base_url: str, normalize_url: UrlNormalizer) -> Any:
    kind = spec.get("as", "text")
    if kind == "raw":
        return value
    if spec.get("exclude") and hasattr(value, "text_content"):
        value = _without(value, str(spec["exclude"]))
    if kind == "paragraphs":
        html = lxml.html.tostring(value, encoding="unicode") if not isinstance(value, str) else value
        text = html_to_paragraph_text(html).strip()
    elif not isinstance(value, str):
        text = element_text(value) if hasattr(value, "text_content") else " ".join(str(value).split())
    else:
        text = " ".join(value.split())
    if spec.get("cut_at"):
        cut = re.search(str(spec["cut_at"]), text)
        text = text[: cut.start()].rstrip() if cut else text
    if spec.get("pattern"):
        match = re.search(str(spec["pattern"]), text)
        if not match:
            return None
        groups = [g for g in match.groups() if g is not None]
        text = (groups[0] if groups else match.group(0)).strip()
    if text and text.casefold() in {str(r).casefold() for r in spec.get("reject") or ()}:
        return None
    if kind == "url":
        if not text:
            return None
        absolute = urljoin(base_url, text)
        return normalize_url(absolute) if absolute.lower().startswith(("http://", "https://")) else None
    if kind == "utc_datetime":
        return iso8601_to_utc_iso(text) or rfc822_to_utc_iso(text)
    if spec.get("min_length") and len(text) < int(spec["min_length"]):
        return None
    return text or None


def _one_spec(
    spec: Mapping[str, Any], root: Element, *, base_url: str, article: dict[str, Any] | None,
    produced: Mapping[str, Any], index_entry: Mapping[str, Any], normalize_url: UrlNormalizer,
) -> Any:
    many = bool(spec.get("many", False))
    raw: list[Any]
    if "css" in spec:
        matches = select(root, str(spec["css"]))
        attribute = spec.get("attr")
        raw = [m.get(attribute) for m in matches] if attribute else matches
    elif "jsonld" in spec:
        raw = _walk(article, str(spec["jsonld"]).split(".")) if article else []
    elif "request" in spec:
        raw = [base_url]
    elif "index" in spec:
        value = index_entry.get(str(spec["index"]))
        raw = value if isinstance(value, list) else ([] if value is None else [value])
    elif "rsc" in spec:
        html = next_rsc_html(root)
        raw = [html] if html else []
    elif "field" in spec:
        value = produced.get(str(spec["field"]))
        raw = value if isinstance(value, list) else ([] if value is None else [value])
    elif "value" in spec:
        raw = [spec["value"]]
    else:
        raise QuarantineRequired(f"field spec {dict(spec)!r} names no source")
    values = [
        v for v in (_convert(r, spec, base_url, normalize_url) for r in raw if r is not None)
        if v not in (None, "")
    ]
    if many:
        seen: list[Any] = []
        for value in values:
            if value not in seen:
                seen.append(value)
        return seen or None
    return values[0] if values else None


def next_rsc_html(root: Element) -> str:
    """The article HTML a Next.js App Router page streams: rebuild the stream from its
    `self.__next_f.push([1,"..."])` calls and take the longest length-prefixed text block
    (`<ref>:T<hex length>,<html>`) that starts with a block tag."""
    parts: list[str] = []
    for script in select(root, "script"):
        for match in _NEXT_F_PUSH_RE.finditer(script.text_content() or ""):
            try:
                parts.append(json.loads(match.group(1)))
            except json.JSONDecodeError:
                continue
    stream = "".join(parts)
    encoded = stream.encode("utf-8")
    best = ""
    for match in _RSC_TEXT_BLOB_RE.finditer(stream):
        start = len(stream[: match.end()].encode("utf-8"))
        payload = encoded[start : start + int(match.group(2), 16)].decode("utf-8", "ignore")
        if payload.lstrip()[:2].lower() in ("<p", "<h", "<d", "<u", "<o", "<b") and len(payload) > len(best):
            best = payload
    return best


def extract_fields(
    root: Element,
    fields: Mapping[str, Any],
    *,
    base_url: str,
    use_jsonld: bool = True,
    index_entry: Mapping[str, Any] | None = None,
    normalize_url: UrlNormalizer = canonical_url,
) -> dict[str, Any]:
    """Every configured field that yields a value, in settings order (so `field:` can refer to
    an earlier one)."""
    article = jsonld_article(root) if use_jsonld else None
    produced: dict[str, Any] = {}
    for name, spec in fields.items():
        specs = spec if isinstance(spec, list) else [spec]
        for option in specs:
            value = _one_spec(
                option, root, base_url=base_url, article=article, produced=produced,
                index_entry=index_entry or {}, normalize_url=normalize_url,
            )
            if value is not None:
                produced[name] = value
                break
    return produced
