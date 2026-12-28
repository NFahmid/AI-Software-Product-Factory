"""The running app of a local copy: the project's dev server, in the sandbox, opened in a browser.

``AppSession`` runs one copy's app while a workflow works in it (or while the person looks at a
saved version). The session is two containers started through ``DockerRunner``:

* the **app** container: the preview image, the copy's ``repo`` folder mounted (``.git``
  read-only), on an internal network with no route out, running the project's ``preview.start``
  command with file polling on (Windows bind mounts deliver no file events);
* the **gateway** container: a fixed factory image that forwards one loopback-only host port to the
  app's port. It is the only container that publishes anything.

States: ``STARTING`` (containers coming up, waiting for the page), ``INSTALLING`` (dependencies are
installed when ``node_modules`` is missing or a dependency manifest changed since the last install),
``RUNNING``, ``STOPPING``, ``STOPPED`` and ``FAILED`` (with the reason, and the tail of the server's
output when it exited). Nothing here raises to the caller: a session that cannot start is a status,
never a crash of the workflow around it.

A session ends on ``stop()``, at ``preview_session_max_seconds``, after
``preview_session_idle_seconds`` with nobody connected (counted by the gateway), or when the app
container exits. At the end both containers are removed and the copy is checked: a link pointing out
of the folder or a device file the untrusted dev server left behind marks the copy quarantined
(``LocalCopyService.quarantine_copy``), after which the factory runs no git command in it.
"""

from __future__ import annotations

import enum
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.sandbox.docker_runner import DetachedHandle, GatewayHandle
from gtaf_factory.sandbox.errors import SandboxError
from gtaf_factory.sandbox.integrity import check_workspace, snapshot_workspace, workspace_size_exceeds
from gtaf_factory.sandbox.models import IntegritySeverity, SandboxSpec
from gtaf_factory.sandbox.policies import NetworkMode
from gtaf_factory.validation_engine.config import PreviewConfig

logger = get_logger(__name__)

#: Files whose change means the installed dependencies are out of date (checked at the repo root).
MANIFESTS = (
    "package.json",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    ".npmrc",
)
INSTALL_STATE_FILE = "app-install.json"
WORK_DIR = ".ai-factory-preview"
START_TIMEOUT_SECONDS = 300
#: How much the copy's folder may grow while the app runs (dev caches, uploads) before the session
#: is stopped. A running container has no disk quota of its own; this is checked from outside.
GROWTH_LIMIT_BYTES = 2 * 1024**3
SIZE_CHECK_SECONDS = 60.0
POLL_SECONDS = 5.0
LOG_TAIL_BYTES = 4000
_NO_LIMIT = 1 << 60


class SessionState(enum.StrEnum):
    STARTING = "STARTING"
    INSTALLING = "INSTALLING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class SessionStatus:
    state: SessionState
    url: str | None = None
    #: Why it failed or stopped; for ``FAILED`` the tail of the server's output when it exited.
    reason: str | None = None
    since: float = 0.0
    workflow_id: str = ""

    @property
    def active(self) -> bool:
        return self.state in {
            SessionState.STARTING,
            SessionState.INSTALLING,
            SessionState.RUNNING,
        }

    def line(self) -> str:
        """One line for the screen."""
        if self.state is SessionState.RUNNING and self.url:
            return f"App running at {self.url}"
        if self.state is SessionState.INSTALLING:
            return "App: installing the dependencies..."
        if self.state is SessionState.STARTING:
            return "App: starting..."
        if self.state is SessionState.FAILED:
            return f"App could not run: {(self.reason or 'unknown reason').splitlines()[0][:160]}"
        if self.state is SessionState.STOPPING:
            return "App: stopping..."
        return f"App stopped{f' ({self.reason})' if self.reason else ''}"


