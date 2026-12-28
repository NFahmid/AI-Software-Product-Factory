"""Whether an image is whole. Pure functions: no files, no database."""

from __future__ import annotations

import random
import struct
import zlib

import pytest

from gtaf_factory.orchestrator.attachments.images import is_whole
from tests.orchestrator.attachments.images import (
    jpeg,
    jpeg_segment,
    png,
    png_chunk,
    riff,
    webp,
    webp_chunk,
)

SIGNATURE = b"\x89PNG\r\n\x1a\n"
HEADER = png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
PICTURE = png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
END = png_chunk(b"IEND", b"")
SCAN = jpeg_segment(0xDA, b"\x01\x01\x00\x00\x3f\x00")
IMAGES = {"image/png": png(8, b"x"), "image/jpeg": jpeg(), "image/webp": webp(b"odd")}
#: As many bytes as it takes to tell which kind an image claims to be.
SIGNATURE_BYTES = {"image/png": 8, "image/jpeg": 3, "image/webp": 12}


def bad_checksum(chunk: bytes) -> bytes:
    return chunk[:-1] + bytes((chunk[-1] ^ 1,))


@pytest.mark.parametrize("media_type", IMAGES)
def test_a_complete_image_is_whole_even_with_data_after_its_end(media_type: str) -> None:
    data = IMAGES[media_type]

    assert is_whole(data, media_type)
    assert is_whole(data + b"appended by the phone", media_type)


@pytest.mark.parametrize("media_type", IMAGES)
def test_an_image_cut_off_anywhere_is_not_whole(media_type: str) -> None:
    data = IMAGES[media_type]
    cuts = range(SIGNATURE_BYTES[media_type], len(data))
    # A chunk of odd length is followed by a padding byte that the length counts.
    assert not [cut for cut in cuts if is_whole(data[:cut], media_type)]


@pytest.mark.parametrize(
    "data",
    [
        SIGNATURE + HEADER + END,  # no picture
        SIGNATURE + PICTURE + END,  # no header
        SIGNATURE + HEADER + PICTURE,  # never closed
        SIGNATURE + bad_checksum(HEADER) + PICTURE + END,
        SIGNATURE + HEADER + bad_checksum(PICTURE) + END,
        SIGNATURE + b"body",
    ],
)
def test_a_png_needs_its_parts_and_their_checksums(data: bytes) -> None:
    assert not is_whole(data, "image/png")


def test_a_png_with_a_bad_checksum_in_an_optional_chunk_is_accepted() -> None:
    note = bad_checksum(png_chunk(b"tEXt", b"made by\x00a tool"))

    assert is_whole(SIGNATURE + HEADER + note + PICTURE + END, "image/png")


@pytest.mark.parametrize(
    "data",
    [
        b"\xff\xd8\xff\xd9",  # no picture
        b"\xff\xd8" + jpeg_segment(0xE0, b"JFIF") + b"\xff\xd9",
        b"\xff\xd8" + SCAN + b"\x12\x34",  # the end marker is missing
        b"\xff\xd8\xff\xe0body",
        # The end of a thumbnail inside a segment is not the end of the picture.
        b"\xff\xd8" + jpeg_segment(0xE1, SCAN + b"\xff\xd9") + SCAN + b"\x12",
        b"\xff\xd8\xff\xe0\x00\x00" + SCAN + b"\xff\xd9",  # an impossible length
    ],
)
def test_a_jpeg_needs_picture_data_and_its_end(data: bytes) -> None:
    assert not is_whole(data, "image/jpeg")


def test_a_jpeg_may_have_several_scans_restarts_escaped_bytes_and_padding() -> None:
    picture = b"\x12\xff\x00\x34\xff\xd0\x56\xff\xd7\x78"
    data = b"\xff\xd8" + SCAN + picture + jpeg_segment(0xC4, b"table") + SCAN + picture

    assert is_whole(data + b"\xff\xff\xff\xd9", "image/jpeg")


@pytest.mark.parametrize(
    "data",
    [
        riff(webp_chunk(b"EXIF", b"camera")),  # no picture
        riff(b"VP8L" + struct.pack("<I", 500) + b"short"),  # a chunk longer than the file
        b"RIFF\x10\x00\x00\x00WEBPbody",
    ],
)
def test_a_webp_needs_complete_chunks_and_a_picture(data: bytes) -> None:
    assert not is_whole(data, "image/webp")


@pytest.mark.parametrize("kind", [b"VP8 ", b"VP8L", b"ANMF"])
def test_a_webp_is_accepted_with_any_kind_of_picture_after_other_chunks(kind: bytes) -> None:
    data = riff(webp_chunk(b"VP8X", b"flags"), webp_chunk(kind, b"picture"))

    assert is_whole(data, "image/webp")


@pytest.mark.parametrize("media_type", IMAGES)
def test_arbitrary_damage_is_answered_without_raising(media_type: str) -> None:
    chance = random.Random(1)
    signature = IMAGES[media_type][: SIGNATURE_BYTES[media_type]]
    for _ in range(500):
        data = signature + chance.randbytes(chance.randrange(200))
        assert is_whole(data, media_type) in (True, False)
        damaged = bytearray(IMAGES[media_type])
        damaged[chance.randrange(len(damaged))] = chance.randrange(256)
        assert is_whole(bytes(damaged), media_type) in (True, False)
