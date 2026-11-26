"""Polite traffic (src/screening_crawler/traffic.py): one pace per website, robots.txt, back-off,
pauses that survive restarts, and an honest identity. A fake clock and a fake robots fetcher:
nothing here touches the network."""

from __future__ import annotations

import socket
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from screening_crawler.acquisition import FetchRequest
from screening_crawler.errors import (
    FetchError,
    HostPaused,
    NameNotResolved,
    RobotsDisallowed,
    RobotsUnreachable,
)
from screening_crawler.traffic import HostGate, TrafficConfig, retry_after_seconds
from screening_crawler.transport import HttpFetchTransport

START = datetime(2026, 11, 1, 3, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += timedelta(seconds=seconds)

    def advance(self, **kwargs: float) -> None:
        self.now += timedelta(**kwargs)


class Robots:
    def __init__(self, answers: dict[str, tuple[int | None, str]] | None = None) -> None:
        self.answers = answers or {}
        self.calls: list[str] = []

    def __call__(self, url: str, user_agent: str) -> tuple[int | None, str]:
        self.calls.append(url)
        assert user_agent.startswith("screening-crawler/")
        return self.answers.get(url, (404, ""))


def _gate(tmp_path: Path, clock: Clock, robots: Robots | None = None, **config: object) -> HostGate:
    return HostGate(
        tmp_path / "hosts",
        TrafficConfig(**config),  # type: ignore[arg-type]
        clock=clock,
        sleep=clock.sleep,
        robots_fetch=robots or Robots(),
    )


def test_requests_to_one_website_are_paced_and_other_websites_are_not_held_up(tmp_path: Path) -> None:
    clock = Clock()
    gate = _gate(tmp_path, clock, min_interval_seconds=5)
    gate.before_request("https://a.gov/list-1.xml")
    gate.before_request("https://a.gov/list-2.xml")
    gate.before_request("https://b.gov/list.xml")
    # robots.txt for a.gov (first request), list-1, then list-2 waits its turn; b.gov's
    # robots.txt and list wait only for b.gov.
    assert clock.slept == [5.0, 5.0, 5.0]


def test_a_crawl_delay_slows_the_pace_and_a_disallowed_page_is_never_requested(tmp_path: Path) -> None:
    clock = Clock()
    robots = Robots({"https://a.gov/robots.txt": (200, "User-agent: *\nDisallow: /private\nCrawl-delay: 8\n")})
    gate = _gate(tmp_path, clock, robots, min_interval_seconds=5)
    gate.before_request("https://a.gov/list.xml")
    gate.before_request("https://a.gov/list.xml")
    assert clock.slept[-1] == 8.0
    with pytest.raises(RobotsDisallowed):
        gate.before_request("https://a.gov/private/x")


def test_robots_txt_is_read_once_a_day(tmp_path: Path) -> None:
    clock = Clock()
    robots = Robots()
    gate = _gate(tmp_path, clock, robots)
    for _ in range(3):
        gate.before_request("https://a.gov/x")
    assert robots.calls == ["https://a.gov/robots.txt"]
    clock.advance(hours=25)
    gate.before_request("https://a.gov/x")
    assert len(robots.calls) == 2


def test_an_unreachable_robots_txt_means_do_not_crawl_unless_a_good_copy_is_held(tmp_path: Path) -> None:
    clock = Clock()
    robots = Robots({"https://a.gov/robots.txt": (503, "")})
    gate = _gate(tmp_path, clock, robots)
    with pytest.raises(RobotsUnreachable):
        gate.before_request("https://a.gov/x")

    good = Robots({"https://b.gov/robots.txt": (200, "User-agent: *\nDisallow: /no\n")})
    gate = _gate(tmp_path, clock, good)
    gate.before_request("https://b.gov/x")
    good.answers["https://b.gov/robots.txt"] = (None, "")
    clock.advance(hours=25)
    gate.before_request("https://b.gov/x")  # the last good copy still applies
    with pytest.raises(RobotsDisallowed):
        gate.before_request("https://b.gov/no")


def test_a_forbidden_robots_txt_means_no_rules(tmp_path: Path) -> None:
    clock = Clock()
    gate = _gate(tmp_path, clock, Robots({"https://a.gov/robots.txt": (403, "")}))
    gate.before_request("https://a.gov/anything")


def test_retry_after_pauses_the_website_and_the_pause_survives_a_restart(tmp_path: Path) -> None:
    clock = Clock()
    gate = _gate(tmp_path, clock)
    gate.before_request("https://a.gov/x")
    gate.after_response("https://a.gov/x", 429, {"Retry-After": "600"})
    with pytest.raises(HostPaused, match="HTTP 429"):
        gate.before_request("https://a.gov/x")
    restarted = _gate(tmp_path, clock)
    with pytest.raises(HostPaused):
        restarted.before_request("https://a.gov/x")
    clock.advance(seconds=601)
    restarted.before_request("https://a.gov/x")


def test_repeated_failures_pause_for_longer_each_time_and_success_resets(tmp_path: Path) -> None:
    clock = Clock()
    gate = _gate(tmp_path, clock, pause_after_failures=3)
    for _ in range(2):
        gate.after_failure("https://a.gov/x", "timed out")
    gate.before_request("https://a.gov/x")  # two failures: not paused yet
    gate.after_response("https://a.gov/x", 500)
    with pytest.raises(HostPaused):
        gate.before_request("https://a.gov/x")
    clock.advance(minutes=61)
    gate.after_failure("https://a.gov/x", "timed out")  # fourth: two hours
    clock.advance(minutes=119)
    with pytest.raises(HostPaused):
        gate.before_request("https://a.gov/x")
    clock.advance(minutes=2)
    gate.before_request("https://a.gov/x")
    gate.after_response("https://a.gov/x", 200)
    assert gate.status()[0]["failures"] == 0


def test_a_missing_page_is_not_the_website_refusing_us(tmp_path: Path) -> None:
    clock = Clock()
    gate = _gate(tmp_path, clock, pause_after_failures=1)
    gate.after_response("https://a.gov/gone", 404)
    gate.before_request("https://a.gov/x")


def test_loopback_is_exempt(tmp_path: Path) -> None:
    clock = Clock()
    robots = Robots()
    gate = _gate(tmp_path, clock, robots)
    for _ in range(3):
        gate.before_request("http://127.0.0.1:8080/x")
    assert clock.slept == [] and robots.calls == []


def test_the_identity_names_the_crawler_and_its_contact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "contact not configured" in TrafficConfig().user_agent
    monkeypatch.setenv("SCREENING_CRAWLER_CONTACT", "compliance@example.org")
    config = TrafficConfig.load(tmp_path / "missing.yml")
    assert config.user_agent.startswith("screening-crawler/")
    assert "+compliance@example.org" in config.user_agent


def test_a_pace_faster_than_one_second_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "traffic.yml"
    path.write_text("defaults:\n  min_interval_seconds: 0.1\n")
    with pytest.raises(ValueError, match="at least 1 second"):
        TrafficConfig.load(path)


def test_retry_after_accepts_seconds_and_dates() -> None:
    assert retry_after_seconds("120", START) == 120
    assert retry_after_seconds("Sun, 01 Nov 2026 03:10:00 GMT", START) == 600
    assert retry_after_seconds("soon", START) is None


class _Recorder:
    """A stand-in gate: records the transport's calls in order."""

    user_agent = "screening-crawler/test (+test)"

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    def before_request(self, url: str) -> None:
        self.calls.append(("before", url.rsplit("/", 1)[-1]))

    def after_response(self, url: str, status: int, headers: object = None) -> None:
        self.calls.append(("after", status))

    def after_failure(self, url: str, reason: str) -> None:
        self.calls.append(("failure", reason))


def test_the_transport_reports_every_attempt_and_sends_the_identity() -> None:
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            seen.append(self.headers.get("User-Agent", ""))
            self.send_response(503 if self.path == "/busy" else 200)
            self.end_headers()
            self.wfile.write(b"ok")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        gate = _Recorder()
        transport = HttpFetchTransport(max_retries=2, sleep=lambda _: None, gate=gate)  # type: ignore[arg-type]
        assert transport.fetch(FetchRequest(url=f"{base}/list", headers={})).status == 200
        with pytest.raises(FetchError):
            transport.fetch(FetchRequest(url=f"{base}/busy", headers={}))
    finally:
        server.shutdown()
    assert gate.calls == [
        ("before", "list"), ("after", 200),
        ("before", "busy"), ("after", 503), ("before", "busy"), ("after", 503),
    ]
    assert seen[0] == "screening-crawler/test (+test)"


def test_a_paused_website_is_not_retried_by_the_transport(tmp_path: Path) -> None:
    class Paused(_Recorder):
        def before_request(self, url: str) -> None:
            raise HostPaused("paused")

    with pytest.raises(HostPaused):
        HttpFetchTransport(max_retries=3, gate=Paused()).fetch(  # type: ignore[arg-type]
            FetchRequest(url="https://a.gov/x", headers={})
        )


def _no_dns(*args: object, **kwargs: object) -> object:
    raise socket.gaierror(-3, "Temporary failure in name resolution")


def test_a_failed_name_lookup_is_never_held_against_the_website(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _no_dns)
    clock = Clock()
    gate = HostGate(tmp_path / "hosts", TrafficConfig(pause_after_failures=1), clock=clock, sleep=clock.sleep)
    for _ in range(3):
        with pytest.raises(NameNotResolved):  # robots.txt lookup fails: no verdict recorded
            gate.before_request("https://a.gov/x")
    state = gate.status()[0]
    assert (state["robots"], state["failures"], state["paused_until"]) == (None, 0, None)

    recorder = _Recorder()
    with pytest.raises(NameNotResolved):
        HttpFetchTransport(max_retries=3, gate=recorder).fetch(  # type: ignore[arg-type]
            FetchRequest(url="https://a.gov/x", headers={})
        )
    assert recorder.calls == [("before", "x")]  # not retried, not reported as a failure
