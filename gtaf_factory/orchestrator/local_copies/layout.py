"""The folder layout of a local copy, and the only code that deletes inside one.

::

    <root>/<project>--<branch>-<hash8>/      one local copy (the hash makes the name unique per
        repo/                                  host, repository and base branch)
        .private/                              git's HOME and askpass scratch
        .lock                                  OS file lock held while a CLI drives a workflow in it
        versions/<workflow-id>/
            version.json                       the version record (survives a database reset)
            changes.patch                      baseline..final

Deleting is the dangerous part of this feature, so it all goes through ``confined_rmtree`` and
``confined_unlink``: nothing that is a symlink, nothing that resolves outside the folder it is meant
to be inside, never the folder itself.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

from gtaf_factory.integrations.gitlab.workspace import ID_RE, Workspace
from gtaf_factory.integrations.gitlab.workspace import _inside as _strictly_inside
from gtaf_factory.integrations.gitlab.workspace import _rmtree as _remove_tree

LOCK_FILE_NAME = ".lock"
QUARANTINE_FILE_NAME = ".quarantined"
RUN_ID = "local-copy"
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class UnsafePathError(Exception):
    """A path that must not be deleted: a link, or outside the folder it belongs to."""


def slug(text: str, max_length: int) -> str:
    slugged = _SLUG_RE.sub("-", text.lower()).strip("-")[:max_length].strip("-")
    return slugged or "x"


def copy_folder_name(gitlab_url: str, project_path: str, base_branch: str) -> str:
    """``<project>--<branch>-<hash8>``: readable, and unique for the repository and branch."""
    digest = hashlib.sha256(
        f"{gitlab_url.rstrip('/').lower()}|{project_path}|{base_branch}".encode()
    ).hexdigest()[:8]
    return f"{slug(project_path, 40)}--{slug(base_branch, 30)}-{digest}"


@dataclass(frozen=True)
class CopyLayout:
    root: Path
    folder: str

    @property
    def path(self) -> Path:
        return self.root / self.folder

    @property
    def repo(self) -> Path:
        return self.path / "repo"

    @property
    def lock_file(self) -> Path:
        return self.path / LOCK_FILE_NAME

    @property
    def quarantine_file(self) -> Path:
        """Exists (holding the reason) when a running app left the copy in a state the factory
        will not use. The database status mirrors it; the file survives a database reset."""
        return self.path / QUARANTINE_FILE_NAME

    @property
    def versions_dir(self) -> Path:
        return self.path / "versions"

    def version_dir(self, workflow_id: str) -> Path:
        if not ID_RE.fullmatch(workflow_id):
            raise UnsafePathError("not a workflow id")
        return self.versions_dir / workflow_id

    def workspace(self, workflow_id: str) -> Workspace:
        """The copy as a ``Workspace`` (``repo/`` and ``.private/``): every ``GitLabService``
        method then works on it. ``keep=True``: leaving a ``with`` block never deletes it."""
        root = self.root.resolve()
        return Workspace(
            root=root,
            path=self.path.resolve(),
            workflow_id=workflow_id,
            run_id=RUN_ID,
            keep=True,
        )

    def ensure(self) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.mkdir(mode=0o700, exist_ok=True)


def is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def confined_rmtree(path: Path, root: Path) -> None:
    """Remove ``path`` (a folder) when it is strictly inside ``root`` and is not a link.

    A missing path is not an error. Raises ``UnsafePathError`` for anything else, without
    deleting anything.
    """
    if is_link(path):
        raise UnsafePathError(f"{path} is a link; refusing to delete it")
    if not path.exists():
        return
    resolved_root = root.resolve()
    resolved = path.resolve()
    if not _strictly_inside(resolved, resolved_root):
        raise UnsafePathError(f"{path} is not inside {root}; refusing to delete it")
    _remove_tree(resolved)


def confined_unlink(path: Path, root: Path) -> None:
    """Remove one file, or a link, that lies strictly inside ``root`` (a missing one is fine).

    A link is removed as a link (its target is never touched); a folder is refused.
    """
    resolved_root = root.resolve()
    # Resolve the parent, not the file: the entry itself may be a link.
    if not _strictly_inside(path.parent.resolve() / path.name, resolved_root):
        raise UnsafePathError(f"{path} is not inside {root}; refusing to delete it")
    if not os.path.lexists(path):
        return
    if path.is_dir() and not is_link(path):
        raise UnsafePathError(f"{path} is a folder")
    try:
        path.unlink()
    except PermissionError:
        os.chmod(path, 0o600)
        path.unlink()


def dir_size(path: Path) -> int:
    """Bytes in a folder tree; links are not followed, unreadable entries count as 0."""
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"
