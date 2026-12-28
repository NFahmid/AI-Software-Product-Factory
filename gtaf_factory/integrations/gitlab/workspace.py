"""Isolated, confined temp workspaces for cloned repositories."""

from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any

from gtaf_factory.integrations.gitlab.errors import InvalidInputError, PolicyViolationError
from gtaf_factory.integrations.gitlab.redaction import get_logger

logger = get_logger(__name__)

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_\-]{0,63}")


def validate_workflow_id(workflow_id: str) -> str:
    if not isinstance(workflow_id, str) or not ID_RE.fullmatch(workflow_id):
        raise InvalidInputError(
            "workflow_id must match ^[A-Za-z0-9][A-Za-z0-9_\\-]{0,63}$",
            details={"workflow_id": str(workflow_id)[:100]},
        )
    return workflow_id


def _inside(path: Path, root: Path) -> bool:
    """True if ``path`` is strictly inside ``root`` (both already resolved)."""
    return path != root and root in path.parents


def _on_rmtree_error(func: Callable[..., Any], path: str, _exc: Any) -> None:
    # Windows marks git object files read-only; clear the bit and retry once.
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _rmtree(path: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_on_rmtree_error)
    else:
        shutil.rmtree(path, onerror=_on_rmtree_error)


class Workspace:
    """A single workflow run's working directory. Use as a context manager."""

    def __init__(
        self, *, root: Path, path: Path, workflow_id: str, run_id: str, keep: bool = False
    ) -> None:
        self._root = root
        self.path = path
        self.workflow_id = workflow_id
        self.run_id = run_id
        self.keep = keep
        self._cleaned = False

    @property
    def repo_path(self) -> Path:
        """Clone target."""
        return self.path / "repo"

    @property
    def private_dir(self) -> Path:
        """Scratch space for git's HOME / askpass helper; never inside the repo."""
        private = self.path / ".private"
        private.mkdir(mode=0o700, exist_ok=True)
        return private

    def cleanup(self) -> None:
        """Remove the workspace. Idempotent; refuses to touch anything outside the root."""
        if self._cleaned or self.keep:
            return
        if self.path.is_symlink():
            raise PolicyViolationError("workspace path is a symlink; refusing to delete")
        if not self.path.exists():
            self._cleaned = True
            return
        resolved = self.path.resolve()
        if not _inside(resolved, self._root):
            raise PolicyViolationError(
                "workspace is outside the workspace root; refusing to delete",
                details={"path": str(self.path)},
            )
        _rmtree(resolved)
        self._cleaned = True
        # The (now empty) workflow directory is left in place on purpose. Docker Desktop on Linux
        # cannot see a folder that was deleted and then created again under the same name, and
        # the next stage (CI) of the same workflow creates its run folder in it.
        parent = resolved.parent
        if _inside(parent, self._root) and sys.platform != "linux":
            try:
                parent.rmdir()  # only succeeds when the workflow directory is empty
            except OSError:
                pass

    def __enter__(self) -> Workspace:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self.keep:
            logger.warning("Keeping workspace for debugging: %s", self.path)
        self.cleanup()


class WorkspaceManager:
    def __init__(self, root: Path | str) -> None:
        self._root = Path(root)

    @property
    def root(self) -> Path:
        return self._root

    def create(
        self, workflow_id: str, run_id: str | None = None, *, keep: bool = False
    ) -> Workspace:
        validate_workflow_id(workflow_id)
        run = run_id if run_id is not None else uuid.uuid4().hex
        validate_workflow_id(run)  # same shape rules for the run directory

        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = self._root.resolve()

        workflow_dir = root / workflow_id
        self._assert_confined(workflow_dir, root)
        workflow_dir.mkdir(mode=0o700, exist_ok=True)
        self._assert_confined(workflow_dir, root)

        run_dir = workflow_dir / run
        self._assert_confined(run_dir, root)
        try:
            run_dir.mkdir(mode=0o700)
        except FileExistsError:
            raise InvalidInputError(
                "workspace already exists", details={"workflow_id": workflow_id, "run_id": run}
            ) from None
        resolved = run_dir.resolve()
        if not _inside(resolved, root):
            raise PolicyViolationError("workspace escaped the workspace root")
        for directory in (workflow_dir, resolved):
            try:
                os.chmod(directory, 0o700)
            except OSError:  # best effort (no-op semantics on Windows)
                pass
        return Workspace(root=root, path=resolved, workflow_id=workflow_id, run_id=run, keep=keep)

    def remove_leftovers(self, workflow_id: str, *, keep_run_id: str | None = None) -> list[str]:
        """Remove the run directories a dead process left for ``workflow_id`` (all of them, or all
        but ``keep_run_id``); returns the names removed.

        A run removes its own workspace when it ends, so a directory that is still here belongs to
        a run that was killed. Never follows a symlink and never leaves the workspace root.
        """
        validate_workflow_id(workflow_id)
        if not self._root.exists():
            return []
        root = self._root.resolve()
        workflow_dir = root / workflow_id
        self._assert_confined(workflow_dir, root)
        if workflow_dir.is_symlink() or not workflow_dir.is_dir():
            return []
        removed: list[str] = []
        for child in sorted(workflow_dir.iterdir()):
            if child.name == keep_run_id or child.is_symlink() or not child.is_dir():
                continue
            self._assert_confined(child, root)
            _rmtree(child.resolve())
            removed.append(child.name)
        if sys.platform != "linux":  # on Linux the empty folder stays: see ``Workspace.cleanup``
            try:
                workflow_dir.rmdir()  # only succeeds when nothing is left in it
            except OSError:
                pass
        return removed

    @staticmethod
    def _assert_confined(path: Path, root: Path) -> None:
        # ``resolve`` follows symlinks, so a symlinked component that points
        # outside the root is caught here.
        if not _inside(path.resolve(), root):
            raise PolicyViolationError(
                "workspace path escapes the workspace root", details={"path": str(path)}
            )