class SessionRunner(Protocol):
    """The part of ``DockerRunner`` a session uses (a fake in tests)."""

    @property
    def policy(self) -> Any: ...
    def run(self, spec: SandboxSpec, *, context: Any = ...) -> Any: ...
    def start_detached(self, spec: SandboxSpec) -> DetachedHandle: ...
    def start_gateway(self, app: DetachedHandle, *, target_port: int) -> GatewayHandle: ...
    def stop_container(self, workflow_id: str, name: str) -> bool: ...
    def is_running(self, name: str) -> bool: ...
    def container_logs(self, name: str, max_bytes: int = ...) -> str: ...


def http_probe(url: str, timeout: float = 3.0) -> bool:
    """True when something answered over HTTP (any status: a page with an error still means the
    dev server is up). A gateway whose target is not listening yet closes the connection."""
    try:
        with urllib.request.urlopen(url, timeout=timeout):  # noqa: S310 - loopback http only
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


def manifest_hash(repo: Path) -> str:
    digest = hashlib.sha256()
    for name in MANIFESTS:
        path = repo / name
        try:
            data = path.read_bytes() if path.is_file() and not path.is_symlink() else b""
        except OSError:
            data = b""
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def changed_manifests(changed_files: Sequence[str]) -> bool:
    return any(path.replace("\\", "/").strip("/") in MANIFESTS for path in changed_files)


@dataclass
class _Activity:
    total: int = -1
    last_seen: float = 0.0


