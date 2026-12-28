"""Which files are accepted, and what happens to them on the way in. No database, no model."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.orchestrator.attachments.intake import (
    MAX_NAME_CHARS,
    AttachmentError,
    AttachmentLimits,
    check_set,
    load_attachment,
    safe_filename,
)
from tests.orchestrator.attachments.images import jpeg, png, webp

PNG, JPEG, WEBP = png(), jpeg(), webp()
LIMITS = AttachmentLimits(max_files=3, max_image_bytes=200, max_text_bytes=100)


def write(folder: Path, name: str, data: bytes) -> Path:
    path = folder / name
    path.write_bytes(data)
    return path


@pytest.mark.parametrize(
    ("name", "data", "media_type"),
    [
        ("a.png", PNG, "image/png"),
        ("a.JPG", JPEG, "image/jpeg"),
        ("a.jpeg", JPEG, "image/jpeg"),
        ("a.webp", WEBP, "image/webp"),
    ],
)
def test_an_image_is_accepted_by_its_contents(
    tmp_path: Path, name: str, data: bytes, media_type: str
) -> None:
    loaded = load_attachment(write(tmp_path, name, data), AttachmentPurpose.MOCKUP, LIMITS)

    assert loaded.kind is AttachmentKind.IMAGE and loaded.media_type == media_type
    assert loaded.content == data and loaded.size_bytes == len(data)
    assert loaded.purpose is AttachmentPurpose.MOCKUP and not loaded.masked


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("a.png", JPEG),  # the name says one thing, the contents another
        ("a.png", b"<svg/>"),
        ("a.webp", b"RIFF\x00\x00\x00\x00WAVEdata"),
        ("a.jpg", b""),
    ],
)
def test_a_file_that_is_not_the_image_it_claims_to_be_is_refused(
    tmp_path: Path, name: str, data: bytes
) -> None:
    with pytest.raises(AttachmentError, match="does not contain"):
        load_attachment(write(tmp_path, name, data), limits=LIMITS)


@pytest.mark.parametrize(("name", "data"), [("a.png", PNG), ("a.jpg", JPEG), ("a.webp", WEBP)])
def test_a_cut_off_image_is_refused(tmp_path: Path, name: str, data: bytes) -> None:
    half = write(tmp_path, name, data[: len(data) // 2 + 6])

    with pytest.raises(AttachmentError, match="damaged or cut off"):
        load_attachment(half, limits=LIMITS)


@pytest.mark.parametrize("name", ["a.pdf", "a.svg", "a.docx", "noextension", ".env"])
def test_other_kinds_of_file_are_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(AttachmentError, match="cannot be attached"):
        load_attachment(write(tmp_path, name, b"data"), limits=LIMITS)


def test_the_size_limit_is_exact(tmp_path: Path) -> None:
    at_limit = PNG + b"x" * (LIMITS.max_image_bytes - len(PNG))
    loaded = load_attachment(write(tmp_path, "ok.png", at_limit), limits=LIMITS)
    assert loaded.size_bytes == LIMITS.max_image_bytes

    with pytest.raises(AttachmentError, match="larger than"):
        load_attachment(write(tmp_path, "big.png", at_limit + b"x"), limits=LIMITS)
    with pytest.raises(AttachmentError, match="larger than"):
        load_attachment(write(tmp_path, "big.md", b"x" * 101), limits=LIMITS)


@pytest.mark.parametrize(
    ("data", "reason"),
    [(b"\xff\xfe\x00a", "UTF-8"), (b"a\x00b", "not a text file"), (b" \n\t", "empty")],
)
def test_a_text_file_must_be_readable_text(tmp_path: Path, data: bytes, reason: str) -> None:
    with pytest.raises(AttachmentError, match=reason):
        load_attachment(write(tmp_path, "a.txt", data), limits=LIMITS)


def test_a_byte_order_mark_is_dropped_and_other_scripts_are_kept(tmp_path: Path) -> None:
    loaded = load_attachment(write(tmp_path, "a.md", "\ufeff# শিরোনাম".encode()), limits=LIMITS)

    assert loaded.content.decode() == "# শিরোনাম" and loaded.media_type == "text/markdown"
    assert loaded.kind is AttachmentKind.TEXT and not loaded.masked


def test_secrets_in_a_text_file_are_masked_and_reported(tmp_path: Path) -> None:
    token = "glpat-" + "a1B2c3D4e5F6g7H8"
    loaded = load_attachment(
        write(tmp_path, "notes.txt", f"use {token} to log in".encode()), limits=LIMITS
    )

    assert loaded.masked and token.encode() not in loaded.content
    assert b"[REDACTED]" in loaded.content


def test_a_link_is_refused_even_when_it_points_at_a_good_file(tmp_path: Path) -> None:
    target = write(tmp_path, "real.png", PNG)
    link = tmp_path / "link.png"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this system cannot create links")

    with pytest.raises(AttachmentError, match="is a link"):
        load_attachment(link, limits=LIMITS)


def test_a_missing_file_and_a_folder_are_refused(tmp_path: Path) -> None:
    with pytest.raises(AttachmentError, match="No such file"):
        load_attachment(tmp_path / "gone.png", limits=LIMITS)

    (tmp_path / "folder.png").mkdir()
    with pytest.raises(AttachmentError, match="not an ordinary file|Cannot read"):
        load_attachment(tmp_path / "folder.png", limits=LIMITS)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on this system")
def test_a_named_pipe_is_refused_without_waiting_for_a_writer(tmp_path: Path) -> None:
    pipe = tmp_path / "pipe.txt"
    os.mkfifo(pipe)

    with pytest.raises(AttachmentError, match="not an ordinary file"):
        load_attachment(pipe, limits=LIMITS)


@pytest.mark.parametrize(
    ("given", "safe"),
    [
        ("../../etc/shot.png", "shot.png"),
        ("C:\\Users\\me\\Screen Shot (1).PNG", "Screen-Shot-1.png"),
        ("--model=x.md", "model-x.md"),
        (".hidden.txt", "hidden.txt"),
        ("ছবি.png", "file.png"),
        ("a;rm -rf $HOME.png", "a-rm--rf-HOME.png"),
    ],
)
def test_a_file_name_cannot_leave_a_folder_or_look_like_an_option(given: str, safe: str) -> None:
    assert safe_filename(given) == safe


def test_a_long_name_is_shortened_and_keeps_its_extension() -> None:
    name = safe_filename("x" * 300 + ".webp")

    assert len(name) == MAX_NAME_CHARS and name.endswith(".webp")


def test_two_files_with_one_name_are_told_apart(tmp_path: Path) -> None:
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    first = load_attachment(write(tmp_path / "one", "shot.png", PNG), limits=LIMITS)
    second = load_attachment(write(tmp_path / "two", "Shot.png", PNG + b"2"), limits=LIMITS)

    assert [a.filename for a in check_set([first, second], LIMITS)] == ["shot.png", "Shot-2.png"]


def test_the_same_content_twice_is_refused(tmp_path: Path) -> None:
    first = load_attachment(write(tmp_path, "a.png", PNG), limits=LIMITS)
    again = load_attachment(write(tmp_path, "b.png", PNG), limits=LIMITS)

    with pytest.raises(AttachmentError, match="same content as a.png"):
        check_set([first, again], LIMITS)


def test_the_number_of_files_and_the_total_text_are_limited(tmp_path: Path) -> None:
    images = [
        load_attachment(write(tmp_path, f"{i}.png", PNG + bytes([i])), limits=LIMITS)
        for i in range(4)
    ]
    assert len(check_set(images[:3], LIMITS)) == 3
    with pytest.raises(AttachmentError, match="at most 3 files"):
        check_set(images, LIMITS)

    texts = [
        load_attachment(write(tmp_path, f"{i}.txt", str(i).encode() * 60), limits=LIMITS)
        for i in range(2)
    ]
    with pytest.raises(AttachmentError, match="together"):
        check_set(texts, LIMITS)


def test_the_limits_come_from_the_settings() -> None:
    from gtaf_factory.database.config import Settings

    config = Settings(attachment_max_files=2, attachment_max_text_bytes=10)

    limits = AttachmentLimits.from_settings(config)

    assert (limits.max_files, limits.max_text_bytes) == (2, 10)
    assert limits.max_image_bytes == config.attachment_max_image_bytes
