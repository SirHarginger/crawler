"""Closed-corpus publisher-image acquisition (Demo D2, screening_crawler.media_image).

Synthetic images only. A stubbed fetcher stands in for the network, so these exercise the
safety policy, content addressing, provenance and failure handling -- not real HTTP.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from screening_crawler.media_image import (
    ImageAcquisitionFailure,
    ImageAcquisitionPolicy,
    MediaImageAcquirer,
    MediaImageAsset,
    image_storage_key,
)
from screening_crawler.model import RedirectHop
from screening_crawler.storage import LocalBlobStore


def _png(width: int, height: int, seed: int = 0) -> bytes:
    """A minimal, real, decodable PNG of the given size (stdlib only). Filled with a varying
    pattern so it does not compress down below the acquirer's tracking-pixel floor."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(
            ">I", zlib.crc32(tag + data) & 0xFFFFFFFF
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    rows = [
        b"\x00" + bytes(
            v
            for x in range(width)
            for v in (
                (x * 7 + y * 13 + seed) % 251,
                (x * 3 + seed) % 253,
                (y * 5 + seed) % 249,
            )
        )
        for y in range(height)
    ]
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )


_IMG_A = _png(96, 96, seed=1)
_IMG_B = _png(120, 96, seed=2)
assert len(_IMG_A) > 512 and len(_IMG_B) > 512


class _StubFetcher:
    """Maps URL -> (status, final_url, content_type, body, redirects). Records call order."""

    def __init__(self, responses: dict[str, tuple]) -> None:
        self._responses = responses
        self.calls: list[str] = []

    def __call__(self, url: str, *, policy: ImageAcquisitionPolicy):
        self.calls.append(url)
        if url not in self._responses:
            from screening_crawler.media_image import ImageAcquisitionError

            raise ImageAcquisitionError("stub: no response configured")
        return self._responses[url]


def _acquirer(tmp_path: Path, responses: dict[str, tuple]) -> tuple[MediaImageAcquirer, _StubFetcher]:
    store = LocalBlobStore(tmp_path / "blobs")
    fetcher = _StubFetcher(responses)
    return MediaImageAcquirer(store, fetcher=fetcher), fetcher


_MYJOY = "https://www.myjoyonline.com/wp-content/uploads/2026/09/photo.png"
_GRAPHIC = "https://www.graphic.com.gh/images/2026/sep/03/photo.png"


def test_allowed_host_image_is_acquired_and_content_addressed(tmp_path: Path) -> None:
    acq, _ = _acquirer(tmp_path, {_MYJOY: (200, _MYJOY, "image/png", _IMG_A, ())})
    asset = acq.acquire(_MYJOY, source_key="gh_myjoyonline_news",
                        article_canonical_url="https://www.myjoyonline.com/a-story/")

    assert isinstance(asset, MediaImageAsset)
    assert asset.mime_type == "image/png"
    assert asset.width == 96 and asset.height == 96
    assert asset.byte_size == len(_IMG_A)
    assert asset.content_sha256 == asset.asset_id
    assert asset.storage_key == image_storage_key(asset.content_sha256, "image/png")
    # bytes really landed in the store, under the content-addressed key
    assert (tmp_path / "blobs" / asset.storage_key).exists()


def test_a_host_outside_the_publisher_allowlist_is_refused(tmp_path: Path) -> None:
    evil = "https://images.example.com/x.png"
    acq, fetcher = _acquirer(tmp_path, {evil: (200, evil, "image/png", _IMG_A, ())})
    result = acq.acquire(evil, source_key="gh_myjoyonline_news", article_canonical_url="u")
    assert isinstance(result, ImageAcquisitionFailure)
    assert "not a permitted publisher image host" in result.reason
    assert fetcher.calls == [], "a disallowed host must be rejected before any fetch"


def test_youtube_embed_host_is_not_a_publisher_image_host(tmp_path: Path) -> None:
    yt = "https://www.youtube.com/vi/abc123/hqdefault.jpg"
    acq, _ = _acquirer(tmp_path, {yt: (200, yt, "image/jpeg", _IMG_A, ())})
    result = acq.acquire(yt, source_key="gh_myjoyonline_news", article_canonical_url="u")
    assert isinstance(result, ImageAcquisitionFailure)


@pytest.mark.parametrize("bad_scheme", ["file:///etc/passwd", "data:image/png;base64,AAAA",
                                        "ftp://www.myjoyonline.com/x.png"])
def test_non_http_schemes_are_refused(tmp_path: Path, bad_scheme: str) -> None:
    acq, _ = _acquirer(tmp_path, {})
    result = acq.acquire(bad_scheme, source_key="s", article_canonical_url="u")
    assert isinstance(result, ImageAcquisitionFailure)


def test_a_private_address_literal_is_refused(tmp_path: Path) -> None:
    acq, fetcher = _acquirer(tmp_path, {})
    for target in ("http://169.254.169.254/latest/meta-data/",
                   "http://127.0.0.1/x.png", "http://10.0.0.5/x.png"):
        result = acq.acquire(target, source_key="s", article_canonical_url="u")
        assert isinstance(result, ImageAcquisitionFailure)
    assert fetcher.calls == []


