"""Whether an attached image is whole.

The coding agent's tool decodes the images it is given and refuses a damaged one, which fails the
whole run long after the person who attached it has moved on. So each image is walked to its end
when it is attached, which finds a cut-off or half-saved file. Pixels are not decoded: damage
inside the picture data of a file that is otherwise complete is not found here.

Bytes after the end of an image are allowed (phones and editors append their own data).
"""

from __future__ import annotations

import re
import zlib

#: A JPEG marker: ``FF`` and a code. ``FF 00`` (an escaped data byte), the restart markers
#: ``D0``-``D7`` and fill bytes are part of the picture data around them.
_JPEG_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
#: Markers that stand alone, with no length after them.
_JPEG_BARE = frozenset({0x01, 0xD8})
_JPEG_END = 0xD9
_JPEG_SCAN = 0xDA
_WEBP_PICTURES = (b"VP8 ", b"VP8L", b"ANMF")


def _whole_png(data: bytes) -> bool:
    """A header, picture data and the closing chunk, every needed chunk with a matching checksum."""
    position, has_picture = 8, False
    while position + 12 <= len(data):
        length = int.from_bytes(data[position : position + 4], "big")
        kind = data[position + 4 : position + 8]
        end = position + 12 + length
        if end > len(data) or (position == 8 and (kind != b"IHDR" or length != 13)):
            return False
        # A capital first letter marks a chunk the picture needs; decoders skip a bad other one.
        if kind[:1].isupper():
            checksum = int.from_bytes(data[end - 4 : end], "big")
            if zlib.crc32(data[position + 4 : end - 4]) != checksum:
                return False
        if kind == b"IEND":
            return has_picture
        has_picture = has_picture or kind == b"IDAT"
        position = end
    return False


def _whole_jpeg(data: bytes) -> bool:
    """Every segment complete, picture data, and the end marker."""
    position, has_picture = 2, False
    while (found := _JPEG_MARKER.search(data, position)) is not None:
        marker = data[found.start() + 1]
        position = found.end()
        if marker == _JPEG_END:
            return has_picture
        if marker in _JPEG_BARE:
            continue
        length = int.from_bytes(data[position : position + 2], "big")
        if length < 2 or position + length > len(data):
            return False
        position += length
        has_picture = has_picture or marker == _JPEG_SCAN
    return False


def _whole_webp(data: bytes) -> bool:
    """As long as it says it is, with every chunk complete and one holding a picture."""
    end = 8 + int.from_bytes(data[4:8], "little")
    if end > len(data):
        return False
    position, has_picture = 12, False
    while position + 8 <= end:
        kind = data[position : position + 4]
        size = int.from_bytes(data[position + 4 : position + 8], "little")
        if position + 8 + size > end:
            return False
        has_picture = has_picture or kind in _WEBP_PICTURES
        position += 8 + size + (size & 1)  # chunks start on even offsets
    return has_picture


_CHECKS = {"image/png": _whole_png, "image/jpeg": _whole_jpeg, "image/webp": _whole_webp}


def is_whole(data: bytes, media_type: str) -> bool:
    """Whether ``data``, which starts like a ``media_type`` image, is a complete one."""
    return _CHECKS[media_type](data)


__all__ = ["is_whole"]
