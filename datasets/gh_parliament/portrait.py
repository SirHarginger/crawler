"""Validation of official MP portrait images fetched from the Parliament of Ghana site.

Ghana Parliament publishes one portrait image per member at a deterministic path derived from
the member's own official numeric id (``cspics/mps/<member_id>.jpg``), confirmed by direct
inspection of both the member roster's thumbnail and the individual profile page's own
``<img>`` tag on 2026-08-27. This module never performs network I/O itself -- it only decides
whether bytes the shared ``HttpFetchTransport`` already fetched are a real, safe portrait.

Per AGENTS.md's media rule, a rejected portrait must never fail the surrounding person record:
every caller catches ``PortraitRejected`` and simply skips that one image.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from screening_crawler.model import RedirectHop

# Below this many bytes, a "photo" is far more likely to be a 1x1 tracking pixel or a shared
# "no photo available" placeholder than a real headshot.
MIN_PORTRAIT_BYTES = 1024
# Well under HttpFetchTransport's 200MB response cap -- a defensive ceiling appropriate for a
# government member-directory thumbnail, not a generic file-download limit.
MAX_PORTRAIT_BYTES = 5 * 1024 * 1024

_JPEG_MAGIC = b"\xff\xd8\xff"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_RIFF_MAGIC = b"RIFF"
_WEBP_MAGIC = b"WEBP"

ALLOWED_MIME_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})


class PortraitRejected(Exception):
    """A fetched image failed validation. Callers skip the portrait, never the person record."""


@dataclass(frozen=True, slots=True)
class DecodedImage:
    mime_type: str
    width: int | None
    height: int | None


def _sniff_mime_type(body: bytes) -> str | None:
    """Real magic-byte sniffing, not a trust of the HTTP Content-Type header -- catches a
    government error page served with a misleading `image/jpeg` header, a real failure mode
    for a scraped photo URL."""
    if body.startswith(_JPEG_MAGIC):
        return "image/jpeg"
    if body.startswith(_PNG_MAGIC):
        return "image/png"
    if body[:4] == _RIFF_MAGIC and body[8:12] == _WEBP_MAGIC:
        return "image/webp"
    return None


def _jpeg_dimensions(body: bytes) -> tuple[int, int] | None:
    """Walk JPEG markers to the first frame-start (SOFn) segment. Dependency-free, matching
    this codebase's existing preference (see ``_RosterHtmlParser``) for stdlib-only parsing
    over adding an image library for one field."""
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
    # Only the simple lossy VP8 bitstream layout is parsed; extended VP8L/VP8X layouts are
    # left unset (None) rather than mis-parsed -- an unknown dimension is safe, a wrong one
    # is not, and Parliament's own images are plain JPEGs in every observed case.
    if len(body) < 30 or body[12:16] != b"VP8 ":
        return None
    width = int.from_bytes(body[26:28], "little") & 0x3FFF
    height = int.from_bytes(body[28:30], "little") & 0x3FFF
    return (width, height) if width and height else None


_DIMENSION_PARSERS = {
    "image/jpeg": _jpeg_dimensions,
    "image/png": _png_dimensions,
    "image/webp": _webp_dimensions,
}


def decode_and_validate(body: bytes, *, declared_content_type: str | None) -> DecodedImage:
    """Reject anything that is not a real, reasonably sized JPEG/PNG/WebP image."""
    if len(body) < MIN_PORTRAIT_BYTES:
        raise PortraitRejected(
            f"image is only {len(body)} bytes; likely a tracking pixel or placeholder"
        )
    if len(body) > MAX_PORTRAIT_BYTES:
        raise PortraitRejected(
            f"image is {len(body)} bytes, exceeds the {MAX_PORTRAIT_BYTES}-byte portrait cap"
        )
    sniffed = _sniff_mime_type(body)
    if sniffed is None:
        raise PortraitRejected(
            "response body is not a recognizable JPEG/PNG/WebP image (rejects HTML-as-image)"
        )
    if declared_content_type is not None:
        declared = declared_content_type.split(";", 1)[0].strip().lower()
        if declared not in ALLOWED_MIME_TYPES:
            raise PortraitRejected(f"declared content-type {declared!r} is not an accepted image type")
    dimensions = _DIMENSION_PARSERS[sniffed](body)
    if dimensions is None:
        return DecodedImage(mime_type=sniffed, width=None, height=None)
    width, height = dimensions
    if width < 8 or height < 8:
        raise PortraitRejected(f"decoded image is {width}x{height}, too small to be a real portrait")
    return DecodedImage(mime_type=sniffed, width=width, height=height)


def validate_same_host(
    *, request_url: str, redirects: tuple[RedirectHop, ...], allowed_host: str
) -> None:
    """Redirect-safety: the original request and every redirect hop's Location must stay on
    the official Parliament host. Takes plain fields (not a `FetchResponse`) so both a
    just-fetched response and an already-captured `Artifact` -- which carry the same
    `request_url`/`redirects` shape but are different types -- can call this the same way."""
    urls = [request_url, *(hop.location for hop in redirects if hop.location)]
    hosts = [urlparse(url).hostname for url in urls if url]
    off_host = sorted({host for host in hosts if host and host != allowed_host})
    if off_host:
        raise PortraitRejected(f"portrait fetch left the official host {allowed_host!r}: {off_host}")
