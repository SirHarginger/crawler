"""robots.txt per RFC 9309 (src/screening_crawler/robots.py)."""

from __future__ import annotations

from screening_crawler.robots import parse

SITE = """
User-agent: *
Disallow: /private/
Allow: /private/public-list.xml
Disallow: /*.pdf$
Disallow: /search
Crawl-delay: 8

User-agent: BadBot
Disallow: /
"""


def _allows(text: str, path: str, agent: str = "screening-crawler") -> bool:
    return parse(text, agent).allows(f"https://example.gov{path}")


def test_the_longest_matching_rule_wins_and_allow_wins_a_tie() -> None:
    assert not _allows(SITE, "/private/report.xml")
    assert _allows(SITE, "/private/public-list.xml")
    tie = "User-agent: *\nDisallow: /list\nAllow: /list\n"
    assert _allows(tie, "/list")


def test_wildcards_and_end_anchors_match_as_the_rfc_says() -> None:
    assert not _allows(SITE, "/docs/annual.pdf")
    assert _allows(SITE, "/docs/annual.pdf.html")
    assert not _allows(SITE, "/search?q=name")
    assert _allows(SITE, "/sanctions.xml")


def test_our_own_group_replaces_the_star_group() -> None:
    ours = "User-agent: *\nDisallow: /\n\nUser-agent: screening-crawler\nAllow: /\n"
    assert _allows(ours, "/anything")
    assert not _allows(ours, "/anything", agent="someone-else")
    # A group for another crawler never applies to us.
    assert _allows(SITE, "/sanctions.xml")


def test_several_agents_can_share_one_group() -> None:
    shared = "User-agent: alpha\nUser-agent: screening-crawler\nDisallow: /x\n"
    assert not _allows(shared, "/x/y")


def test_an_empty_disallow_allows_everything_and_robots_txt_itself_is_always_allowed() -> None:
    assert _allows("User-agent: *\nDisallow:\n", "/anything")
    assert _allows("User-agent: *\nDisallow: /\n", "/robots.txt")


def test_percent_encoding_is_compared_decoded() -> None:
    assert not _allows("User-agent: *\nDisallow: /~staff/\n", "/%7Estaff/page")


def test_crawl_delay_is_read() -> None:
    assert parse(SITE).crawl_delay == 8.0
    assert parse("User-agent: *\nDisallow:\n").crawl_delay is None
