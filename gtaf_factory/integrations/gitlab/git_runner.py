"""The single choke point for every ``git`` invocation.

Security properties enforced here:

* argument-list ``subprocess.run`` only - never ``shell=True``;
* a mandatory timeout;
* a minimal explicit environment (the parent environment is *not* inherited);
* credentials travel only through ``GIT_ASKPASS`` + a private environment
  variable of the child process - never in the URL, ``.git/config`` or argv;
* the repository is untrusted: hooks, ``file``/``ext`` transports, fsmonitor and
  submodule recursion are disabled;
* a subcommand allowlist and a forbidden-argument list (no force pushes,
  no remote-ref deletion, ...);
* captured output is redacted and truncated.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import SecretStr

from gtaf_factory.factory_common.network import wait_if_offline
from gtaf_factory.integrations.gitlab.errors import (
    FailureCategory,
    GitCommandFailedError,
    GitLabTimeoutError,
    NetworkError,
    PolicyViolationError,
    error_for,
)
from gtaf_factory.integrations.gitlab.redaction import Redactor, default_redactor, get_logger

logger = get_logger(__name__)

ALLOWED_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "clone",
        "fetch",
        "checkout",
        "switch",
        "branch",
        "rev-parse",
        "rev-list",
        "add",
        "commit",
        "push",
        "log",
        "diff",
        "status",
        "config",
        "ls-remote",
        "remote",
        "update-ref",
        "reset",
    }
)

# Forbidden for any subcommand (exact match or ``--flag=value``).
FORBIDDEN_LONG_FLAGS: tuple[str, ...] = (
    "--force",
    "--force-with-lease",
    "--force-if-includes",
    "--mirror",
    "--delete",
    "--exec",
    "--upload-pack",
    "--receive-pack",
)
# Forbidden per subcommand.
_FORBIDDEN_LONG_BY_SUBCOMMAND: dict[str, tuple[str, ...]] = {
    "push": ("--all", "--prune", "--tags"),
}
_FORBIDDEN_SHORT_BY_SUBCOMMAND: dict[str, frozenset[str]] = {
    "push": frozenset("fdD"),
    "checkout": frozenset("f"),
    "switch": frozenset("f"),
    "branch": frozenset("dD"),
}

# ``git config`` may only touch these keys, and only with ``--local``.
ALLOWED_CONFIG_KEYS: frozenset[str] = frozenset(
    {"user.name", "user.email", "remote.origin.url", "remote.origin.fetch"}
)
_FORBIDDEN_CONFIG_FLAGS = frozenset(
    {"--global", "--system", "--file", "-f", "--blob", "--worktree"}
)
# ``git update-ref`` may only create or delete the local refs of a local copy
# (``gtaf_factory.orchestrator.local_copies``): ``refs/factory/<workflow id>/{base,final,iter-<n>}``. These never
# leave the machine (nothing pushes them), so this is not a remote write; it cannot touch a branch,
# a remote-tracking ref, ``HEAD`` or a tag.
LOCAL_COPY_REF_RE = re.compile(
    r"refs/factory/[A-Za-z0-9][A-Za-z0-9_\-]{0,63}/(?:base|final|iter-[0-9]{1,4})"
)
_FULL_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
# ``git remote`` may not add/rename/re-point remotes (that could redirect credentials).
_ALLOWED_REMOTE_ACTIONS = frozenset({"get-url", "-v"})

# Subcommands that accept ``--no-recurse-submodules``.
_NO_SUBMODULE_SUBCOMMANDS = frozenset({"clone", "fetch", "checkout", "switch"})

# Network/TLS settings git legitimately needs; everything else is dropped.
_PASSTHROUGH_ENV = (
    "PATH",
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)
_WINDOWS_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC")

_TOKEN_ENV_VAR = "FACTORY_GIT_ASKPASS_TOKEN"
_ASKPASS_USERNAME = "oauth2"
_ASKPASS_SCRIPT = f"""#!/bin/sh
case "$1" in
  [Uu]sername*) printf '%s\\n' "{_ASKPASS_USERNAME}" ;;
  [Pp]assword*) printf '%s\\n' "${_TOKEN_ENV_VAR}" ;;
  *) exit 1 ;;
