"""The files of a request are for reading, not for committing.

The coding agent has a copy of each while it works (outside what git tracks, removed afterwards).
This finds a changed file that is one of them byte for byte, so that a screenshot or a document
never reaches the branch. It catches exact copies only, not re-encoded or re-typed ones.
"""

from __future__ import annotations

import hashlib
import stat
from collections.abc import Iterable, Sequence
from pathlib import Path

from gtaf_factory.agents.engineer.models import CodingAttachment


def copied_attachments(
    repo: Path, changed: Iterable[str], attachments: Sequence[CodingAttachment]
) -> list[str]:
    """One finding per path in ``changed`` that now holds an attached file's exact contents."""
    names = {a.sha256: a.filename for a in attachments}
    sizes = {len(a.content) for a in attachments}
    findings = []
    for relative in sorted(changed):
        path = repo / relative
        try:
            info = path.lstat()  # a deleted path is skipped; a link is not followed
            if not stat.S_ISREG(info.st_mode) or info.st_size not in sizes:
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        if digest in names:
            findings.append(f"{relative}: a copy of the attached file {names[digest]}")
    return findings


__all__ = ["copied_attachments"]
