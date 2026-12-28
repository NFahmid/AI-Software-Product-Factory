"""Drive one demo copy through a runtime: lock, fetch, apply, install/build/start, stop, restore.

Every file operation on the copy goes through ``demo_sync.py`` (run locally, or shipped over ssh),
so local and remote copies behave the same and a crash can always be recovered from the manifest.
Commands of the app (install/build/start) run as the operator configured them; with
``container: docker`` they run in a labelled container that only gets the copy and its env file.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gtaf_factory.orchestrator.self_improve.live.demo_config import DemoConfig
from gtaf_factory.orchestrator.self_improve.live.runtime import (
    CommandResult,
    GitReader,
    Runtime,
    runtime_for,
)

SCRIPT_PATH = Path(__file__).with_name("demo_sync.py")
CONTAINER_LABEL = "gtaf.factory=1"


class DemoCopyError(RuntimeError):
    """A demo-copy step failed; ``step`` says which one, ``log`` holds the output tail."""

    def __init__(self, step: str, message: str, log: str = "") -> None:
        super().__init__(f"{step}: {message}")
        self.step = step
        self.log = log


@dataclass(frozen=True)
class AppliedChange:
    added: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    dependencies: tuple[str, ...]


@dataclass(frozen=True)
class StepResult:
    name: str
    ok: bool
    seconds: float
    log_tail: str


class DemoCopy:
    def __init__(
        self,
        config: DemoConfig,
        *,
        local_state_root: Path,
        runtime: Runtime | None = None,
        owner: str = "factory",
        progress: Callable[[str], None] = lambda _m: None,
    ) -> None:
        self.config = config
        self.runtime = runtime or runtime_for(config.location, config.host)
        self.owner = owner
        self.progress = progress
        if config.state_dir:
            self.state = config.state_dir
        elif self.runtime.is_remote:
            self.state = f".gtaf-factory-demo/{config.slug}"
        else:
            self.state = str(local_state_root / config.slug)
        self.git = GitReader(self.runtime, config.path)
        self._started = False
        self._uid: str | None = None

    # -- the sync script --

    def _script(self, *args: str, timeout: float = 300.0) -> dict[str, Any]:
        if self.runtime.is_remote:
            result = self.runtime.run(
                ["python3", "-", *args], stdin=SCRIPT_PATH.read_text(encoding="utf-8"),
                timeout=timeout,
            )  # fmt: skip
        else:
            result = self.runtime.run([sys.executable, str(SCRIPT_PATH), *args], timeout=timeout)
        line = (result.stdout.strip().splitlines() or [""])[-1]
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            raise DemoCopyError(args[0], "the sync helper gave no answer", result.tail()) from None
        if not isinstance(payload, dict):
            raise DemoCopyError(args[0], "the sync helper gave an unexpected answer")
        return payload

    @property
    def _log_dir(self) -> str:
        return f"{self.state}/logs"

    # -- lock and recovery --

    def lock(self) -> None:
        payload = self._script("lock", "--state", self.state, "--owner", self.owner)
        if not payload.get("ok"):
            raise DemoCopyError("lock", str(payload.get("error") or "busy"))

    def unlock(self) -> None:
        try:
            self._script("unlock", "--state", self.state, "--owner", self.owner)
        except Exception:  # noqa: BLE001 - a stale lock expires on its own
            pass

    def is_dirty(self) -> bool:
        return bool(self._script("status", "--state", self.state).get("dirty"))

    def recover(self) -> dict[str, Any]:
        """Restore a change an earlier (crashed) run left in the copy. Raises if it cannot."""
        payload = self._script("recover", "--state", self.state)
        if not payload.get("ok"):
            raise DemoCopyError(
                "recover",
                "the copy could not be restored exactly: "
                + "; ".join(payload.get("mismatches") or [])
                or str(payload.get("error")),
            )
        if payload.get("restored") and (payload.get("dependencies") or self.config.resume):
            self.progress("Rebuilding the restored copy so it works as before...")
            self.prepare(reason="recover", install=bool(payload.get("dependencies")))
        return payload

    # -- the change --

    def fetch(
        self,
        branch: str | None,
        head_sha: str,
        base_sha: str,
        extra_sources: list[tuple[str, str]] | None = None,
    ) -> None:
        """Make both commits reachable in the copy.

        Tries the copy's own remote (``git_remote`` + the workflow's branch), then each extra
        ``(remote, ref)`` source, e.g. the factory's own local copy of the repository, which keeps
        every workflow's commits under ``refs/factory/<workflow>/final`` (no GitLab login needed).
        """
        sources: list[tuple[str, str]] = []
        if branch:
            sources.append((self.config.git_remote, branch))
        sources.extend(extra_sources or [])
        problems: list[str] = []
        for remote, ref in sources:
            if self.git.has_commit(head_sha) and self.git.has_commit(base_sha):
                break
            self.progress(f"Fetching {ref} into the demo copy...")
            result = self.git.fetch(remote, ref)
            if not result.ok:
                problems.append(f"{ref} from {remote}: {result.tail(300)}")
        for label, sha in (("head", head_sha), ("base", base_sha)):
            if not self.git.has_commit(sha):
                raise DemoCopyError(
                    "fetch",
                    f"the {label} commit {sha[:12]} is not reachable in the demo copy",
                    "\n".join(problems),
                )

    def apply(self, base_sha: str, head_sha: str) -> AppliedChange:
        payload = self._script(
            "apply", "--repo", self.config.path, "--state", self.state,
            "--base", base_sha, "--head", head_sha,
        )  # fmt: skip
        if not payload.get("ok"):
            raise DemoCopyError("apply", str(payload.get("error") or "failed"))
        return AppliedChange(
            added=tuple(payload.get("added") or ()),
            modified=tuple(payload.get("modified") or ()),
            deleted=tuple(payload.get("deleted") or ()),
            dependencies=tuple(payload.get("dependencies") or ()),
        )

    def restore(self) -> dict[str, Any]:
        payload = self._script("restore", "--state", self.state)
        return payload

    # -- the app --

    def _uid_gid(self) -> str:
        if self._uid is None:
            uid = self.runtime.run(["id", "-u"]).stdout.strip() or "1000"
            gid = self.runtime.run(["id", "-g"]).stdout.strip() or "1000"
            self._uid = f"{uid}:{gid}"
        return self._uid

    def container_name(self, step: str) -> str:
        return f"gtaf-demo-{self.config.slug}-{step}"[:63]

    def docker_argv(self, step: str, argv: list[str], *, detached: bool = False) -> list[str]:
        cfg = self.config
        assert cfg.image is not None
        cmd = [
            "docker", "run", "--rm", "--name", self.container_name(step),
            "--label", CONTAINER_LABEL, "--label", f"gtaf.demo={cfg.slug}",
            "--user", self._uid_gid(), "--memory", cfg.memory, "--cpus", cfg.cpus,
            "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
            "-v", f"{cfg.path}:/app", "-w", "/app", "-e", "HOME=/tmp",
        ]  # fmt: skip
        if cfg.env_file:
            env_path = (
                cfg.env_file if cfg.env_file.startswith("/") else f"{cfg.path}/{cfg.env_file}"
            )
            if cfg.env_mount:
                cmd += ["-v", f"{env_path}:/app/{cfg.env_mount}:ro"]
            else:
                cmd += ["--env-file", env_path]
        for key, value in cfg.env.items():
            cmd += ["-e", f"{key}={value}"]
        if detached:
            cmd.insert(2, "-d")
            container_port = cfg.container_port or cfg.port
            cmd += ["-p", f"127.0.0.1:{cfg.port}:{container_port}"]
        return [*cmd, cfg.image, *argv]

    def _step(self, name: str, argv: list[str] | None, timeout: int) -> StepResult | None:
        if not argv:
            return None
        self.progress(f"{name}: {' '.join(argv)}")
        started = time.monotonic()
        if self.config.container == "docker":
            result = self.runtime.run(self.docker_argv(name, argv), timeout=timeout)
        else:
            result = self.runtime.run(
                argv, cwd=self.config.path, env=self.config.env, timeout=timeout
            )
        step = StepResult(name, result.ok, time.monotonic() - started, result.tail())
        if not result.ok:
            if result.timed_out and self.config.container == "docker":
                self.runtime.run(["docker", "rm", "-f", self.container_name(name)])
            reason = "timed out" if result.timed_out else f"exit code {result.returncode}"
            raise DemoCopyError(name, reason, result.tail())
        return step

    def prepare(
        self, *, reason: str = "", install: bool = True, build: bool = True
    ) -> list[StepResult]:
        """Install and/or build (when configured). Raises ``DemoCopyError`` on failure."""
        done: list[StepResult] = []
        for name, argv, timeout in (
            ("install", self.config.install if install else None, self.config.install_timeout_s),
            ("build", self.config.build if build else None, self.config.build_timeout_s),
        ):
            step = self._step(name, argv, timeout)
            if step is not None:
                done.append(step)
        return done

    def pause_standing_app(self) -> None:
        if self.config.pause:
            self._step("pause", self.config.pause, 120)

    def resume_standing_app(self) -> None:
        if self.config.resume:
            self._step("resume", self.config.resume, 300)

    def start(self) -> None:
        cfg = self.config
        assert cfg.start is not None
        self.progress(f"start: {' '.join(cfg.start)}")
        if cfg.container == "docker":
            self.runtime.run(["docker", "rm", "-f", self.container_name("app")])
            result = self.runtime.run(
                self.docker_argv("app", cfg.start, detached=True), timeout=120
            )
            if not result.ok:
                raise DemoCopyError("start", f"exit code {result.returncode}", result.tail())
        else:
            args = [
                "start", "--cwd", cfg.path, "--log", f"{self._log_dir}/app.log",
                "--pidfile", f"{self.state}/app.pid",
            ]  # fmt: skip
            for key, value in cfg.env.items():
                args += ["--env", f"{key}={value}"]
            payload = self._script(*args, "--", *cfg.start)
            if not payload.get("ok"):
                raise DemoCopyError("start", str(payload.get("error") or "failed"))
        self._started = True

    def http_status(self, path: str) -> int | None:
        url = f"{self.config.url}{path}"
        if self.runtime.is_remote or self.config.container == "docker":
            payload = self._script("http", "--url", url, "--timeout", "5")
        else:
            payload = self._script("http", "--url", url, "--timeout", "5", timeout=30)
        status = payload.get("status")
        return int(status) if isinstance(status, int) else None

    def wait_ready(self) -> int:
        deadline = time.monotonic() + self.config.ready_timeout_s
        last: int | None = None
        while time.monotonic() < deadline:
            last = self.http_status(self.config.health_path)
            if last is not None and last < 500:
                return last
            if not self.app_alive():
                break
            time.sleep(2)
        raise DemoCopyError(
            "start",
            f"the app did not answer on {self.config.url}{self.config.health_path} "
            f"(last status {last})",
            self.app_log(),
        )

    def app_alive(self) -> bool:
        if self.config.container == "docker":
            result = self.runtime.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", self.container_name("app")]
            )
            return result.ok and result.stdout.strip() == "true"
        result = self.runtime.run(["cat", f"{self.state}/app.pid"])
        if not result.ok or not result.stdout.strip().isdigit():
            return False
        return self.runtime.run(["kill", "-0", result.stdout.strip()]).ok

    def app_log(self, chars: int = 4000) -> str:
        if self.config.container == "docker":
            result = self.runtime.run(
                ["docker", "logs", "--tail", "80", self.container_name("app")]
            )
            return result.tail(chars)
        try:
            return str(
                self._script(
                    "tail", "--log", f"{self._log_dir}/app.log", "--chars", str(chars)
                ).get("text")
                or ""
            )
        except DemoCopyError:
            return ""

    def stop(self) -> None:
        if not self._started:
            return
        if self.config.container == "docker":
            self.runtime.run(["docker", "rm", "-f", self.container_name("app")], timeout=60)
        else:
            self._script("stop", "--pidfile", f"{self.state}/app.pid", timeout=60)
        self._started = False


def describe_failure(exc: DemoCopyError) -> str:
    return f"{exc.step} failed: {exc}" + (
        f"\n--- output tail ---\n{exc.log[-3000:]}" if exc.log else ""
    )


__all__ = [
    "AppliedChange",
    "CommandResult",
    "DemoCopy",
    "DemoCopyError",
    "StepResult",
    "describe_failure",
]
