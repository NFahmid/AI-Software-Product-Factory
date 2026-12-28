"""Reading and checking the files a person attaches to a request.

This is the boundary for those files: everything that is stored or shown to an agent has passed
here. A file is accepted by what it contains (a whole image of the kind its name says, or UTF-8
text), only if it is an ordinary file, and only within the size limits; nothing is ever cut short. Secret
shaped strings in a text file are masked before anything keeps it. Images cannot be checked for
secrets, so whoever offers the choice has to say so.

Nothing here touches the database or a model.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as default_settings
from gtaf_factory.database.models.workflow_attachment import AttachmentKind, AttachmentPurpose
from gtaf_factory.factory_common.redaction import scrub
from gtaf_factory.orchestrator.attachments.images import is_whole

TEXT_MEDIA_TYPES = {".txt": "text/plain", ".md": "text/markdown"}
IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
ACCEPTED = "PNG, JPEG or WebP images, and .txt or .md text files"
#: Longest stored file name, extension included.
MAX_NAME_CHARS = 80
_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._\-]+")


class AttachmentError(ValueError):
    """Why a file cannot be attached, in words for the person who chose it."""


@dataclass(frozen=True, slots=True)
class AttachmentLimits:
    max_files: int
    max_image_bytes: int
    #: For all text files of one request together: every agent reads them whole.
    max_text_bytes: int

    @classmethod
    def from_settings(cls, config: Settings = default_settings) -> AttachmentLimits:
        return cls(
            max_files=config.attachment_max_files,
            max_image_bytes=config.attachment_max_image_bytes,
            max_text_bytes=config.attachment_max_text_bytes,
        )


@dataclass(frozen=True, slots=True)
class PreparedAttachment:
    """A checked file, ready to be stored with a new workflow."""

    filename: str
    kind: AttachmentKind
    purpose: AttachmentPurpose
    media_type: str
    content: bytes = field(repr=False)
    #: True when secret shaped strings were masked in ``content``; tell the person.
    masked: bool = False
    notes: str | None = None
    notes_model: str | None = None
    notes_edited: bool = False

    @property
    def size_bytes(self) -> int:
        return len(self.content)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


def safe_filename(name: str) -> str:
    """``name`` reduced to ASCII letters, digits and ``._-``, with a lower-case extension.

    The result is used as a path inside the coding sandbox and as a command argument, so it can
    neither leave a folder nor look like an option or a hidden file.
    """
    path = Path(name.replace("\\", "/")).name
    stem, suffix = os.path.splitext(path)
    suffix = _UNSAFE_NAME.sub("", suffix).lower()
    stem = _UNSAFE_NAME.sub("-", stem).strip(".-_")
    stem = stem[: max(1, MAX_NAME_CHARS - len(suffix))].rstrip(".-_") or "file"
    return f"{stem}{suffix}"


def _read(path: Path, limit: int) -> bytes:
    """At most ``limit + 1`` bytes of the ordinary file at ``path`` (never through a link)."""
    if path.is_symlink():
        raise AttachmentError(f"{path} is a link. Attach the file itself.")
    # O_NOFOLLOW closes the gap between the check above and the open; O_NONBLOCK keeps a named
    # pipe from hanging the program before it can be refused. Windows has neither, but needs
    # O_BINARY.
    flags = os.O_RDONLY
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, name, 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        raise AttachmentError(f"No such file: {path}") from None
    except OSError as exc:
        raise AttachmentError(f"Cannot read {path}: {exc.strerror or exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise AttachmentError(f"{path} is not an ordinary file.")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return handle.read(limit + 1)
    except OSError as exc:
        raise AttachmentError(f"Cannot read {path}: {exc.strerror or exc}") from exc
    finally:
        os.close(descriptor)


def _image_type(data: bytes) -> str | None:
    """The media type the first bytes announce, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def load_attachment(
    path: Path,
    purpose: AttachmentPurpose = AttachmentPurpose.REFERENCE,
    limits: AttachmentLimits | None = None,
) -> PreparedAttachment:
    """The checked file at ``path``; raises ``AttachmentError``."""
    limits = limits or AttachmentLimits.from_settings()
    path = path.expanduser()
    filename = safe_filename(path.name)
    suffix = os.path.splitext(filename)[1]
    if suffix in IMAGE_MEDIA_TYPES:
        data = _read(path, limits.max_image_bytes)
        if len(data) > limits.max_image_bytes:
            raise AttachmentError(
                f"{path.name} is larger than the {limits.max_image_bytes:,} byte limit for images."
            )
        media_type = IMAGE_MEDIA_TYPES[suffix]
        format_name = media_type.split("/")[1].upper()
        if _image_type(data) != media_type:
            raise AttachmentError(f"{path.name} does not contain a {format_name} image.")
        if not is_whole(data, media_type):
            raise AttachmentError(
                f"{path.name} is damaged or cut off: it is not a complete {format_name} image. "
                "Save or export it again, then attach that copy."
            )
        return PreparedAttachment(filename, AttachmentKind.IMAGE, purpose, media_type, data)

    if suffix in TEXT_MEDIA_TYPES:
        data = _read(path, limits.max_text_bytes)
        if len(data) > limits.max_text_bytes:
            raise AttachmentError(
                f"{path.name} is larger than the {limits.max_text_bytes:,} byte limit for text."
            )
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AttachmentError(f"{path.name} is not UTF-8 text.") from exc
        if "\x00" in text:
            raise AttachmentError(f"{path.name} is not a text file.")
        if not text.strip():
            raise AttachmentError(f"{path.name} is empty.")
        clean = scrub(text)
        return PreparedAttachment(
            filename,
            AttachmentKind.TEXT,
            purpose,
            TEXT_MEDIA_TYPES[suffix],
            clean.encode("utf-8"),
            masked=clean != text,
        )

    raise AttachmentError(f"{path.name} cannot be attached. Accepted: {ACCEPTED}.")


def check_set(
    attachments: Sequence[PreparedAttachment], limits: AttachmentLimits | None = None
) -> list[PreparedAttachment]:
    """The files of one request, checked together and given distinct names; raises
    ``AttachmentError``."""
    limits = limits or AttachmentLimits.from_settings()
    if len(attachments) > limits.max_files:
        raise AttachmentError(f"A request takes at most {limits.max_files} files.")
    text_bytes = sum(a.size_bytes for a in attachments if a.kind is AttachmentKind.TEXT)
    if text_bytes > limits.max_text_bytes:
        raise AttachmentError(
            f"The text files together are larger than the {limits.max_text_bytes:,} byte limit."
        )
    seen_content: dict[str, str] = {}
    taken: set[str] = set()
    out: list[PreparedAttachment] = []
    for attachment in attachments:
        first = seen_content.get(attachment.sha256)
        if first is not None:
            raise AttachmentError(f"{attachment.filename} has the same content as {first}.")
        seen_content[attachment.sha256] = attachment.filename
        # Names are compared without case: two of them may land in one folder on any system.
        stem, suffix = os.path.splitext(attachment.filename)
        name, number = attachment.filename, 1
        while name.lower() in taken:
            number += 1
            tail = f"-{number}{suffix}"
            name = f"{stem[: MAX_NAME_CHARS - len(tail)]}{tail}"
        taken.add(name.lower())
        out.append(replace(attachment, filename=name))
    return out


__all__ = [
    "ACCEPTED",
    "AttachmentError",
    "AttachmentLimits",
    "PreparedAttachment",
    "check_set",
    "load_attachment",
    "safe_filename",
]
