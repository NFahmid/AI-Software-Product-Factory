"""Small complete images for tests. ``label`` makes two of them differ."""

from __future__ import annotations

import struct
import zlib


def png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(side: int = 1, label: bytes = b"") -> bytes:
    """A real red square, one that any decoder opens."""
    rows = b"".join(b"\x00" + b"\xff\x00\x00" * side for _ in range(side))
    header = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", header)
        + (png_chunk(b"tEXt", b"label\x00" + label) if label else b"")
        + png_chunk(b"IDAT", zlib.compress(rows))
        + png_chunk(b"IEND", b"")
    )


def jpeg_segment(marker: int, body: bytes) -> bytes:
    return bytes((0xFF, marker)) + struct.pack(">H", len(body) + 2) + body


def jpeg(label: bytes = b"") -> bytes:
    """Complete in structure; the picture data is made up, so no decoder would show it."""
    return (
        b"\xff\xd8"
        + jpeg_segment(0xE0, b"JFIF\x00" + label)
        + jpeg_segment(0xDA, b"\x01\x01\x00\x00\x3f\x00")
        + b"\x12\x34\x56"
        + b"\xff\xd9"
    )


def webp_chunk(kind: bytes, data: bytes) -> bytes:
    return kind + struct.pack("<I", len(data)) + data + b"\x00" * (len(data) & 1)


def riff(*chunks: bytes) -> bytes:
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def webp(label: bytes = b"") -> bytes:
    """Complete in structure; the picture data is made up, so no decoder would show it."""
    return riff(webp_chunk(b"VP8L", b"\x2f\x00\x00\x00\x00" + label))