esac
"""

DEFAULT_MAX_OUTPUT_BYTES = 1024 * 1024
_STDERR_DETAIL_CHARS = 2000


@dataclass(frozen=True)
class GitResult:
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float
    stdout_truncated: bool = False


def classify_git_failure(stderr: str) -> FailureCategory:
    """Map git's (English, ``LC_ALL=C``) stderr to a failure category."""
    text = stderr.lower()

    def has(*needles: str) -> bool:
        return any(n in text for n in needles)

    if has(
        "authentication failed",
        "invalid credentials",
        "http basic: access denied",
        "invalid username or password",
        "could not read username",
        "could not read password",
        "returned error: 401",
    ):
        return FailureCategory.GITLAB_AUTH_FAILURE
    if has(
        "returned error: 403",
        "you are not allowed",
        "protected branch",
    ):
        return FailureCategory.PERMISSION_DENIED
    if has("returned error: 429", "too many requests"):
        return FailureCategory.RATE_LIMITED
    if re.search(r"repository '.*' not found", text) or has(
        "repository not found",
        "could not be found",
        "remote branch",
        "returned error: 404",
        "does not appear to be a git repository",
        "couldn't find remote ref",
        "could not find remote branch",
    ):
        return FailureCategory.REPOSITORY_NOT_FOUND
    if has("non-fast-forward", "[rejected]", "! [remote rejected]", "conflict", "fetch first"):
        return FailureCategory.GIT_CONFLICT
    if has(
        "could not resolve host",
        "connection refused",
        "connection timed out",
        "connection reset",
        "failed to connect",
        "unable to access",
        "ssl certificate",
        "ssl connect",
        "ssl error",
        "early eof",
        "the remote end hung up",
        "returned error: 5",
        "network is unreachable",
    ):
        return FailureCategory.NETWORK_ERROR
    return FailureCategory.GIT_COMMAND_FAILED


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    data = text.encode("utf-8", "replace")
    if len(data) <= limit:
        return text, False
    return data[:limit].decode("utf-8", "ignore") + "\n...[truncated]", True


