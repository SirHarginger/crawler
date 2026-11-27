"""Concrete network transport for live acquisition.

``acquisition.FetchTransport`` is deliberately a ``Protocol`` — the docs call
it "a network boundary implemented by deployments, never by projection code."
``storage.BlobStore`` follows the same pattern but still ships one safe first
implementation (``LocalBlobStore``) so the repository is not abstract end to
end. ``HttpFetchTransport`` is that same "one safe first deployment" for
fetching: a plain standard-library HTTP client with conditional-GET support,
captured redirect chains, bounded reads, and retry with backoff. Deployments
remain free to substitute their own transport; nothing in this repository
should need to before it can run against a real publisher.
"""

from __future__ import annotations

import email.message
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPMessage, HTTPResponse
from typing import Any

from . import __version__
from .acquisition import FetchRequest, FetchResponse
from .errors import FetchError, NameNotResolved
from .metering import TrafficMeter, headers_size, request_size
from .model import RedirectHop
from .traffic import HostGate, host_of, is_name_failure

_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})


class _TransientFetchFailure(Exception):
    """Internal retry signal. Never escapes ``HttpFetchTransport.fetch``."""


class _RecordingRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Records every hop instead of only exposing the final destination."""

    def __init__(self) -> None:
        super().__init__()
        self.hops: list[RedirectHop] = []

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        self.hops.append(
            RedirectHop(url=req.full_url, status=code, location=headers.get("Location"))
        )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _PassThroughNotModifiedHandler(urllib.request.BaseHandler):
    """Lets HTTP 304 through as a normal response instead of raising."""

    def http_error_304(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: email.message.Message,
    ) -> Any:
        fp.status = code
        return fp


@dataclass(frozen=True, slots=True)
class HttpFetchTransport:
    """Fetch over HTTP(S) using only the standard library.

    Every dataset onboarded so far is a plain GET against a publisher
    endpoint, so no third-party HTTP dependency is introduced. Conditional
    requests are the caller's responsibility: pass ``If-None-Match`` and/or
    ``If-Modified-Since`` in ``FetchRequest.headers`` and a publisher that
    supports them will answer with a 304 that this transport returns as a
    normal, non-error ``FetchResponse`` rather than raising.
    """

    timeout: float = 30.0
    max_retries: int = 3
    backoff_seconds: float = 1.0
    max_response_bytes: int = 200 * 1024 * 1024
    # Politeness pacing for sources whose request volume genuinely warrants it (e.g.
    # gh_parliament's per-member profile/portrait fetches): a random 0..jitter_seconds delay
    # before each fetch. Zero for every source that hasn't opted in via
    # `SourceConfig.request_pacing_seconds` -- no behavior change for existing single-request
    # or few-request sources.
    jitter_seconds: float = 0.0
    user_agent: str = f"screening-crawler/{__version__}"
    sleep: Callable[[float], None] = time.sleep
    # traffic.HostGate: per-website pace, robots.txt, back-off and the crawler's identity
    # (docs/decisions/collectors-from-configuration.md). Every attempt passes through it; a
    # paused or disallowed website raises a FetchError subclass, which is never retried here.
    gate: HostGate | None = None
    # metering.TrafficMeter: this run's requests, bytes and waiting time, for the operator.
    meter: TrafficMeter | None = None

    def fetch(self, request: FetchRequest) -> FetchResponse:
        if self.jitter_seconds > 0:
            self.sleep(random.uniform(0, self.jitter_seconds))
        last_error: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            if self.gate is not None:
                waited = time.monotonic()
                try:
                    self.gate.before_request(request.url)
                finally:
                    if self.meter is not None:
                        self.meter.waiting_seconds += time.monotonic() - waited
            started = time.monotonic()
            try:
                response = self._attempt(request)
            except _TransientFetchFailure as exc:
                self._timed(started)
                last_error = exc
                if self.meter is not None:
                    self.meter.failed()
                if attempt == self.max_retries:
                    break
                self.sleep(self.backoff_seconds * (2 ** (attempt - 1)))
                continue
            except Exception:
                self._timed(started)
                raise
            self._timed(started)
            return response
        raise FetchError(
            f"failed to fetch {request.url} after {self.max_retries} attempt(s): {last_error}"
        ) from last_error

    def _timed(self, started: float) -> None:
        if self.meter is not None:
            self.meter.fetching_seconds += time.monotonic() - started

    def _attempt(self, request: FetchRequest) -> FetchResponse:
        redirect_handler = _RecordingRedirectHandler()
        opener = urllib.request.build_opener(redirect_handler, _PassThroughNotModifiedHandler())
        user_agent = self.gate.user_agent if self.gate is not None else self.user_agent
        headers = {"User-Agent": user_agent, **request.headers}
        req = urllib.request.Request(request.url, headers=headers, method="GET")
        host = host_of(request.url)
        if self.meter is not None:
            self.meter.sent(host, request_size("GET", request.url, headers))
        try:
            response = opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if self.meter is not None:
                self.meter.received(host, exc.code, headers_size(dict((exc.headers or {}).items())))
            if self.gate is not None:
                self.gate.after_response(request.url, exc.code, dict((exc.headers or {}).items()))
            if exc.code in _TRANSIENT_STATUSES:
                raise _TransientFetchFailure(f"HTTP {exc.code}") from exc
            raise FetchError(
                f"HTTP {exc.code} fetching {request.url}: {exc.reason}"
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            if is_name_failure(exc):
                # Our DNS or network, not the website: never counted against it, not retried.
                raise NameNotResolved(f"could not look up {request.url}: {exc}") from exc
            if self.gate is not None:
                self.gate.after_failure(request.url, str(exc))
            raise _TransientFetchFailure(str(exc)) from exc

        with response:
            status = response.status
            body = self._read_bounded(response, request.url)
            response_headers = dict(response.headers.items())
        if self.meter is not None:
            self.meter.received(host, status, headers_size(response_headers) + len(body))
        if self.gate is not None:
            self.gate.after_response(request.url, status, response_headers)

        return FetchResponse(
            request_url=request.url,
            status=status,
            headers=response_headers,
            body=body,
            redirects=tuple(redirect_handler.hops),
            publisher_publication_date=response_headers.get("Last-Modified"),
        )

    def _read_bounded(self, response: HTTPResponse, url: str) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > self.max_response_bytes:
                raise FetchError(
                    f"response from {url} exceeded {self.max_response_bytes} byte cap; "
                    "refusing to buffer further"
                )
            chunks.append(chunk)
        return b"".join(chunks)
