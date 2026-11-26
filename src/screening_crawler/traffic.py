"""Polite traffic: one queue per website, robots.txt, an honest identity, and back-off.

docs/decisions/collectors-from-configuration.md, "Scheduling and traffic". Every request the run
engine makes goes through `HostGate.before_request` and reports back through `after_response` /
`after_failure`:

- one pace per website, shared by every source on it and by every process (state and an
  exclusive lock live in `<work>/hosts/`), so 95 sources on one site still mean one request at
  a time, at the site's pace;
- robots.txt for every website, read at most once a day, honoured per RFC 9309 (robots.py), and
  its `Crawl-delay` used as a minimum pace;
- `429`/`503` and `Retry-After` pause the website; repeated refusals or failures pause it for
  longer each time (1 hour, doubling, at most a day). A paused website raises `HostPaused`, which
  the run records as not reachable -- never as unchanged, never as a delisting;
- every request carries the same identity: the crawler's name, version and a contact.

Loopback addresses are not publishers and are exempt (tests and local fixtures use them).
"""

from __future__ import annotations

import email.utils
import errno
import fcntl
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from . import __version__
from .errors import HostPaused, NameNotResolved, RobotsDisallowed, RobotsUnreachable
from .robots import AGENT_TOKEN, RobotsRules, parse

CONFIG_PATH = Path(__file__).resolve().parents[2] / "traffic.yml"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
_ROBOTS_MAX_BYTES = 500 * 1024


@dataclass(frozen=True, slots=True)
class TrafficConfig:
    contact: str | None = None
    min_interval_seconds: float = 5.0
    max_parallel_hosts: int = 4
    pause_after_failures: int = 3
    first_pause: timedelta = timedelta(hours=1)
    max_pause: timedelta = timedelta(hours=24)
    robots_ttl: timedelta = timedelta(hours=24)
    robots_retry: timedelta = timedelta(hours=1)
    host_intervals: dict[str, float] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> TrafficConfig:
        raw: dict[str, Any] = {}
        if path.exists():
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        defaults = raw.get("defaults") or {}
        identity = raw.get("identity") or {}
        contact = os.environ.get("SCREENING_CRAWLER_CONTACT") or identity.get("contact")
        config = cls(
            contact=str(contact) if contact else None,
            min_interval_seconds=float(defaults.get("min_interval_seconds", 5.0)),
            max_parallel_hosts=int(defaults.get("max_parallel_hosts", 4)),
            pause_after_failures=int(defaults.get("pause_after_failures", 3)),
            first_pause=timedelta(minutes=float(defaults.get("first_pause_minutes", 60))),
            max_pause=timedelta(hours=float(defaults.get("max_pause_hours", 24))),
            host_intervals={
                str(host).lower(): float(settings["min_interval_seconds"])
                for host, settings in (raw.get("hosts") or {}).items()
                if settings and "min_interval_seconds" in settings
            },
        )
        config.validate()
        return config

    def validate(self) -> None:
        if self.min_interval_seconds < 1:
            raise ValueError("traffic.yml: min_interval_seconds must be at least 1 second")
        if any(value < 1 for value in self.host_intervals.values()):
            raise ValueError("traffic.yml: a host's min_interval_seconds must be at least 1 second")
        if self.max_parallel_hosts < 1 or self.pause_after_failures < 1:
            raise ValueError("traffic.yml: max_parallel_hosts and pause_after_failures must be >= 1")

    @property
    def user_agent(self) -> str:
        contact = f"+{self.contact}" if self.contact else "contact not configured"
        return f"{AGENT_TOKEN}/{__version__} (compliance screening; {contact})"

    def interval_for(self, host: str) -> float:
        return self.host_intervals.get(host, self.min_interval_seconds)


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def is_local(host: str) -> bool:
    return host in LOCAL_HOSTS


@dataclass
class HostState:
    next_allowed_at: str | None = None
    paused_until: str | None = None
    pause_reason: str | None = None
    failures: int = 0
    last_status: int | None = None
    robots_checked_at: str | None = None
    robots_status: str | None = None  # "ok" | "unavailable" | "unreachable"
    robots_text: str | None = None
    robots_last_good_text: str | None = None

    @classmethod
    def load(cls, path: Path) -> HostState:
        if not path.exists():
            return cls()
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    def save(self, path: Path) -> None:
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.__dict__, sort_keys=True, indent=2), encoding="utf-8")
        temporary.replace(path)


RobotsFetch = Callable[[str, str], tuple[int | None, str]]


