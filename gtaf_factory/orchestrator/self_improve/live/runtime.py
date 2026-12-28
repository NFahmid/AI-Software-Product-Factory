"""Run commands where a demo copy lives: on this machine, or on a server over ssh.

Both runtimes take an argv list (never a shell string from a model) plus an optional working
directory, environment additions, stdin and timeout, and return a ``CommandResult``. ``SshRuntime``
quotes every argument with ``shlex.quote`` and runs ``ssh -o BatchMode=yes <host> '<command>'``, so
nothing interactive (password prompts) can hang the worker.

Local commands get the same promise: git's terminal prompts are off (``NO_PROMPT_ENV``), stdin is
empty and the child runs in its own session, so it has no terminal to open. These commands run in a
background thread while the CLI menu is on screen; a ``git fetch`` that asked for a GitLab password
there read the user's arrow keys and Enter presses as the username and password.

``GitReader`` reads the repository of a demo copy through a runtime: commits, diffs, file contents.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

DEFAULT_TIMEOUT = 120.0
_TAIL = 4000

#: Never ask a person for anything: no git username/password prompt, no credential-manager window.
NO_PROMPT_ENV = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    def tail(self, chars: int = _TAIL) -> str:
        text = (self.stdout + ("\n" if self.stdout and self.stderr else "") + self.stderr).strip()
        return text[-chars:]


class Runtime(Protocol):
    """Where commands run. ``label`` is shown to people (``local`` or ``ssh:<host>``)."""

    label: str
    is_remote: bool

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> CommandResult: ...


def _decode(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    return raw.decode("utf-8", errors="replace")


def _run(
    argv: Sequence[str],
    *,
    cwd: str | None,
    env: Mapping[str, str] | None,
    stdin: str | None,
    timeout: float,
) -> CommandResult:
    merged = {**os.environ, **NO_PROMPT_ENV, **dict(env or {})}
    feed: dict[str, Any] = (
        {"input": stdin.encode("utf-8")} if stdin is not None else {"stdin": subprocess.DEVNULL}
    )
    try:
        proc = subprocess.run(  # noqa: S603 - argv list, no shell
            list(argv),
            cwd=cwd,
            env=merged,
            capture_output=True,
            timeout=timeout,
            check=False,
            start_new_session=True,  # no controlling terminal: nothing can open /dev/tty
            **feed,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(124, _decode(exc.stdout), _decode(exc.stderr), timed_out=True)
    except OSError as exc:
        return CommandResult(127, "", f"{type(exc).__name__}: {exc}")
    return CommandResult(proc.returncode, _decode(proc.stdout), _decode(proc.stderr))


class LocalRuntime:
    label = "local"
    is_remote = False

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> CommandResult:
        return _run(argv, cwd=cwd, env=env, stdin=stdin, timeout=timeout)


class SshRuntime:
    """Runs commands on ``host`` (an ssh alias or ``user@host``) without a terminal or prompts."""

    is_remote = True

    def __init__(self, host: str, *, connect_timeout: int = 10) -> None:
        if not host or host.startswith("-") or any(c.isspace() for c in host):
            raise ValueError(f"Not a usable ssh host: {host!r}")
        self.host = host
        self.label = f"ssh:{host}"
        self._connect_timeout = connect_timeout

    def remote_command(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> str:
        parts: list[str] = []
        if cwd:
            parts.append(f"cd {shlex.quote(cwd)} &&")
        if env:
            parts.append("env " + " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items()))
        parts.append(" ".join(shlex.quote(a) for a in argv))
        return " ".join(parts)

    def ssh_argv(self, remote: str) -> list[str]:
        return [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={self._connect_timeout}",
            self.host,
            remote,
        ]

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        stdin: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> CommandResult:
        remote = self.remote_command(argv, cwd=cwd, env=env)
        return _run(self.ssh_argv(remote), cwd=None, env=None, stdin=stdin, timeout=timeout)


def runtime_for(location: str, host: str | None) -> Runtime:
    if location == "ssh":
        if not host:
            raise ValueError("A demo copy with location 'ssh' needs a host.")
        return SshRuntime(host)
    return LocalRuntime()


class GitReader:
    """Read-only git access to a repository through a runtime."""

    def __init__(self, runtime: Runtime, repo: str) -> None:
        self.runtime = runtime
        self.repo = repo

    def _git(self, *args: str, timeout: float = DEFAULT_TIMEOUT) -> CommandResult:
        return self.runtime.run(["git", "-C", self.repo, *args], timeout=timeout)

    def has_commit(self, sha: str) -> bool:
        return bool(sha) and self._git("cat-file", "-e", f"{sha}^{{commit}}").ok

    def head(self) -> str | None:
        result = self._git("rev-parse", "HEAD")
        return result.stdout.strip() if result.ok else None

    def fetch(self, remote: str, ref: str, *, timeout: float = 300.0) -> CommandResult:
        return self._git("fetch", "--no-tags", remote, ref, timeout=timeout)

    def show(self, rev: str, path: str) -> str | None:
        result = self._git("show", f"{rev}:{path}")
        return result.stdout if result.ok else None

    def tree(self, rev: str) -> list[str]:
        result = self._git("ls-tree", "-r", "--name-only", rev, timeout=60)
        return [line for line in result.stdout.splitlines() if line] if result.ok else []

    def diff(self, base: str, head: str, *, max_chars: int = 120_000) -> str:
        result = self._git("diff", "--no-color", base, head, timeout=120)
        text = result.stdout if result.ok else ""
        if len(text) > max_chars:
            text = text[:max_chars] + "\n... [diff truncated to budget] ...\n"
        return text

    def name_status(self, base: str, head: str) -> list[tuple[str, str]]:
        result = self._git("diff", "--name-status", "--no-renames", base, head, timeout=60)
        pairs: list[tuple[str, str]] = []
        for line in result.stdout.splitlines() if result.ok else []:
            status, _, path = line.partition("\t")
            if status and path:
                pairs.append((status.strip()[:1], path.strip()))
        return pairs