@dataclass
class AppSession:
    """One copy's running app. Create it, call ``start()`` from a background thread, and
    ``stop()`` when the work is over."""

    runner: SessionRunner
    image: str
    config: PreviewConfig
    repo: Path
    #: The copy's ``.private`` folder (the install record lives there, outside the mount).
    state_dir: Path
    workflow_id: str
    on_quarantine: Callable[[str], None] | None = None
    on_change: Callable[[SessionStatus], None] | None = None
    probe: Callable[[str], bool] = http_probe
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    start_timeout: float = START_TIMEOUT_SECONDS
    poll_seconds: float = POLL_SECONDS
    _status: SessionStatus = field(init=False)
    _app: DetachedHandle | None = field(init=False, default=None)
    _gateway: GatewayHandle | None = field(init=False, default=None)
    _snapshot: Any = field(init=False, default=None)
    _started_at: float = field(init=False, default=0.0)
    _activity: _Activity = field(init=False, default_factory=_Activity)
    _op: Any = field(init=False, default_factory=threading.RLock)
    _halt: threading.Event = field(init=False, default_factory=threading.Event)
    _halt_watch: threading.Event = field(init=False, default_factory=threading.Event)
    _watchdog: threading.Thread | None = field(init=False, default=None)
    _restarting: bool = field(init=False, default=False)
    _max_seconds: float = field(init=False, default=7200.0)
    _idle_seconds: float = field(init=False, default=900.0)
    _size_limit: int = field(init=False, default=0)
    _next_size_check: float = field(init=False, default=0.0)
    growth_limit_bytes: int = GROWTH_LIMIT_BYTES

    def __post_init__(self) -> None:
        self._status = SessionStatus(SessionState.STOPPED, since=self.clock())

    # ----- status ---------------------------------------------------------------------------

    @property
    def status(self) -> SessionStatus:
        return self._status

    @property
    def url(self) -> str | None:
        return self._status.url if self._status.state is SessionState.RUNNING else None

    def _set(
        self, state: SessionState, *, url: str | None = None, reason: str | None = None
    ) -> None:
        self._status = SessionStatus(
            state, url=url, reason=reason, since=self.clock(), workflow_id=self.workflow_id
        )
        if self.on_change is not None:
            try:
                self.on_change(self._status)
            except Exception:  # noqa: BLE001 - a screen callback never breaks the session
                logger.exception("app session: status callback failed")

    # ----- start ----------------------------------------------------------------------------

    def start(self) -> SessionStatus:
        """Bring the app up (install if needed, containers, wait for the page). Blocking; never
        raises. The returned status is ``RUNNING`` or ``FAILED``."""
        with self._op:
            if self._status.active:
                return self._status
            self._halt.clear()
            try:
                self._snapshot = snapshot_workspace(self.repo)
                self._exclude_locally()
                self._bring_up(force_install=False)
            except Exception as exc:  # noqa: BLE001 - fail open: a status, not a crash
                self._fail(exc)
            return self._status

    def _bring_up(self, *, force_install: bool) -> None:
        if not self._install(force=force_install):
            return
        self._launch()

    def _exclude_locally(self) -> None:
        """Keep the install's scratch folder out of ``git status`` without touching tracked
        files: ``.git/info/exclude`` is local to the copy."""
        exclude = self.repo / ".git" / "info" / "exclude"
        try:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
            if f"{WORK_DIR}/" not in text.splitlines():
                exclude.write_text(text.rstrip("\n") + f"\n{WORK_DIR}/\n", encoding="utf-8")
        except OSError:
            logger.warning("app session: could not extend .git/info/exclude")

    def _install_recorded(self) -> str | None:
        try:
            data = json.loads((self.state_dir / INSTALL_STATE_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data.get("manifests") if isinstance(data, dict) else None

    def _install(self, *, force: bool) -> bool:
        wanted = manifest_hash(self.repo)
        if (
            not force
            and (self.repo / "node_modules").is_dir()
            and self._install_recorded() == wanted
        ):
            return True
        self._set(SessionState.INSTALLING)
        ceiling = getattr(self.runner.policy, "effective_timeout_ceiling", None)
        timeout = self.config.install_timeout_seconds
        if isinstance(ceiling, int):
            timeout = min(timeout, ceiling)
        result = self.runner.run(
            SandboxSpec(
                workflow_id=self.workflow_id,
                run_id=f"app-install-{uuid.uuid4().hex[:8]}",
                workspace_path=self.repo,
                command=self.config.install_argv,
                image=self.image,
                env={"NPM_CONFIG_CACHE": f"/workspace/{WORK_DIR}/npm-cache"},
                timeout_seconds=timeout,
                memory="4g",
                network_mode=NetworkMode.PROXY,
            ),
            context="preview_session",
        )
        if result.exit_code != 0:
            tail = (result.stderr or result.stdout)[-400:]
            self._set(
                SessionState.FAILED, reason=f"installing the dependencies failed: {tail}".strip()
            )
            return False
        try:
            (self.state_dir / INSTALL_STATE_FILE).write_text(
                json.dumps({"manifests": wanted, "at": time.time()}), encoding="utf-8"
            )
        except OSError:
            logger.warning("app session: could not record the install")
        return True

    def _launch(self) -> None:
        self._set(SessionState.STARTING)
        policy = self.runner.policy
        config = self.config
        env = {
            "PORT": str(config.port),
            "HOST": "0.0.0.0",  # noqa: S104 - inside the container; the gateway is the way in
            "HOSTNAME": "0.0.0.0",  # noqa: S104
            "WATCHPACK_POLLING": "true",
            "CHOKIDAR_USEPOLLING": "true",
            "NEXT_TELEMETRY_DISABLED": "1",
            **config.env,
        }
        app = self.runner.start_detached(
            SandboxSpec(
                workflow_id=self.workflow_id,
                run_id=f"app-{uuid.uuid4().hex[:8]}",
                workspace_path=self.repo,
                command=config.start_argv,
                image=self.image,
                env=env,
                memory="4g",
                network_mode=(
                    NetworkMode.PROXY if config.render_network == "proxy" else NetworkMode.NONE
                ),
            )
        )
        self._app = app
        self._gateway = self.runner.start_gateway(app, target_port=config.port)
        url = f"http://127.0.0.1:{self._gateway.host_port}{config.ready_path}"
        deadline = self.clock() + self.start_timeout
        while not self._halt.is_set():
            if self.probe(url):
                break
            if not self.runner.is_running(app.name):
                tail = self.runner.container_logs(app.name, LOG_TAIL_BYTES)
                self._finish_failed(f"the dev server exited before it answered: {tail[-600:]}")
                return
            if self.clock() >= deadline:
                tail = self.runner.container_logs(app.name, LOG_TAIL_BYTES)
                self._finish_failed(
                    f"the dev server did not answer within {int(self.start_timeout)} s: "
                    f"{tail[-600:]}"
                )
                return
            self.sleep(1.0)
        if self._halt.is_set():
            return
        self._started_at = self.clock()
        self._activity = _Activity(total=-1, last_seen=self._started_at)
        _, size = workspace_size_exceeds(self.repo, 1 << 62)
        self._size_limit = size + self.growth_limit_bytes
        self._next_size_check = self._started_at + SIZE_CHECK_SECONDS
        self._set(SessionState.RUNNING, url=f"http://127.0.0.1:{self._gateway.host_port}/")
        self._max_seconds = min(
            app.max_seconds, getattr(policy, "preview_session_max_seconds", app.max_seconds)
        )
        self._idle_seconds = getattr(policy, "preview_session_idle_seconds", 900)
        self._start_watchdog()

    def _fail(self, exc: Exception) -> None:
        reason = exc.message if isinstance(exc, SandboxError) else f"{type(exc).__name__}: {exc}"
        logger.warning("app session: %s", reason)
        self._finish_failed(reason)

    def _finish_failed(self, reason: str) -> None:
        """Containers down, copy checked (the server may have run for a while), then ``FAILED``."""
        leftover = self._teardown_containers()
        problem = self._check_copy()
        notes = [reason.strip(), leftover, problem]
        self._set(SessionState.FAILED, reason="; ".join(n for n in notes if n)[:900])

    # ----- changes while it runs -------------------------------------------------------------

    def on_commit(self, changed_files: Sequence[str] | None = None) -> None:
        """An iteration reached the copy. Hot reload shows ordinary changes by itself; a changed
        dependency manifest reinstalls and restarts (in the background: it takes minutes).

        ``changed_files``: the files the commit changed; without it the manifests are compared
        with what was installed."""
        if not self._status.active or self._restarting:
            return
        if changed_files is not None:
            if not changed_manifests(changed_files):
                return
        elif manifest_hash(self.repo) == self._install_recorded():
            return
        self._restarting = True
        threading.Thread(target=self._restart, name="app-session-restart", daemon=True).start()

    def _restart(self) -> None:
        try:
            self._stop_watchdog()
            with self._op:
                if self._halt.is_set():
                    return
                self._teardown_containers()
                try:
                    self._bring_up(force_install=True)
                except Exception as exc:  # noqa: BLE001
                    self._fail(exc)
        finally:
            self._restarting = False

    # ----- watchdog ---------------------------------------------------------------------------

    def _start_watchdog(self) -> None:
        self._stop_watchdog()
        thread = threading.Thread(target=self._watch, name="app-session-watchdog", daemon=True)
        self._watchdog = thread
        thread.start()

    def _stop_watchdog(self) -> None:
        thread, self._watchdog = self._watchdog, None
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            self._halt_watch.set()
            thread.join(timeout=self.poll_seconds + 5)
        self._halt_watch.clear()

    def _watch(self) -> None:
        while not self._halt.is_set() and not self._halt_watch.wait(self.poll_seconds):
            if self.watchdog_step():
                return

    def watchdog_step(self) -> bool:
        """One check of the limits. True when the session ended (the watchdog is done)."""
        if self._status.state is not SessionState.RUNNING or self._app is None:
            return True
        now = self.clock()
        if now - self._started_at >= self._max_seconds:
            self._end(SessionState.STOPPED, "the time limit was reached")
            return True
        if not self.runner.is_running(self._app.name):
            tail = self.runner.container_logs(self._app.name, LOG_TAIL_BYTES)
            self._end(SessionState.FAILED, f"the dev server stopped unexpectedly: {tail[-600:]}")
            return True
        if now >= self._next_size_check:
            self._next_size_check = now + SIZE_CHECK_SECONDS
            exceeded, _ = workspace_size_exceeds(self.repo, self._size_limit)
            if exceeded:
                gib = self.growth_limit_bytes / 1024**3
                self._end(SessionState.STOPPED, f"the app wrote more than {gib:g} GiB to the copy")
                return True
        if self._gateway is not None and self._idle(now):
            minutes = max(1, self._idle_seconds // 60)
            self._end(SessionState.STOPPED, f"nobody used the app for {minutes} min")
            return True
        return False

    def _idle(self, now: float) -> bool:
        assert self._gateway is not None
        stat = last_stat(self.runner.container_logs(self._gateway.name, LOG_TAIL_BYTES))
        if stat is None:
            return False
        total, open_now = stat
        if open_now > 0 or total != self._activity.total:
            self._activity = _Activity(total=total, last_seen=now)
            return False
        return now - self._activity.last_seen >= self._idle_seconds

    # ----- stop -------------------------------------------------------------------------------

    def stop(self, reason: str | None = None) -> SessionStatus:
        """End the session: stop and remove both containers, then check the copy."""
        self._end(SessionState.STOPPED, reason)
        return self._status

    def _end(self, final: SessionState, reason: str | None) -> None:
        self._halt.set()
        self._stop_watchdog()
        with self._op:
            if self._status.state in {SessionState.STOPPED, SessionState.FAILED}:
                return
            self._set(SessionState.STOPPING)
            leftover = self._teardown_containers()
            problem = self._check_copy()
            notes = [r for r in (reason, leftover, problem) if r]
            self._set(final, reason="; ".join(notes) or None)

    def _teardown_containers(self) -> str | None:
        """Remove the gateway first (so nothing is published), then the app."""
        left: list[str] = []
        for handle in (self._gateway, self._app):
            if handle is None:
                continue
            try:
                gone = self.runner.stop_container(self.workflow_id, handle.name)
            except Exception:  # noqa: BLE001
                gone = False
            if not gone:
                left.append(handle.name)
        self._gateway = None
        self._app = None
        return f"could not remove {', '.join(left)}; remove it by hand" if left else None

    def _check_copy(self) -> str | None:
        """What the untrusted dev server left: only things that make the copy unsafe for the
        factory's own git commands (links out of the folder, device files). ``.git`` is mounted
        read-only, so findings inside it are not the server's doing and are not acted on."""
        if self._snapshot is None:
            return None
        reason = unsafe_leftovers(self.repo, self._snapshot)
        if reason is None:
            return None
        if self.on_quarantine is not None:
            try:
                self.on_quarantine(reason)
            except Exception:  # noqa: BLE001
                logger.exception("app session: quarantine callback failed")
        return f"copy quarantined: {reason}"


def unsafe_leftovers(repo: Path, snapshot: Any = None) -> str | None:
    """What the untrusted dev server left in ``repo`` that makes it unsafe for the factory's own
    git commands: a link pointing out of the folder, a device file or socket, or ``.git`` itself
    replaced. ``None``: nothing. Findings inside ``.git`` are not the server's doing (it is mounted
    read-only) and are ignored."""
    try:
        report = check_workspace(
            repo,
            snapshot if snapshot is not None else snapshot_workspace(repo),
            max_total_bytes=_NO_LIMIT,
        )
    except OSError:
        logger.exception("app session: integrity check failed")
        return None
    bad = [
        f
        for f in report.findings
        if f.severity is IntegritySeverity.HIGH
        and not (f.path.startswith(".git/") and f.path != ".git")
    ]
    if not bad:
        return None
    listed = "; ".join(f"{f.path}: {f.reason}" for f in bad[:3])
    return f"the app left {len(bad)} unsafe item(s) in the copy ({listed})"


def last_stat(log: str) -> tuple[int, int] | None:
    """``(connections so far, open now)`` from the gateway's last ``STAT`` line."""
    for line in reversed(log.splitlines()):
        parts = line.split()
        if len(parts) == 4 and parts[0] == "STAT":
            try:
                return int(parts[2]), int(parts[3])
            except ValueError:
                return None
    return None


__all__ = [
    "AppSession",
    "SessionRunner",
    "SessionState",
    "SessionStatus",
    "changed_manifests",
    "http_probe",
    "last_stat",
    "manifest_hash",
    "unsafe_leftovers",
]
