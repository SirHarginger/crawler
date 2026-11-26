"""Closed-corpus publisher-image acquisition (Demo D2, docs/media-crawler-architecture.md).

The crawler side of face retrieval: given an image URL **already recorded** from an approved
NewsArticle, fetch the bytes safely, verify they are a real image, content-address them into a
blob store, and return an auditable ``MediaImageAsset`` (or an ``ImageAcquisitionFailure``).

This layer NEVER discovers pages. It fetches exactly the URLs it is handed. It performs no
face detection, no recognition, no entity association -- it stops at "immutable image bytes +
provenance". Everything visual is the screening engine's job.

Stdlib-only, matching the rest of this crawler. The fetch enforces the publisher-host
allowlist at every redirect hop (not just post-hoc), bounds the response, and rejects
IP-literal / private / loopback targets before the socket is opened.
"""

from __future__ import annotations

import http.client
import ipaddress
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPMessage, HTTPResponse
from typing import Any, Protocol
from urllib.parse import quote, urlparse, urlunparse

from screening_crawler import __version__
from screening_crawler.canonical import sha256_bytes
from screening_crawler.imagevalidate import (
    MIME_EXTENSION,
    DecodedImage,
    ImageRejected,
    decode_and_validate,
    validate_hosts_allowed,
)
from screening_crawler.model import RedirectHop
from screening_crawler.storage import BlobStore

# The six Ghana publishers' own image hosts, verified allowed for image files on 2026-09-03
# (docs/media-face-retrieval.md, "Image host / robots audit"). www.youtube.com is deliberately
# absent: MyJoy embeds a handful of YouTube thumbnails and those are third-party, not
# publisher-hosted, so they are never acquired.
PUBLISHER_IMAGE_HOSTS: frozenset[str] = frozenset(
    {
        "media.3news.com",
        "www.citinewsroom.com",
        "citinewsroom.com",
        "ghanaiantimes.com.gh",
        "www.ghanaiantimes.com.gh",
        "gna.org.gh",
        "www.graphic.com.gh",
        "www.myjoyonline.com",
    }
)


class ImageAcquisitionError(Exception):
    """Transport-level failure (DNS, timeout, HTTP error). Distinct from ``ImageRejected``,
    which means the bytes arrived but are not an acceptable image."""


@dataclass(frozen=True, slots=True)
class ImageAcquisitionPolicy:
    allowed_hosts: frozenset[str] = PUBLISHER_IMAGE_HOSTS
    allowed_schemes: frozenset[str] = frozenset({"https", "http"})
    max_bytes: int = 15 * 1024 * 1024
    min_bytes: int = 512
    max_redirects: int = 5
    timeout_seconds: float = 20.0
    min_dimension: int = 16
    max_dimension: int = 12_000
    user_agent: str = f"screening-crawler/{__version__} (+media-image-acquisition)"


@dataclass(frozen=True, slots=True)
class MediaImageAsset:
    """One successfully acquired, verified, content-addressed publisher image."""

    content_sha256: str
    source_key: str
    article_canonical_url: str
    source_image_url: str
    final_image_url: str
    storage_key: str
    mime_type: str
    byte_size: int
    width: int | None
    height: int | None
    http_status: int
    redirects: tuple[RedirectHop, ...]
    acquired_at: str

    @property
    def asset_id(self) -> str:
        """Content identity -- the same bytes under any URL are the same asset."""
        return self.content_sha256


@dataclass(frozen=True, slots=True)
class ImageAcquisitionFailure:
    source_key: str
    article_canonical_url: str
    source_image_url: str
    reason: str
    http_status: int | None
    acquired_at: str


