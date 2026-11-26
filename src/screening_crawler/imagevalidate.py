"""Dependency-free validation of fetched image bytes: real magic-byte sniffing, stdlib-only
dimension parsing for JPEG/PNG/WebP, and redirect-chain host checks.

Generalised from ``datasets/gh_parliament/portrait.py`` (which validated one government
portrait per member) so the media-image acquisition layer (``screening_crawler.media_image``,
Demo D2) can reuse exactly the same safe decoding without adding an image library to this
stdlib-only crawler. ``portrait.py`` keeps its own portrait-specific byte bounds and error
type and delegates the sniffing/dimension work here.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from screening_crawler.model import RedirectHop

ALLOWED_IMAGE_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
MIME_EXTENSION = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}

_JPEG_MAGIC = b"\xff\xd8\xff"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_RIFF_MAGIC = b"RIFF"
_WEBP_MAGIC = b"WEBP"


class ImageRejected(Exception):
    """Fetched bytes are not a real, safe, reasonably-sized JPEG/PNG/WebP image."""


@dataclass(frozen=True, slots=True)
class DecodedImage:
    mime_type: str
    width: int | None
    height: int | None


def sniff_mime_type(body: bytes) -> str | None:
    """Magic-byte sniff, never a trust of the HTTP ``Content-Type`` -- catches an error page
    or HTML served with a misleading ``image/jpeg`` header."""
    if body.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    if body.startswith(_PNG_MAGIC):
        return "image/png"
    if body[:4] == _RIFF_MAGIC and body[8:12] == _WEBP_MAGIC:
        return "image/webp"
    return None


def _jpeg_dimensions(body: bytes) -> tuple[int, int] | None:
    index = 2  # skip the leading 0xFFD8 Start-Of-Image marker
    length = len(body)
    while index + 4 <= length:
        if body[index] != 0xFF:
            index += 1
            continue
        marker = body[index + 1]
        if marker == 0xFF:
            index += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        if marker == 0xD9:  # End-Of-Image with no SOF found
            return None
        if index + 4 > length:
            return None
        segment_length = int.from_bytes(body[index + 2 : index + 4], "big")
        is_sof = 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC)
        if is_sof:
            if index + 9 > length:
                return None
            height = int.from_bytes(body[index + 5 : index + 7], "big")
            width = int.from_bytes(body[index + 7 : index + 9], "big")
            return width, height
        if segment_length < 2:
            return None
        index += 2 + segment_length
    return None


def _png_dimensions(body: bytes) -> tuple[int, int] | None:
    if len(body) < 24:
        return None
    width = int.from_bytes(body[16:20], "big")
    height = int.from_bytes(body[20:24], "big")
    return width, height


def _webp_dimensions(body: bytes) -> tuple[int, int] | None:
    """VP8 (simple lossy), VP8L (lossless) and VP8X (extended) layouts. An unparseable layout
    returns None (unknown is safe; a wrong dimension is not)."""
    if len(body) < 30 or body[12:15] not in (b"VP8", b"VP8"):
        return None
    fourcc = body[12:16]
    if fourcc == b"VP8 " and len(body) >= 30:
        width = int.from_bytes(body[26:28], "little") & 0x3FFF
        height = int.from_bytes(body[28:30], "little") & 0x3FFF
        return (width, height) if width and height else None
    if fourcc == b"VP8L" and len(body) >= 25 and body[20] == 0x2F:
        bits = int.from_bytes(body[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return width, height
    if fourcc == b"VP8X" and len(body) >= 30:
        width = int.from_bytes(body[24:27], "little") + 1
        height = int.from_bytes(body[27:30], "little") + 1
        return width, height
    return None


_DIMENSION_PARSERS = {
    "image/jpeg": _jpeg_dimensions,
    "image/png": _png_dimensions,
    "image/webp": _webp_dimensions,
}


def image_dimensions(body: bytes, mime_type: str) -> tuple[int, int] | None:
    parser = _DIMENSION_PARSERS.get(mime_type)
    return parser(body) if parser else None


def decode_and_validate(
    body: bytes,
    *,
    declared_content_type: str | None,
    min_bytes: int,
    max_bytes: int,
    min_dimension: int = 8,
    max_dimension: int = 20_000,
) -> DecodedImage:
    """Reject anything that is not a real, safely-sized JPEG/PNG/WebP. `error` -> ImageRejected;
    an image whose bytes are fine but whose dimensions cannot be parsed is returned with
    width/height None (the caller decides whether unknown dimensions are acceptable)."""
    if len(body) < min_bytes:
        raise ImageRejected(f"image is only {len(body)} bytes; below the {min_bytes}-byte floor")
    if len(body) > max_bytes:
        raise ImageRejected(f"image is {len(body)} bytes; exceeds the {max_bytes}-byte cap")
    sniffed = sniff_mime_type(body)
    if sniffed is None:
        raise ImageRejected("body is not a recognizable JPEG/PNG/WebP image (rejects HTML-as-image)")
    if declared_content_type is not None:
        declared = declared_content_type.split(";", 1)[0].strip().lower()
        if declared and declared not in ALLOWED_IMAGE_MIME_TYPES:
            raise ImageRejected(f"declared content-type {declared!r} is not an accepted image type")
    dimensions = image_dimensions(body, sniffed)
    if dimensions is None:
        return DecodedImage(mime_type=sniffed, width=None, height=None)
    width, height = dimensions
    if width < min_dimension or height < min_dimension:
        raise ImageRejected(f"decoded image is {width}x{height}; below the {min_dimension}px floor")
    if width > max_dimension or height > max_dimension:
        raise ImageRejected(
            f"decoded image is {width}x{height}; above the {max_dimension}px ceiling "
            "(decompression-bomb guard)"
        )
    return DecodedImage(mime_type=sniffed, width=width, height=height)


def chain_hosts(request_url: str, redirects: tuple[RedirectHop, ...]) -> set[str]:
    """Every distinct host touched: the initial request plus every redirect Location."""
    urls = [request_url, *(hop.location for hop in redirects if hop.location)]
    return {host for url in urls if url and (host := urlparse(url).hostname)}


def validate_hosts_allowed(
    *, request_url: str, redirects: tuple[RedirectHop, ...], allowed_hosts: frozenset[str]
) -> None:
    off = sorted(h for h in chain_hosts(request_url, redirects) if h.lower() not in allowed_hosts)
    if off:
        raise ImageRejected(f"fetch chain left the allowed image hosts: {off}")
