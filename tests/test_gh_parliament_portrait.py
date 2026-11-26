"""Portrait image validation: MIME sniffing, dimension parsing, size bounds, host safety.

Pure unit tests, no HTTP -- validation only ever operates on bytes a transport already fetched.
"""

from __future__ import annotations

import pytest

from datasets.gh_parliament.portrait import (
    MAX_PORTRAIT_BYTES,
    MIN_PORTRAIT_BYTES,
    PortraitRejected,
    decode_and_validate,
    validate_same_host,
)
from screening_crawler.model import RedirectHop


def _minimal_jpeg(width: int = 64, height: int = 64) -> bytes:
    sof0 = bytes(
        [
            0xFF,
            0xC0,  # SOF0
            0x00,
            0x0B,  # segment length = 11
            0x08,  # precision
            (height >> 8) & 0xFF,
            height & 0xFF,
            (width >> 8) & 0xFF,
            width & 0xFF,
            0x01,  # num components
            0x01,
            0x11,
            0x00,
        ]
    )
    # Padding after EOI is irrelevant to dimension parsing (which returns at the first SOF,
    # well before EOI) but pushes fixtures past MIN_PORTRAIT_BYTES like a real photo would be.
    return b"\xff\xd8" + sof0 + b"\xff\xd9" + (b"\x00" * MIN_PORTRAIT_BYTES)


def _minimal_png(width: int = 64, height: int = 64) -> bytes:
    signature = b"\x89PNG\r\n\x1a\n"
    ihdr_data = (
        width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + bytes([8, 6, 0, 0, 0])  # bit depth, color type, compression, filter, interlace
    )
    chunk = len(ihdr_data).to_bytes(4, "big") + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    return signature + chunk + (b"\x00" * MIN_PORTRAIT_BYTES)


def test_valid_jpeg_is_accepted_with_correct_dimensions() -> None:
    image = decode_and_validate(_minimal_jpeg(120, 150), declared_content_type="image/jpeg")
    assert image.mime_type == "image/jpeg"
    assert image.width == 120
    assert image.height == 150


def test_valid_png_is_accepted_with_correct_dimensions() -> None:
    image = decode_and_validate(_minimal_png(200, 100), declared_content_type="image/png")
    assert image.mime_type == "image/png"
    assert image.width == 200
    assert image.height == 100


def test_html_error_page_disguised_as_image_is_rejected() -> None:
    html = b"<html><body>404 Not Found</body></html>" * 40  # clear the size floor
    with pytest.raises(PortraitRejected, match="not a recognizable"):
        decode_and_validate(html, declared_content_type="image/jpeg")


def test_corrupt_bytes_are_rejected() -> None:
    garbage = bytes(range(256)) * 8  # well past the size floor, matches no magic bytes
    with pytest.raises(PortraitRejected, match="not a recognizable"):
        decode_and_validate(garbage, declared_content_type=None)


def test_tracking_pixel_sized_image_is_rejected() -> None:
    tiny = b"\xff\xd8\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xd9"
    assert len(tiny) < MIN_PORTRAIT_BYTES
    with pytest.raises(PortraitRejected, match="tracking pixel"):
        decode_and_validate(tiny, declared_content_type="image/jpeg")


def test_oversized_image_is_rejected() -> None:
    oversized = _minimal_jpeg() + (b"\x00" * (MAX_PORTRAIT_BYTES + 1))
    with pytest.raises(PortraitRejected, match="exceeds the"):
        decode_and_validate(oversized, declared_content_type="image/jpeg")


def test_mismatched_declared_content_type_is_rejected() -> None:
    with pytest.raises(PortraitRejected, match="content-type"):
        decode_and_validate(_minimal_jpeg(), declared_content_type="text/html")


def test_undersized_decoded_dimensions_are_rejected() -> None:
    with pytest.raises(PortraitRejected, match="too small"):
        decode_and_validate(_minimal_jpeg(4, 4), declared_content_type="image/jpeg")


def test_same_host_response_passes() -> None:
    validate_same_host(
        request_url="https://www.parliament.gh/cspics/mps/94278.jpg",
        redirects=(),
        allowed_host="www.parliament.gh",
    )


def test_redirect_to_a_different_host_is_rejected() -> None:
    redirects = (
        RedirectHop(
            url="https://www.parliament.gh/cspics/mps/94278.jpg",
            status=302,
            location="https://evil.example.com/steal.jpg",
        ),
    )
    with pytest.raises(PortraitRejected, match="left the official host"):
        validate_same_host(
            request_url="https://www.parliament.gh/cspics/mps/94278.jpg",
            redirects=redirects,
            allowed_host="www.parliament.gh",
        )