def is_name_failure(exc: BaseException) -> bool:
    """A failed name lookup or no network route: the request never reached the website."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, socket.gaierror) or getattr(reason, "errno", None) == errno.ENETUNREACH


def fetch_robots(url: str, user_agent: str) -> tuple[int | None, str]:
    """(HTTP status or None when there was no answer, body). Redirects are followed.
    Raises NameNotResolved when the website was never reached."""
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 -- https/http only
            return response.status, response.read(_ROBOTS_MAX_BYTES).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, ""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        if is_name_failure(exc):
            raise NameNotResolved(f"{host_of(url)} could not be looked up: {exc}") from exc
        return None, ""


def retry_after_seconds(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        moment = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (moment - now).total_seconds())


def _parse_time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class HostGate:
    def __init__(
        self,
        root: Path,
        config: TrafficConfig | None = None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        robots_fetch: RobotsFetch = fetch_robots,
    ) -> None:
        self.root = root
        self.config = config or TrafficConfig.load()
        self.clock = clock
        self.sleep = sleep
        self.robots_fetch = robots_fetch
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        root.mkdir(parents=True, exist_ok=True)

    @property
    def user_agent(self) -> str:
        return self.config.user_agent

    def _path(self, host: str) -> Path:
        return self.root / (re.sub(r"[^a-z0-9.-]", "_", host) + ".json")

    @contextmanager
    def _exclusive(self, host: str) -> Iterator[HostState]:
        with self._locks_guard:
            lock = self._locks.setdefault(host, threading.Lock())
        with lock, open(self._path(host).with_suffix(".lock"), "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            state = HostState.load(self._path(host))
            try:
                yield state
            finally:
                state.save(self._path(host))
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _wait_turn(self, host: str, state: HostState, interval: float) -> None:
        ready = _parse_time(state.next_allowed_at)
        if ready is not None:
            wait = (ready - self.clock()).total_seconds()
            if wait > 0:
                self.sleep(wait)
        state.next_allowed_at = (self.clock() + timedelta(seconds=interval)).isoformat()

    def _robots(self, url: str, host: str, state: HostState) -> RobotsRules:
        checked = _parse_time(state.robots_checked_at)
        now = self.clock()
        ttl = self.config.robots_retry if state.robots_status == "unreachable" else self.config.robots_ttl
        if checked is None or now - checked >= ttl:
            self._wait_turn(host, state, self.config.interval_for(host))
            parts = urlsplit(url)
            status, text = self.robots_fetch(f"{parts.scheme}://{parts.netloc}/robots.txt", self.user_agent)
            state.robots_checked_at = self.clock().isoformat()
            if status is not None and 200 <= status < 300:
                state.robots_status, state.robots_text = "ok", text
                state.robots_last_good_text = text
            elif status is not None and 400 <= status < 500 and status != 429:
                state.robots_status, state.robots_text = "unavailable", None
            else:
                state.robots_status, state.robots_text = "unreachable", None
        if state.robots_status == "ok":
            return parse(state.robots_text or "")
        if state.robots_status == "unavailable":
            return RobotsRules.allowing_everything()
        if state.robots_last_good_text is not None:
            return parse(state.robots_last_good_text)  # RFC 9309 allows a cached copy
        raise RobotsUnreachable(f"robots.txt for {host} could not be read; not crawling it for now")

    def before_request(self, url: str) -> None:
        host = host_of(url)
        if is_local(host):
            return
        with self._exclusive(host) as state:
            paused = _parse_time(state.paused_until)
            if paused is not None and self.clock() < paused:
                raise HostPaused(
                    f"{host} is paused until {paused.isoformat()} ({state.pause_reason or 'refusals'})"
                )
            rules = self._robots(url, host, state)
            if not rules.allows(url):
                raise RobotsDisallowed(f"robots.txt for {host} does not allow {urlsplit(url).path}")
            interval = max(self.config.interval_for(host), rules.crawl_delay or 0.0)
            self._wait_turn(host, state, interval)

    def _record_failure(self, state: HostState, reason: str, retry_after: float | None) -> None:
        state.failures += 1
        now = self.clock()
        pause: timedelta | None = None
        if retry_after is not None:
            pause = timedelta(seconds=min(retry_after, self.config.max_pause.total_seconds()))
        if state.failures >= self.config.pause_after_failures:
            doubling = self.config.first_pause * 2 ** (state.failures - self.config.pause_after_failures)
            escalated = min(doubling, self.config.max_pause)
            pause = max(pause or timedelta(0), escalated)
        if pause is not None and pause > timedelta(0):
            state.paused_until = (now + pause).isoformat()
            state.pause_reason = reason

    def after_response(self, url: str, status: int, headers: dict[str, str] | None = None) -> None:
        host = host_of(url)
        if is_local(host):
            return
        with self._exclusive(host) as state:
            state.last_status = status
            if status < 400 or status in {404, 410}:
                # A missing page is not the website refusing us.
                if status < 400:
                    state.failures, state.paused_until, state.pause_reason = 0, None, None
                return
            lowered = {k.lower(): v for k, v in (headers or {}).items()}
            retry_after = retry_after_seconds(lowered.get("retry-after"), self.clock())
            self._record_failure(state, f"HTTP {status}", retry_after if status in {429, 503} else None)

    def after_failure(self, url: str, reason: str) -> None:
        host = host_of(url)
        if is_local(host):
            return
        with self._exclusive(host) as state:
            state.last_status = None
            self._record_failure(state, reason[:200], None)

    def status(self) -> list[dict[str, Any]]:
        rows = []
        for path in sorted(self.root.glob("*.json")):
            state = HostState.load(path)
            rows.append(
                {
                    "host": path.stem,
                    "paused_until": state.paused_until,
                    "pause_reason": state.pause_reason,
                    "failures": state.failures,
                    "last_status": state.last_status,
                    "robots": state.robots_status,
                }
            )
        return rows
