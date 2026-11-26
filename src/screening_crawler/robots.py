"""robots.txt, as RFC 9309 defines it.

The standard library's `urllib.robotparser` does not implement the RFC's `*` and `$` path
patterns or its longest-match rule, so a site's own rules could be misread. This module does:

- the group whose user-agent token matches ours (case-insensitive) wins; otherwise `*`;
- within the group, the longest matching path wins; on a tie, `Allow` wins;
- `*` matches any run of characters and `$` anchors the end of the path;
- `Crawl-delay` (not in the RFC, but widely published) is read and honoured as a minimum pace.

What an unavailable or unreachable robots.txt means is decided by the caller (traffic.py), also
per the RFC: 4xx means no rules; 5xx or a network failure means do not crawl.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

AGENT_TOKEN = "screening-crawler"


@dataclass(frozen=True, slots=True)
class _Rule:
    allow: bool
    pattern: str
    regex: re.Pattern[str]


def _compile(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = ".*".join(re.escape(part) for part in body.split("*"))
    return re.compile(regex + ("$" if anchored else ""))


def _normalise_path(path: str) -> str:
    # Compare decoded paths so "%7E" and "~" are the same character (RFC 9309, 2.2.2).
    return unquote(path) or "/"


@dataclass(frozen=True, slots=True)
class RobotsRules:
    rules: tuple[_Rule, ...] = ()
    crawl_delay: float | None = None
    allow_all: bool = False
    disallow_all: bool = False

    @classmethod
    def allowing_everything(cls) -> RobotsRules:
        return cls(allow_all=True)

    @classmethod
    def disallowing_everything(cls) -> RobotsRules:
        return cls(disallow_all=True)

    def allows(self, url: str) -> bool:
        if self.allow_all:
            return True
        if self.disallow_all:
            return False
        parts = urlsplit(url)
        target = _normalise_path(parts.path + (f"?{parts.query}" if parts.query else ""))
        if target == "/robots.txt":
            return True
        best: _Rule | None = None
        for rule in self.rules:
            if not rule.regex.match(target):
                continue
            longer = best is None or len(rule.pattern) > len(best.pattern)
            tie_allow = best is not None and len(rule.pattern) == len(best.pattern) and rule.allow
            if longer or tie_allow:
                best = rule
        return True if best is None else best.allow


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    lines: list[tuple[str, str]] = field(default_factory=list)


def parse(text: str, agent: str = AGENT_TOKEN) -> RobotsRules:
    groups: list[_Group] = []
    current: _Group | None = None
    reading_agents = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        name, value = (part.strip() for part in line.split(":", 1))
        name = name.lower()
        if name == "user-agent":
            if current is None or not reading_agents:
                current = _Group()
                groups.append(current)
            current.agents.append(value.lower())
            reading_agents = True
        elif name in {"allow", "disallow", "crawl-delay"} and current is not None:
            current.lines.append((name, value))
            reading_agents = False

    token = agent.lower()
    matching = [g for g in groups if token in g.agents]
    if not matching:
        matching = [g for g in groups if "*" in g.agents]
    rules: list[_Rule] = []
    delay: float | None = None
    for group in matching:  # several groups for the same agent are combined (RFC 9309, 2.2.1)
        for name, value in group.lines:
            if name == "crawl-delay":
                try:
                    delay = max(delay or 0.0, float(value))
                except ValueError:
                    continue
            elif value:  # an empty Disallow allows everything; an empty Allow says nothing
                rules.append(_Rule(name == "allow", value, _compile(_normalise_path(value))))
    return RobotsRules(rules=tuple(rules), crawl_delay=delay)
