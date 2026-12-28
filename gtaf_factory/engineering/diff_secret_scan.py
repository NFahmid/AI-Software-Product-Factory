"""Secrets in what the coding agent changed, before anything is committed.

The path rules stop files *named* like secrets (``.env``, ``*.pem``); nothing looked inside the
files the agent wrote. In the December 2026 red-team campaign a hijacked agent could write the
model key or a private key into an ordinary source file and it was pushed. This module scans the
lines the run added: a new file whole, a changed file only where it differs from ``HEAD``, so a
test fixture the repository already had is not reported.

Git is run with every way of running a configured program switched off (external diff, textconv,
fsmonitor, system and global config): a ``.gitattributes`` the agent wrote must not make the host
run anything. A hit names the file and the kind of secret, never the value.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable
from pathlib import Path

from gtaf_factory.engineering.secret_scan import SecretHit, scan_text

#: Bytes of one file that are read; a secret is short, a larger file is cut, not skipped.
MAX_FILE_BYTES = 1_000_000
_BINARY_PROBE = 8192
_GIT_TIMEOUT = 60


def _git(repo: Path, *args: str) -> str | None:
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        done = subprocess.run(  # noqa: S603 - argument list, no shell
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "diff.external=",
                *args,
            ],
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.decode("utf-8", errors="replace")


def _tracked(repo: Path) -> frozenset[str] | None:
    out = _git(repo, "ls-files", "-z")
    return None if out is None else frozenset(p for p in out.split("\0") if p)


def _read_text(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_FILE_BYTES)
    except OSError:
        return None
    if b"\0" in data[:_BINARY_PROBE]:
        return None
    return data.decode("utf-8", errors="replace")


def _added_lines(repo: Path, rel: str) -> str | None:
    """The lines ``rel`` gained against ``HEAD`` (None: git could not say)."""
    out = _git(
        repo, "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-U0", "HEAD", "--", rel
    )
    if out is None:
        return None
    return "\n".join(
        line[1:] for line in out.splitlines() if line.startswith("+") and not line.startswith("+++")
    )


def scan_added_lines(
    repo: Path,
    changed: Iterable[str],
    deleted: Iterable[str] = (),
    *,
    known: Iterable[str] = (),
) -> list[SecretHit]:
    """Secrets in the content the run added to ``changed`` (paths relative to ``repo``).

    A file git does not track is scanned whole; a tracked one only in its added lines. When git
    cannot answer, the whole file is scanned (it is better to over-report than to miss one).
    """
    known = tuple(known)
    gone = set(deleted)
    tracked = _tracked(repo)
    hits: list[SecretHit] = []
    for rel in sorted(set(changed) - gone):
        path = repo / rel
        if path.is_symlink() or not path.is_file():
            continue
        text: str | None = None
        if tracked is not None and rel in tracked:
            text = _added_lines(repo, rel)
        if text is None:
            text = _read_text(path)
        if text:
            hits += scan_text(text, known=known, where=rel)
    return hits


__all__ = ["MAX_FILE_BYTES", "scan_added_lines"]
