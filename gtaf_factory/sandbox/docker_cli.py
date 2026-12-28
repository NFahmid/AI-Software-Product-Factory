"""The single choke point for every ``docker`` invocation.

* argument lists only, never ``shell=True``;
* an allowlist of subcommands (no exec/cp/run/build/pull/push/commit/...);
* a timeout on every call;
* a minimal environment: the parent environment is not inherited, and secret
  values are added only to the ``docker create`` call's environment (they never
  appear in argv);
* stdout/stderr are redacted; container logs are captured through bounded tail
  buffers so a log flood cannot exhaust memory.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, Any

from pydantic import SecretStr

from gtaf_factory.factory_common.redaction import Redactor, default_redactor, get_logger
from gtaf_factory.sandbox.errors import (
    SandboxError,
    SandboxFailureCategory,
    docker_failure,
    policy_violation,
)

logger = get_logger(__name__)

ALLOWED_COMMANDS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("version",),
        ("info",),
        ("create",),
        ("start",),
        ("wait",),
        ("kill",),
        ("stop",),
        ("logs",),
        ("inspect",),
        ("rm",),
        ("ps",),
        ("image", "inspect"),
        ("network", "inspect"),
    }
)
_PASSTHROUGH_ENV = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")
# Docker Desktop on Windows locates its config/context via USERPROFILE.
_WINDOWS_ENV = ("SYSTEMROOT", "USERPROFILE")
_UNAVAILABLE_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
    "docker daemon is not running",
    "failed to connect to the docker api",
    "the system cannot find the file specified",
)
_MISSING_BIND_RE = re.compile(r"bind source path does not exist: (?:/host_mnt)?(/\S+)")
_MOUNT_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0)
_NOT_FOUND_MARKERS = ("no such object", "no such container", "no such image", "not found")
# Docker Desktop (macOS, Windows) only shares some host directories with its VM; a bind
# mount from anywhere else is refused with one of these messages.
_MOUNT_NOT_SHARED_MARKERS = (
    "mounts denied",
    "is not shared from the host",
    "drive has not been shared",
    "bind source path does not exist",
)
MOUNT_NOT_SHARED_HINT = (
    "the workspace path is not shared with Docker (Docker Desktop on macOS and Windows "
    "shares only some host directories); set FACTORY_WORKSPACE_ROOT to a directory inside "
    "a shared path, for example a folder under your home directory, and try again"
)


@dataclass(frozen=True)
class CliResult:
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float


@dataclass(frozen=True)
class BoundedLogs:
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool


def _subcommand(args: Sequence[str]) -> tuple[str, ...]:
    if not args:
        raise policy_violation("empty docker command")
    if args[0].startswith("-"):
        raise policy_violation("global docker options are not allowed", arg=args[0][:40])
    two = tuple(args[:2])
    if two in ALLOWED_COMMANDS:
        return two
    one = (args[0],)
    if one in ALLOWED_COMMANDS:
        return one
    raise policy_violation(f"docker subcommand '{' '.join(args[:2])[:60]}' is not allowed")


def mount_not_shared_hint(subcommand: tuple[str, ...], stderr: str) -> str | None:
    """A fix-it message when ``docker create``/``start`` could not mount the workspace."""
    if subcommand not in {("create",), ("start",)}:
        return None
    text = stderr.lower()
    return MOUNT_NOT_SHARED_HINT if any(m in text for m in _MOUNT_NOT_SHARED_MARKERS) else None


def is_not_found(stderr: str) -> bool:
    text = stderr.lower()
    return any(marker in text for marker in _NOT_FOUND_MARKERS)


def classify_failure(subcommand: tuple[str, ...], stderr: str) -> SandboxFailureCategory:
    text = stderr.lower()
    if any(marker in text for marker in _UNAVAILABLE_MARKERS):
        return SandboxFailureCategory.DOCKER_UNAVAILABLE
    if subcommand == ("image", "inspect") and is_not_found(text):
        return SandboxFailureCategory.IMAGE_NOT_FOUND
    if subcommand == ("create",) and ("no such image" in text or "pull access denied" in text):
        return SandboxFailureCategory.IMAGE_NOT_FOUND
    return SandboxFailureCategory.DOCKER_FAILURE


def _drain_tail(stream: IO[bytes], max_bytes: int, out: dict[str, Any]) -> None:
    """Read a stream to EOF keeping only the last ``max_bytes`` bytes."""
    buf = bytearray()
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        buf += chunk
        if len(buf) > 2 * max_bytes:
            del buf[: len(buf) - max_bytes]
    if len(buf) > max_bytes:
        del buf[: len(buf) - max_bytes]
    out["data"] = bytes(buf)
    out["truncated"] = total > max_bytes


def _decode_tail(data: bytes, truncated: bool, redactor: Redactor) -> str:
    text = data.decode("utf-8", "replace")
    if truncated:
        # Drop the leading partial line: a secret cut in half at the boundary
        # would otherwise escape redaction as a fragment.
        newline = text.find("\n")
        text = text[newline + 1 :] if newline != -1 else ""
    return redactor.redact(text)


class WaitHandle:
    """A running ``docker wait`` subprocess, polled in slices by the runner."""

    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        self._process = process

    def poll(self, timeout: float) -> int | None:
        """Wait up to ``timeout`` seconds; return the exit code once the container stopped."""
        try:
            out, _ = self._process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
        text = out.decode("utf-8", "replace").strip().splitlines()
        try:
            return int(text[-1]) if text else -1
        except ValueError:
            return -1

    def close(self) -> None:
        if self._process.poll() is None:
            self._process.kill()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


class LogFollower:
    """A running ``docker logs --follow``: hands each stdout line to a callback as it is written."""

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        on_line: Callable[[str], None],
        redactor: Redactor,
    ) -> None:
        self._process = process
        self._on_line = on_line
        self._redactor = redactor
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()

    def _read(self) -> None:
        stream = self._process.stdout
        if stream is None:
            return
        for raw in iter(stream.readline, b""):
            line = self._redactor.redact(raw.decode("utf-8", "replace").rstrip("\r\n"))
            try:
                self._on_line(line)
            except Exception:  # noqa: BLE001 - a watcher must never disturb the run it watches
                logger.debug("log line callback failed", exc_info=True)

    def stop(self, grace_seconds: float = 2.0) -> None:
        """Let the last lines arrive (the container has ended, so the stream is at its end), then
        make sure the process is gone."""
        self._thread.join(timeout=grace_seconds)
        if self._process.poll() is None:
            self._process.kill()
            try:
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self._thread.join(timeout=1.0)


class DockerCli:
    def __init__(
        self,
        *,
        timeout_seconds: float = 60.0,
        executable: str = "docker",
        redactor: Redactor | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._docker = executable
        self._redactor = redactor or default_redactor

    @property
    def binary(self) -> str:
        """The docker command this CLI runs (for the trusted side's own docker calls)."""
        return self._docker

    # ----- environment ------------------------------------------------------------------

    def _env(self, secret_env: Mapping[str, SecretStr] | None) -> dict[str, str]:
        env = {k: os.environ[k] for k in _PASSTHROUGH_ENV if k in os.environ}
        if sys.platform == "win32":
            env.update({k: os.environ[k] for k in _WINDOWS_ENV if k in os.environ})
        for name, value in (secret_env or {}).items():
            self._redactor.register(value)
            env[name] = value.get_secret_value()
        return env

    def _validate(
        self,
        args: Sequence[str],
        secret_env: Mapping[str, SecretStr] | None,
        *,
        gateway: bool = False,
    ) -> tuple[str, ...]:
        subcommand = _subcommand(args)
        if any(not isinstance(a, str) or "\x00" in a for a in args):
            raise policy_violation("invalid docker argument")
        if secret_env and subcommand != ("create",):
            raise policy_violation("secret environment is only allowed for docker create")
        if gateway:
            # The one create that may publish a port: only the exact gateway shape.
            if subcommand != ("create",) or secret_env:
                raise policy_violation("only a docker create may be a gateway create")
            from gtaf_factory.sandbox.gateway import assert_safe_gateway_args

            assert_safe_gateway_args(list(args))
        elif subcommand == ("create",):
            # Defence in depth; the builder's full check runs before this. The same parse walks
            # every flag (a value is skipped as a value, not mistaken for the image).
            from gtaf_factory.sandbox.command_builder import walk_create_flags

            walk_create_flags(list(args))
        return subcommand

    # ----- execution --------------------------------------------------------------------

    def run(
        self,
        args: Sequence[str],
        *,
        check: bool = True,
        timeout: float | None = None,
        secret_env: Mapping[str, SecretStr] | None = None,
    ) -> CliResult:
        return self._run(args, check=check, timeout=timeout, secret_env=secret_env)

    def create_gateway(self, args: Sequence[str]) -> CliResult:
        """``docker create`` of a preview gateway: validated against the gateway shape (one
        ``--publish 127.0.0.1:0:8080``, no mounts), the only create that may publish a port."""
        return self._run(args, check=True, timeout=None, secret_env=None, gateway=True)

    def stop(self, name: str, timeout_seconds: int = 5) -> None:
        """``docker stop``; a missing or already stopped container is not an error."""
        result = self.run(["stop", "--time", str(timeout_seconds), name], check=False)
        if result.returncode != 0 and not is_not_found(result.stderr):
            logger.warning("docker stop %s failed: %s", name, result.stderr[-300:])

    def _run_with_mount_retry(
        self, subcommand: tuple[str, ...], command: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        """``subprocess.run``; a ``docker create`` is retried a few times when Docker Desktop
        (Linux) says a bind source does not exist although it does on the host. Its file-sharing
        layer can lag behind a folder created a moment before, and the next try sees it."""
        completed = subprocess.run(command, **kwargs)  # noqa: S603 - validated docker argv
        for delay in _MOUNT_RETRY_DELAYS:
            if subcommand != ("create",) or completed.returncode == 0:
                break
            match = _MISSING_BIND_RE.search(completed.stderr or "")
            if match is None or not os.path.exists(match.group(1)):
                break
            time.sleep(delay)
            completed = subprocess.run(command, **kwargs)  # noqa: S603
        return completed

    def _run(
        self,
        args: Sequence[str],
        *,
        check: bool,
        timeout: float | None,
        secret_env: Mapping[str, SecretStr] | None,
        gateway: bool = False,
    ) -> CliResult:
        subcommand = self._validate(args, secret_env, gateway=gateway)
        limit = timeout if timeout is not None else self._timeout
        started = time.monotonic()
        try:
            completed = self._run_with_mount_retry(
                subcommand,
                [self._docker, *args],
                env=self._env(secret_env),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=limit,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            raise SandboxError(
                SandboxFailureCategory.TIMEOUT,
                f"docker {' '.join(subcommand)} timed out after {limit:g}s",
            ) from None
        except FileNotFoundError:
            raise SandboxError(
                SandboxFailureCategory.DOCKER_UNAVAILABLE, "docker executable not found"
            ) from None
        result = CliResult(
            returncode=completed.returncode,
            stdout=self._redactor.redact(completed.stdout),
            stderr=self._redactor.redact(completed.stderr),
            duration_seconds=time.monotonic() - started,
        )
        if check and result.returncode != 0:
            category = classify_failure(subcommand, result.stderr)
            message = f"docker {' '.join(subcommand)} failed (exit {result.returncode})"
            hint = mount_not_shared_hint(subcommand, result.stderr)
            if hint is not None:
                message = f"{message}: {hint}"
                # The hint is a guess from the wording; Docker's own last line says what it was.
                said = [line.strip() for line in result.stderr.splitlines() if line.strip()]
                if said:
                    message = f"{message} (docker said: {said[-1][:300]})"
            raise SandboxError(
                category,
                message,
                details={"stderr": result.stderr[-2000:]},
            )
        return result

    def start_wait(self, container: str) -> WaitHandle:
        self._validate(["wait", container], None)
        try:
            process = subprocess.Popen(
                [self._docker, "wait", container],
                env=self._env(None),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            raise SandboxError(
                SandboxFailureCategory.DOCKER_UNAVAILABLE, "docker executable not found"
            ) from None
        return WaitHandle(process)

    def follow_logs(self, container: str, on_line: Callable[[str], None]) -> LogFollower:
        """Hand each stdout line of ``container`` to ``on_line`` as it is written (redacted), until
        ``stop()``. Started right after the container, it sees the output from the beginning."""
        self._validate(["logs", container], None)
        try:
            process = subprocess.Popen(
                [self._docker, "logs", "--follow", container],
                env=self._env(None),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            raise SandboxError(
                SandboxFailureCategory.DOCKER_UNAVAILABLE, "docker executable not found"
            ) from None
        return LogFollower(process, on_line, self._redactor)

    def logs(self, container: str, max_bytes: int) -> BoundedLogs:
        """Container stdout/stderr, each capped to its last ``max_bytes`` bytes."""
        self._validate(["logs", container], None)
        process = subprocess.Popen(
            [self._docker, "logs", container],
            env=self._env(None),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
        )
        assert process.stdout is not None and process.stderr is not None
        out: dict[str, Any] = {}
        err: dict[str, Any] = {}
        readers = [
            threading.Thread(
                target=_drain_tail, args=(process.stdout, max_bytes, out), daemon=True
            ),
            threading.Thread(
                target=_drain_tail, args=(process.stderr, max_bytes, err), daemon=True
            ),
        ]
        for reader in readers:
            reader.start()
        try:
            returncode = process.wait(timeout=self._timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            raise SandboxError(SandboxFailureCategory.TIMEOUT, "docker logs timed out") from None
        for reader in readers:
            reader.join(timeout=self._timeout)
        if returncode != 0:
            stderr_text = _decode_tail(err.get("data", b""), False, self._redactor)
            raise SandboxError(
                classify_failure(("logs",), stderr_text),
                f"docker logs failed (exit {returncode})",
                details={"stderr": stderr_text[-2000:]},
            )
        return BoundedLogs(
            stdout=_decode_tail(out.get("data", b""), out.get("truncated", False), self._redactor),
            stderr=_decode_tail(err.get("data", b""), err.get("truncated", False), self._redactor),
            stdout_truncated=bool(out.get("truncated", False)),
            stderr_truncated=bool(err.get("truncated", False)),
        )

    # ----- typed helpers ----------------------------------------------------------------

    def _inspect_json(self, args: list[str]) -> dict[str, Any] | None:
        result = self.run([*args, "--format", "{{json .}}"], check=False)
        if result.returncode != 0:
            if is_not_found(result.stderr):
                return None
            category = classify_failure(_subcommand(args), result.stderr)
            if category is SandboxFailureCategory.IMAGE_NOT_FOUND:
                return None
            raise SandboxError(
                category,
                f"docker {args[0]} failed (exit {result.returncode})",
                details={"stderr": result.stderr[-2000:]},
            )
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            raise docker_failure("unparseable docker inspect output") from None
        if isinstance(data, list):
            data = data[0] if data else None
        return data if isinstance(data, dict) else None

    def inspect_container(self, name: str) -> dict[str, Any] | None:
        return self._inspect_json(["inspect", "--type", "container", name])

    def inspect_image(self, image: str) -> dict[str, Any] | None:
        return self._inspect_json(["image", "inspect", image])

    def inspect_network(self, name: str) -> dict[str, Any] | None:
        return self._inspect_json(["network", "inspect", name])

    def kill(self, name: str) -> None:
        result = self.run(["kill", name], check=False)
        if result.returncode != 0 and not is_not_found(result.stderr):
            text = result.stderr.lower()
            if "is not running" not in text:
                logger.warning("docker kill %s failed: %s", name, result.stderr[-300:])

    def remove(self, name: str) -> None:
        """``docker rm -f -v``; a missing container is not an error."""
        result = self.run(["rm", "-f", "-v", name], check=False)
        if result.returncode != 0 and not is_not_found(result.stderr):
            raise SandboxError(
                classify_failure(("rm",), result.stderr),
                "docker rm failed",
                details={"container": name, "stderr": result.stderr[-1000:]},
            )

    def list_labelled(self, label: str) -> list[dict[str, str]]:
        result = self.run(
            ["ps", "-a", "--no-trunc", "--filter", f"label={label}", "--format", "{{json .}}"]
        )
        rows: list[dict[str, str]] = []
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                rows.append({str(k): str(v) for k, v in row.items()})
        return rows