class _StrictRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Records every hop AND refuses a redirect that leaves the allowed hosts or targets an
    unsafe address -- the redirect is blocked before urllib follows it."""

    def __init__(self, policy: ImageAcquisitionPolicy) -> None:
        super().__init__()
        self._policy = policy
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
        _validate_target(newurl, self._policy)  # raises ImageRejected on a disallowed target
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _Fetcher(Protocol):
    def __call__(
        self, url: str, *, policy: ImageAcquisitionPolicy
    ) -> tuple[int, str, str | None, bytes, tuple[RedirectHop, ...]]: ...


def _is_unsafe_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False  # a hostname, not a literal -- allowlist membership is the real gate
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def normalize_image_url(url: str) -> str:
    """Percent-encode the path and query of an otherwise-valid URL. Publisher CMSes (3News in
    particular) store files with literal spaces and non-ASCII characters in the name; the raw
    string is a valid *reference* but `urllib` rejects it as an unencoded URL. The host and
    scheme are left untouched so the allowlist check still sees the real host."""
    parts = urlparse(url)
    safe_path = quote(parts.path, safe="/%:@!$&'()*+,;=~-._")
    safe_query = quote(parts.query, safe="=&%:@!$'()*+,;/?~-._")
    return urlunparse(parts._replace(path=safe_path, query=safe_query))


def _validate_target(url: str, policy: ImageAcquisitionPolicy) -> None:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in policy.allowed_schemes:
        raise ImageRejected(f"scheme {parsed.scheme!r} is not permitted for image acquisition")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ImageRejected("image URL has no host")
    if _is_unsafe_ip(host):
        raise ImageRejected(f"refusing to fetch from a private/loopback address ({host})")
    if host not in policy.allowed_hosts:
        raise ImageRejected(f"host {host!r} is not a permitted publisher image host")


def _urllib_fetch(
    url: str, *, policy: ImageAcquisitionPolicy
) -> tuple[int, str, str | None, bytes, tuple[RedirectHop, ...]]:
    redirect_handler = _StrictRedirectHandler(policy)
    opener = urllib.request.build_opener(redirect_handler)
    req = urllib.request.Request(url, headers={"User-Agent": policy.user_agent}, method="GET")
    try:
        response: HTTPResponse = opener.open(req, timeout=policy.timeout_seconds)
        with response:
            final_url = response.geturl()
            status = response.status
            content_type = response.headers.get("Content-Type")
            body = _read_bounded(response, policy.max_bytes)
    except urllib.error.HTTPError as exc:
        raise ImageAcquisitionError(f"HTTP {exc.code}: {exc.reason}") from exc
    except ssl.SSLError as exc:
        raise ImageAcquisitionError(f"TLS failure: {exc}") from exc
    except http.client.HTTPException as exc:  # BadStatusLine, IncompleteRead, ... (not OSError)
        raise ImageAcquisitionError(f"malformed HTTP response: {type(exc).__name__}") from exc
    except (urllib.error.URLError, OSError) as exc:  # URLError and TimeoutError are OSErrors
        raise ImageAcquisitionError(f"transport failure: {exc}") from exc
    return status, final_url, content_type, body, tuple(redirect_handler.hops)


def _read_bounded(response: HTTPResponse, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = response.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ImageRejected(f"response exceeded the {max_bytes}-byte image cap")
        chunks.append(chunk)
    return b"".join(chunks)


def image_storage_key(content_sha256: str, mime_type: str) -> str:
    ext = MIME_EXTENSION.get(mime_type, "bin")
    return f"media-images/{content_sha256[:2]}/{content_sha256}.{ext}"


class MediaImageAcquirer:
    """Fetch + verify + content-address one publisher image at a time."""

    def __init__(
        self,
        blob_store: BlobStore,
        *,
        policy: ImageAcquisitionPolicy | None = None,
        fetcher: _Fetcher | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = blob_store
        self._policy = policy or ImageAcquisitionPolicy()
        self._fetch = fetcher or _urllib_fetch
        self._now: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))

    def _timestamp(self) -> str:
        return self._now().isoformat()

    def acquire(
        self, source_image_url: str, *, source_key: str, article_canonical_url: str
    ) -> MediaImageAsset | ImageAcquisitionFailure:
        def fail(reason: str, status: int | None = None) -> ImageAcquisitionFailure:
            return ImageAcquisitionFailure(
                source_key=source_key,
                article_canonical_url=article_canonical_url,
                source_image_url=source_image_url,
                reason=reason,
                http_status=status,
                acquired_at=self._timestamp(),
            )

        try:
            _validate_target(source_image_url, self._policy)
        except ImageRejected as exc:
            return fail(str(exc))
        fetch_url = normalize_image_url(source_image_url)

        try:
            status, final_url, content_type, body, hops = self._fetch(
                fetch_url, policy=self._policy
            )
        except ImageAcquisitionError as exc:
            return fail(str(exc))
        except ImageRejected as exc:  # a blocked redirect surfaces here
            return fail(str(exc))

        if len(hops) > self._policy.max_redirects:
            return fail(f"more than {self._policy.max_redirects} redirects", status)

        # Defence in depth: `_StrictRedirectHandler` already blocks a disallowed redirect
        # target before urllib follows it, but re-check the whole realised chain so a future
        # transport that does not enforce it cannot leak an off-host fetch through.
        try:
            validate_hosts_allowed(
                request_url=source_image_url,
                redirects=hops,
                allowed_hosts=self._policy.allowed_hosts,
            )
        except ImageRejected as exc:
            return fail(str(exc), status)

        try:
            decoded: DecodedImage = decode_and_validate(
                body,
                declared_content_type=content_type,
                min_bytes=self._policy.min_bytes,
                max_bytes=self._policy.max_bytes,
                min_dimension=self._policy.min_dimension,
                max_dimension=self._policy.max_dimension,
            )
        except ImageRejected as exc:
            return fail(str(exc), status)

        content_sha256 = sha256_bytes(body)
        storage_key = image_storage_key(content_sha256, decoded.mime_type)
        try:
            self._store.put_verified(storage_key, body, content_sha256)
        except Exception as exc:  # noqa: BLE001 -- a storage failure is an acquisition failure
            return fail(f"blob store rejected the image: {type(exc).__name__}", status)

        return MediaImageAsset(
            content_sha256=content_sha256,
            source_key=source_key,
            article_canonical_url=article_canonical_url,
            source_image_url=source_image_url,
            final_image_url=final_url,
            storage_key=storage_key,
            mime_type=decoded.mime_type,
            byte_size=len(body),
            width=decoded.width,
            height=decoded.height,
            http_status=status,
            redirects=hops,
            acquired_at=self._timestamp(),
        )