def test_a_redirect_that_stays_on_allowed_hosts_is_fine(tmp_path: Path) -> None:
    hops = (RedirectHop(url=_MYJOY, status=301, location=_GRAPHIC),)
    acq, _ = _acquirer(tmp_path, {_MYJOY: (200, _GRAPHIC, "image/png", _IMG_A, hops)})
    asset = acq.acquire(_MYJOY, source_key="gh_myjoyonline_news", article_canonical_url="u")
    assert isinstance(asset, MediaImageAsset)
    assert asset.final_image_url == _GRAPHIC
    assert len(asset.redirects) == 1


def test_a_redirect_to_a_disallowed_host_is_rejected(tmp_path: Path) -> None:
    off = "https://cdn.evil.example/x.png"
    hops = (RedirectHop(url=_MYJOY, status=302, location=off),)
    # the stub reports the hop; the real _StrictRedirectHandler would have raised, so simulate
    # by having the fetcher return the chain and letting post-hoc validation catch it too
    acq, _ = _acquirer(tmp_path, {_MYJOY: (200, off, "image/png", _IMG_A, hops)})
    result = acq.acquire(_MYJOY, source_key="s", article_canonical_url="u")
    assert isinstance(result, ImageAcquisitionFailure)


def test_html_served_as_an_image_is_rejected(tmp_path: Path) -> None:
    html = b"<!doctype html><html><body>404 not found</body></html>" * 20
    acq, _ = _acquirer(tmp_path, {_MYJOY: (200, _MYJOY, "image/png", html, ())})
    result = acq.acquire(_MYJOY, source_key="s", article_canonical_url="u")
    assert isinstance(result, ImageAcquisitionFailure)
    assert "not a recognizable" in result.reason


def test_wrong_declared_content_type_is_rejected(tmp_path: Path) -> None:
    acq, _ = _acquirer(tmp_path, {_MYJOY: (200, _MYJOY, "text/html", _IMG_A, ())})
    result = acq.acquire(_MYJOY, source_key="s", article_canonical_url="u")
    assert isinstance(result, ImageAcquisitionFailure)


def test_oversized_response_is_rejected(tmp_path: Path) -> None:
    acq, _ = _acquirer(tmp_path, {_MYJOY: (200, _MYJOY, "image/png", _IMG_A, ())})
    acq._policy = ImageAcquisitionPolicy(max_bytes=len(_IMG_A) - 1)  # noqa: SLF001 -- test tighten
    result = acq.acquire(_MYJOY, source_key="s", article_canonical_url="u")
    assert isinstance(result, ImageAcquisitionFailure)
    assert "cap" in result.reason


def test_a_transport_failure_returns_a_failure_never_raises(tmp_path: Path) -> None:
    acq, _ = _acquirer(tmp_path, {})  # any URL -> stub raises ImageAcquisitionError
    result = acq.acquire(_MYJOY, source_key="gh_myjoyonline_news",
                         article_canonical_url="https://www.myjoyonline.com/a/")
    assert isinstance(result, ImageAcquisitionFailure)
    assert result.article_canonical_url == "https://www.myjoyonline.com/a/"
    # the Article URL is preserved so the engine can record "image missing" against it


def test_same_bytes_under_two_urls_are_one_content_addressed_asset(tmp_path: Path) -> None:
    url2 = "https://www.graphic.com.gh/images/2026/sep/03/same.png"
    acq, _ = _acquirer(tmp_path, {
        _MYJOY: (200, _MYJOY, "image/png", _IMG_A, ()),
        url2: (200, url2, "image/png", _IMG_A, ()),
    })
    a1 = acq.acquire(_MYJOY, source_key="gh_myjoyonline_news", article_canonical_url="u1")
    a2 = acq.acquire(url2, source_key="gh_graphic_news", article_canonical_url="u2")
    assert isinstance(a1, MediaImageAsset) and isinstance(a2, MediaImageAsset)
    assert a1.content_sha256 == a2.content_sha256  # identical bytes -> one asset id
    assert a1.storage_key == a2.storage_key
    # provenance stays URL-specific
    assert a1.source_image_url != a2.source_image_url
    assert a1.source_key != a2.source_key


def test_different_bytes_are_different_assets(tmp_path: Path) -> None:
    url2 = "https://www.graphic.com.gh/images/x.png"
    acq, _ = _acquirer(tmp_path, {
        _MYJOY: (200, _MYJOY, "image/png", _IMG_A, ()),
        url2: (200, url2, "image/png", _IMG_B, ()),
    })
    a1 = acq.acquire(_MYJOY, source_key="s", article_canonical_url="u")
    a2 = acq.acquire(url2, source_key="s", article_canonical_url="u")
    assert isinstance(a1, MediaImageAsset) and isinstance(a2, MediaImageAsset)
    assert a1.content_sha256 != a2.content_sha256


def test_reacquiring_the_same_url_is_idempotent_in_the_store(tmp_path: Path) -> None:
    acq, fetcher = _acquirer(tmp_path, {_MYJOY: (200, _MYJOY, "image/png", _IMG_A, ())})
    a1 = acq.acquire(_MYJOY, source_key="s", article_canonical_url="u")
    a2 = acq.acquire(_MYJOY, source_key="s", article_canonical_url="u")
    assert isinstance(a1, MediaImageAsset) and isinstance(a2, MediaImageAsset)
    assert a1.storage_key == a2.storage_key
    assert len(fetcher.calls) == 2  # the acquirer itself does not cache; the store no-ops the write
    stored = list((tmp_path / "blobs" / "media-images").rglob("*.png"))
    assert len(stored) == 1
