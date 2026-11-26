"""The small shared helpers the three media connectors (`gh_myjoyonline_news`, `gh_gna_news`,
`gh_graphic_news`) all use -- extracted once there were three with identical logic."""

from __future__ import annotations

import pytest

from screening_crawler.errors import QuarantineRequired
from screening_crawler.mediaparse import (
    html_to_paragraph_text,
    iso8601_to_utc_iso,
    reject_xml_doctype,
    rfc822_to_utc_iso,
    strip_tags,
)


def test_strip_tags_decodes_entities_and_collapses_whitespace() -> None:
    assert strip_tags("  <b>Ama</b>  &amp;  <i>Kofi</i>\n") == "Ama & Kofi"


def test_html_to_paragraph_text_keeps_paragraphs_drops_script_style_and_figcaption() -> None:
    html = (
        "<p>First para with a name, Mr Placeholder.</p>"
        "<script>var x = 1;</script>"
        "<div>Second para: he was <b>not</b> charged.</div>"
        "<figure><img src='x'><figcaption>caption to drop</figcaption></figure>"
        "<p>Third &amp; final.</p>"
    )
    out = html_to_paragraph_text(html)
    assert out == (
        "First para with a name, Mr Placeholder.\n\n"
        "Second para: he was not charged.\n\n"
        "Third & final."
    )
    assert "var x" not in out
    assert "caption to drop" not in out
    # negation is preserved verbatim
    assert "not charged" in out


def test_rfc822_to_utc_iso() -> None:
    assert rfc822_to_utc_iso("Tue, 02 Sep 2026 15:40:59 +0000") == "2026-09-02T15:40:59Z"
    assert rfc822_to_utc_iso("Tue, 02 Sep 2026 12:40:59 -0300") == "2026-09-02T15:40:59Z"
    assert rfc822_to_utc_iso("not a date") is None


def test_iso8601_to_utc_iso() -> None:
    assert iso8601_to_utc_iso("2026-09-02T15:40:59+00:00") == "2026-09-02T15:40:59Z"
    assert iso8601_to_utc_iso("2026-09-02T15:40:59Z") == "2026-09-02T15:40:59Z"
    assert iso8601_to_utc_iso("2026-09-02T17:40:59+02:00") == "2026-09-02T15:40:59Z"
    assert iso8601_to_utc_iso("garbage") is None


def test_reject_xml_doctype_raises_on_doctype_or_entity() -> None:
    with pytest.raises(QuarantineRequired):
        reject_xml_doctype(b'<?xml version="1.0"?><!DOCTYPE rss><rss></rss>')
    with pytest.raises(QuarantineRequired):
        reject_xml_doctype(b'<?xml version="1.0"?><!ENTITY x "y"><rss></rss>')
    # a clean feed head passes
    reject_xml_doctype(b'<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>')
