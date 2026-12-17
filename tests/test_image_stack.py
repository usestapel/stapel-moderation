"""The CDN image stack is part of this suite's environment.

stapel-cdn >= 0.34 re-encodes every uploaded image with libvips in a child
process. Without pyvips + libvips each upload answers 503
``image_decoder_unavailable`` (0.34.0: 400 ``image_not_sanitizable``) and the
media-claim proofs fail for a reason that has nothing to do with claims. This
test fails first and says so.
"""
from __future__ import annotations

import struct
import zlib

import pytest


def _png(width: int, height: int) -> bytes:
    """A real, decodable RGB PNG generated here (no fixture file)."""

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    rows = b"".join(
        b"\x00" + bytes(v for x in range(width) for v in (x * 7 % 256, y * 11 % 256, 128))
        for y in range(height)
    )
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def test_the_image_stack_is_installed():
    try:
        import pyvips
    except (ImportError, OSError) as exc:
        pytest.fail(
            f"pyvips/libvips not loadable ({exc}): install stapel-cdn[images] and the libvips "
            "system package (CI: apt libvips-dev; macOS: brew install vips)"
        )
    image = pyvips.Image.new_from_buffer(_png(9, 5), "")
    assert (image.width, image.height) == (9, 5)

    try:  # the sanitiser child exists from stapel-cdn 0.34
        from stapel_cdn.geostrip import LocationStripRefused, sanitize_image
    except ImportError:
        return
    try:
        clean = sanitize_image(_png(9, 5))
    except LocationStripRefused as exc:
        pytest.fail(f"the CDN sanitiser child refused a valid PNG: {exc.reason}")
    assert (clean.width, clean.height) == (9, 5)