class GitRunner:
    def __init__(
        self,
        *,
        timeout_seconds: float = 300,
        redactor: Redactor | None = None,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        git_executable: str = "git",
        allow_local_transport: bool = False,
        wait_for_network: Callable[[str], bool] = wait_if_offline,
    ) -> None:
        """``allow_local_transport`` re-enables git's ``file`` transport so tests can
        use a local bare repository as the "remote". It is a constructor-only
        switch with no settings/env equivalent; production code never sets it.
        """
        self._timeout = timeout_seconds
        self._redactor = redactor or default_redactor
        self._max_output = max_output_bytes
        self._git = git_executable
        self.allow_local_transport = allow_local_transport
        # Waits for the machine to be online again after a network failure and says whether to run
        # the command again (False at once when it is online: the failure was something else).
        self._wait_for_network = wait_for_network

    # ----- command construction / validation -------------------------------------------

    def build_command(self, args: Sequence[str]) -> list[str]:
        """Validate ``args`` and return the full argv (hardening flags included)."""
        self._validate(args)
        subcommand = args[0]
        file_protocol = "user" if self.allow_local_transport else "never"
        command = [
            self._git,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            f"protocol.file.allow={file_protocol}",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "submodule.recurse=false",
            subcommand,
        ]
        if subcommand in _NO_SUBMODULE_SUBCOMMANDS:
            command.append("--no-recurse-submodules")
        elif subcommand == "push":
            command.append("--recurse-submodules=no")
        command.extend(args[1:])
        return command

    def _validate(self, args: Sequence[str]) -> None:
        if not args:
            raise PolicyViolationError("empty git command")
        subcommand = args[0]
        if subcommand not in ALLOWED_SUBCOMMANDS:
            raise PolicyViolationError(
                f"git subcommand '{subcommand[:40]}' is not allowed",
                details={"subcommand": subcommand[:40]},
            )
        rest = list(args[1:])
        short_forbidden = _FORBIDDEN_SHORT_BY_SUBCOMMAND.get(subcommand, frozenset())
        long_forbidden = FORBIDDEN_LONG_FLAGS + _FORBIDDEN_LONG_BY_SUBCOMMAND.get(subcommand, ())
        for arg in rest:
            if not isinstance(arg, str) or "\x00" in arg:
                raise PolicyViolationError("invalid git argument")
            for flag in long_forbidden:
                if arg == flag or arg.startswith(flag + "="):
                    raise PolicyViolationError(
                        f"git argument '{flag}' is forbidden", details={"subcommand": subcommand}
                    )
            if arg.startswith("-") and not arg.startswith("--") and short_forbidden:
                if short_forbidden & set(arg[1:].split("=")[0]):
                    raise PolicyViolationError(
                        f"git argument '{arg[:20]}' is forbidden for '{subcommand}'",
                        details={"subcommand": subcommand},
                    )
            if subcommand == "push" and not arg.startswith("-") and arg.startswith(("+", ":")):
                raise PolicyViolationError(
                    "forced/deleting push refspecs are forbidden", details={"refspec": arg[:100]}
                )
        if subcommand == "config":
            self._validate_config(rest)
        elif subcommand == "remote":
            if rest and rest[0] not in _ALLOWED_REMOTE_ACTIONS:
                raise PolicyViolationError(
                    "only read-only 'git remote' actions are allowed",
                    details={"action": rest[0][:40]},
                )
        elif subcommand == "update-ref":
            self._validate_update_ref(rest)
        elif subcommand == "reset":
            self._validate_reset(rest)

    @staticmethod
    def _validate_reset(rest: list[str]) -> None:
        """Exactly ``--hard <sha>``: how a person's edits in a local copy are discarded, back to
        the commit that is checked out. No branch, no ``HEAD~``, no soft/mixed/merge form."""
        if not (len(rest) == 2 and rest[0] == "--hard" and _FULL_SHA_RE.fullmatch(rest[1])):
            raise PolicyViolationError(
                "git reset must be '--hard <sha>'", details={"arguments": len(rest)}
            )

    @staticmethod
    def _validate_update_ref(rest: list[str]) -> None:
        """Exactly ``<ref> <sha>`` (create or move) or ``-d <ref>`` (delete), the ref inside the
        local-copy namespace. Nothing else: no ``--stdin``, no old-value form, no other flag."""
        if len(rest) == 2 and rest[0] == "-d":
            ref = rest[1]
        elif len(rest) == 2 and _FULL_SHA_RE.fullmatch(rest[1]):
            ref = rest[0]
        else:
            raise PolicyViolationError(
                "git update-ref must be '<ref> <sha>' or '-d <ref>'",
                details={"arguments": len(rest)},
            )
        if not LOCAL_COPY_REF_RE.fullmatch(ref):
            raise PolicyViolationError(
                "git update-ref may only touch refs/factory/<workflow>/(base|final|iter-N)",
                details={"ref": ref[:100]},
            )

    @staticmethod
    def _validate_config(rest: list[str]) -> None:
        if "--local" not in rest:
            raise PolicyViolationError("git config must be run with --local")
        if any(a in _FORBIDDEN_CONFIG_FLAGS or a.startswith("--file=") for a in rest):
            raise PolicyViolationError("git config scope flag is forbidden")
        keys = [a for a in rest if not a.startswith("-")]
        # Values follow keys, so only validate the first positional (the key).
        if keys and keys[0] not in ALLOWED_CONFIG_KEYS:
            raise PolicyViolationError(
                "git config key is not allowed", details={"key": keys[0][:80]}
            )

    # ----- environment / askpass --------------------------------------------------------

    def _build_env(
        self, home: Path, askpass: Path | None, credential: SecretStr | None
    ) -> dict[str, str]:
        env: dict[str, str] = {}
        for name in _PASSTHROUGH_ENV:
            if name in os.environ:
                env[name] = os.environ[name]
        if sys.platform == "win32":
            for name in _WINDOWS_ENV:
                if name in os.environ:
                    env[name] = os.environ[name]
            env["USERPROFILE"] = str(home)
            env["TEMP"] = env["TMP"] = str(home)
        env.update(
            {
                "HOME": str(home),
                "LANG": "C",
                "LC_ALL": "C",
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_LITERAL_PATHSPECS": "1",
            }
        )
        if askpass is not None and credential is not None:
            env["GIT_ASKPASS"] = askpass.as_posix()
            env[_TOKEN_ENV_VAR] = credential.get_secret_value()
        return env

    @staticmethod
    def _write_askpass(directory: Path) -> Path:
        path = directory / "askpass.sh"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(_ASKPASS_SCRIPT)
        os.chmod(path, 0o700)
        return path

    # ----- execution --------------------------------------------------------------------

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        scratch_dir: Path,
        credential: SecretStr | None = None,
        check: bool = True,
        max_output_bytes: int | None = None,
    ) -> GitResult:
        """Run one git command; while the network is down, wait for it and run it again.

        Only a network failure or a timeout of a command that can use the network is repeated, and
        only when the machine is really offline. A local repository (tests) never waits.
        """
        while True:
            try:
                return self._run_once(
                    args,
                    cwd=cwd,
                    scratch_dir=scratch_dir,
                    credential=credential,
                    check=check,
                    max_output_bytes=max_output_bytes,
                )
            except (NetworkError, GitLabTimeoutError):
                if self.allow_local_transport or not self._wait_for_network(f"git {args[0]}"):
                    raise

    def _run_once(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        scratch_dir: Path,
        credential: SecretStr | None = None,
        check: bool = True,
        max_output_bytes: int | None = None,
    ) -> GitResult:
        command = self.build_command(args)
        subcommand = args[0]
        if credential is not None:
            self._redactor.register(credential)
        limit = max_output_bytes if max_output_bytes is not None else self._max_output

        scratch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        private = Path(tempfile.mkdtemp(prefix="git-", dir=scratch_dir))
        started = time.monotonic()
        try:
            os.chmod(private, 0o700)
            askpass = self._write_askpass(private) if credential is not None else None
            env = self._build_env(private, askpass, credential)
            try:
                completed = subprocess.run(
                    command,
                    cwd=cwd,
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self._timeout,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired:
                raise GitLabTimeoutError(
                    f"git {subcommand} timed out after {self._timeout:g}s",
                    details={"subcommand": subcommand},
                ) from None
            except FileNotFoundError:
                raise GitCommandFailedError(
                    "git executable not found", details={"executable": self._git}
                ) from None
        finally:
            shutil.rmtree(private, ignore_errors=True)
        duration = time.monotonic() - started

        stdout, stdout_truncated = _truncate(self._redactor.redact(completed.stdout), limit)
        stderr, _ = _truncate(self._redactor.redact(completed.stderr), DEFAULT_MAX_OUTPUT_BYTES)
        result = GitResult(completed.returncode, stdout, stderr, duration, stdout_truncated)
        logger.debug("git %s exited %d in %.2fs", subcommand, result.returncode, duration)

        if check and result.returncode != 0:
            category = classify_git_failure(stderr)
            raise error_for(
                category,
                f"git {subcommand} failed (exit {result.returncode})",
                details={
                    "command": ["git", *args],
                    "returncode": result.returncode,
                    "stderr": stderr[-_STDERR_DETAIL_CHARS:],
                },
            )
        return result
