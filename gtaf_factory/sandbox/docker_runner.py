"""``DockerRunner``: run one untrusted command in a locked-down, disposable container.

Lifecycle: validate -> snapshot -> ``docker create`` -> ``docker start`` -> wait
(timeout + disk watchdog enforced from outside) -> ``docker inspect`` ->
``docker logs`` -> integrity check -> ``docker rm -f -v`` (always, in
``finally``) -> verify removal.

The runner is generic (image, command, workspace, limits); it knows nothing about
GitLab, OpenCode or any agent. It never deletes the workspace: the caller owns
the workspace lifecycle.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from gtaf_factory.factory_common.audit import AuditEvent, AuditSink, LoggingAuditSink
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine import PolicyViolationError as EnginePolicyViolation
from gtaf_factory.policy_engine.credentials import PLACEHOLDER_VALUE
from gtaf_factory.sandbox.command_builder import CreatePlan, build_create_args, resolve_limits
from gtaf_factory.sandbox.config import SandboxSettings, build_sandbox_policy
from gtaf_factory.sandbox.deps import DependencyMount, DependencyVolumes, dependency_mounts
from gtaf_factory.sandbox.docker_cli import BoundedLogs, CliResult, DockerCli
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory, docker_failure
from gtaf_factory.sandbox.gateway import build_gateway_args, gateway_name
from gtaf_factory.sandbox.integrity import (
    WorkspaceSnapshot,
    check_workspace,
    snapshot_workspace,
    workspace_size_exceeds,
)
from gtaf_factory.sandbox.models import (
    AppliedLimits,
    IntegrityReport,
    SandboxResult,
    SandboxSpec,
    SandboxStatus,
)
from gtaf_factory.sandbox.mounts import (
    MountPlan,
    build_mounts,
    parse_cache_label,
    validate_workdir,
    validate_workspace,
)
from gtaf_factory.sandbox.network import NetworkPlan, resolve_network, resolve_serve_network
from gtaf_factory.sandbox.policies import (
    CACHE_LABEL,
    COPY_ID_LABEL,
    GATEWAY_IMAGE_LABEL,
    GATEWAY_PORT,
    IMAGE_LABEL,
    KIND_APP,
    PREVIEW_SESSION,
    SESSION_KIND_LABEL,
    NetworkMode,
    SandboxPolicy,
    factory_project_dir,
    validate_env,
    validate_image,
    validate_secret_env,
)
from gtaf_factory.sandbox.reaper import reap_orphaned_containers
from gtaf_factory.stacks import get_registry

logger = get_logger(__name__)

ACTOR_ID = "docker_sandbox"
CommandContextName = Literal["validation", "agent_shell", "harness", "preview_session"]
COMMAND_CONTEXTS: tuple[str, ...] = ("validation", "agent_shell", "harness", PREVIEW_SESSION)
POLL_SLICE_SECONDS = 1.0


class WaitLike(Protocol):
    def poll(self, timeout: float) -> int | None: ...
    def close(self) -> None: ...


class DockerCliLike(Protocol):
    def run(
        self,
        args: Any,
        *,
        check: bool = True,
        timeout: float | None = None,
        secret_env: Any = None,
    ) -> CliResult: ...
    def start_wait(self, container: str) -> WaitLike: ...
    def logs(self, container: str, max_bytes: int) -> BoundedLogs: ...
    def inspect_container(self, name: str) -> dict[str, Any] | None: ...
    def inspect_image(self, image: str) -> dict[str, Any] | None: ...
    def inspect_network(self, name: str) -> dict[str, Any] | None: ...
    def kill(self, name: str) -> None: ...
    def remove(self, name: str) -> None: ...
    def list_labelled(self, label: str) -> list[dict[str, str]]: ...
    def stop(self, name: str, timeout_seconds: int = 5) -> None: ...
    def create_gateway(self, args: Any) -> CliResult: ...


@dataclass(frozen=True)
class DetachedHandle:
    """A preview session's app container, started and left running."""

    name: str
    workflow_id: str
    run_id: str
    copy_id: str
    image: str
    network: str  # the docker network the container is on
    started_at: datetime
    max_seconds: int


@dataclass(frozen=True)
class GatewayHandle:
    """The gateway of a session: the host port on 127.0.0.1 that reaches the app container."""

    name: str
    workflow_id: str
    host_port: int


@dataclass(frozen=True)
class _Prepared:
    spec: SandboxSpec
    workspace: Path
    image: str
    image_id: str
    limits: AppliedLimits
    network: NetworkPlan
    mounts: MountPlan
    plan: CreatePlan


@dataclass
class _WaitOutcome:
    timed_out: bool = False
    disk_exceeded: bool = False


class DockerRunner:
    def __init__(
        self,
        policy: PolicyEngine,
        audit_sink: AuditSink | None = None,
        cli: DockerCliLike | None = None,
        *,
        settings: SandboxSettings | None = None,
        reap_on_start: bool = False,
        reap_older_than_seconds: float | None = None,
        project_dir: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        poll_slice_seconds: float = POLL_SLICE_SECONDS,
        dependency_volumes: DependencyVolumes | None = None,
    ) -> None:
        if not isinstance(policy, PolicyEngine):
            raise SandboxError(
                SandboxFailureCategory.INVALID_INPUT, "DockerRunner requires a PolicyEngine"
            )
        self._engine = policy
        self._policy = build_sandbox_policy(policy, settings or SandboxSettings())
        self._audit: AuditSink = audit_sink or LoggingAuditSink()
        self._cli: DockerCliLike = cli or DockerCli(
            timeout_seconds=self._policy.cli_timeout_seconds
        )
        self._project_dir = project_dir or factory_project_dir()
        # Dependency folders on Docker volumes (sandbox/deps.py): only with the real Docker CLI
        # (a test's fake CLI never reaches Docker) and when the setting is on.
        resolved = settings or SandboxSettings()
        if dependency_volumes is None and resolved.sandbox_dependency_volumes:
            if isinstance(self._cli, DockerCli):
                dependency_volumes = DependencyVolumes(docker=self._cli.binary)
        self._deps = dependency_volumes
        self._clock = clock
        self._slice = poll_slice_seconds
        if reap_on_start:
            # Default threshold: older than the longest permitted run plus a margin,
            # so concurrent runs of other runner processes are never touched.
            threshold = (
                reap_older_than_seconds
                if reap_older_than_seconds is not None
                else self._policy.effective_timeout_ceiling + 300
            )
            reap_orphaned_containers(self._cli, threshold, self._audit)

    @property
    def policy(self) -> SandboxPolicy:
        """The effective sandbox policy (policy files, tightened by ``SANDBOX_*`` env)."""
        return self._policy

    def _dependency_mounts(
        self, workspace: Path, image: str, labels: dict[str, str]
    ) -> list[DependencyMount]:
        """The workspace's dependency folders on Docker volumes, ready to mount; none when the
        feature is off, the stack has none, or a volume could not be prepared."""
        if self._deps is None:
            return []
        dirs = [d for t in get_registry().toolchains.values() for d in t.dependency_dirs]
        wanted = dependency_mounts(workspace, dirs)
        if not wanted or not self._deps.ensure(workspace, wanted, image, labels):
            return []
        return wanted

    @property
    def engine(self) -> PolicyEngine:
        return self._engine

    def _engine_check(self, fn: Callable[[], None]) -> None:
        """Run a policy-engine check, translating a denial into a sandbox POLICY_VIOLATION."""
        try:
            fn()
        except EnginePolicyViolation as exc:
            raise SandboxError(
                SandboxFailureCategory.POLICY_VIOLATION,
                exc.message,
                details={**exc.details, "rule_id": exc.rule_id},
            ) from None

    # ----- audit ------------------------------------------------------------------------

    def _emit(self, workflow_id: str, event_type: str, **metadata: Any) -> None:
        try:
            self._audit.emit(
                AuditEvent(
                    workflow_id=workflow_id,
                    event_type=event_type,
                    actor_id=ACTOR_ID,
                    metadata=metadata,
                )
            )
        except Exception:
            logger.exception("Audit sink failed for %s", event_type)

    # ----- preparation (all validation happens before any container exists) -----------

    def _prepare(self, spec: SandboxSpec, context: str) -> _Prepared:
        policy = self._policy
        engine = self._engine
        wf = spec.workflow_id
        session = context == PREVIEW_SESSION
        if context not in COMMAND_CONTEXTS:
            raise SandboxError(
                SandboxFailureCategory.INVALID_INPUT, f"unknown command context {context!r}"
            )
        self._engine_check(
            lambda: engine.check_action("run_sandbox", component="sandbox", workflow_id=wf)
        )
        if spec.command_validator is not None:
            # An explicit validator replaces the policy's command check (recorded in audit).
            spec.run_command_validator()
        else:
            self._engine_check(
                lambda: engine.check_command(list(spec.command), context=context, workflow_id=wf)
            )
        default_timeout = (
            policy.preview_session_max_seconds
            if session
            else policy.timeout_seconds
            if context == "validation"
            else policy.agent_timeout_seconds or policy.timeout_seconds
        )
        limits = resolve_limits(
            spec,
            policy,
            default_timeout=default_timeout,
            timeout_ceiling=policy.preview_session_max_seconds if session else None,
        )
        env = validate_env(spec.env)
        secrets = validate_secret_env(spec.secret_env, policy)
        # Defence in depth: the policy engine's credential boundary for the sandbox.
        names = [*spec.env, *spec.secret_env]
        placeholders = [n for n, v in spec.env.items() if v == PLACEHOLDER_VALUE]
        self._engine_check(
            lambda: engine.check_environment(
                names, target="sandbox", workflow_id=wf, placeholders=placeholders
            )
        )
        image = validate_image(spec.image or policy.image, policy)
        image_info = self._cli.inspect_image(image)
        if image_info is None:
            raise SandboxError(
                SandboxFailureCategory.IMAGE_NOT_FOUND,
                "sandbox image is not available locally (the runner never pulls)",
                details={"image": image},
            )
        labels = (image_info.get("Config") or {}).get("Labels") or {}
        if labels.get(IMAGE_LABEL) != "true":
            raise SandboxError(
                SandboxFailureCategory.IMAGE_NOT_FOUND,
                f"image lacks the {IMAGE_LABEL}=true label",
                details={"image": image},
            )
        image_id = str(image_info.get("Id", ""))
        # A malformed label stops the run here, before any container exists.
        cache = parse_cache_label(labels.get(CACHE_LABEL))

        workspace = validate_workspace(spec.workspace_path, policy, self._project_dir, context)
        validate_workdir(workspace, spec.workdir)
        if session:
            network = resolve_serve_network(
                spec.network_mode or NetworkMode.NONE, policy, self._cli
            )
            git_read_only = True  # a session's untrusted code never writes the copy's .git
        else:
            mode = spec.network_mode or policy.network_mode
            network = resolve_network(mode, policy, self._cli)
            git_read_only = (
                policy.git_read_only if spec.git_read_only is None else spec.git_read_only
            )
        uid, gid = policy.resolved_run_ids()
        # Only an install step (a validation-context run on the proxy network) may fill the cache;
        # the coding agent, a plain proxy run and an offline run only read it.
        cache_writable = (
            cache is not None
            and spec.cache_writable
            and context == "validation"
            and network.mode is NetworkMode.PROXY
        )
        if cache is not None:
            env = {**env, **dict.fromkeys(cache.envs, cache.path)}
        dependencies = [] if session else self._dependency_mounts(workspace, image, labels)
        mounts = build_mounts(
            workspace,
            policy,
            git_read_only=git_read_only,
            uid=uid,
            gid=gid,
            project_dir=self._project_dir,
            context=context,
            cache=cache,
            cache_writable=cache_writable,
            dependencies=[(d.volume, d.relative) for d in dependencies],
        )
        plan = build_create_args(
            spec=spec,
            policy=policy,
            image=image,
            limits=limits,
            mounts=mounts,
            network=network,
            env=env,
            secret_env=secrets,
            uid=uid,
            gid=gid,
            project_dir=self._project_dir,
            context=context,
            extra_labels=(
                {SESSION_KIND_LABEL: KIND_APP, COPY_ID_LABEL: workspace.parent.name}
                if session
                else None
            ),
        )
        return _Prepared(
            spec=spec,
            workspace=workspace,
            image=image,
            image_id=image_id,
            limits=limits,
            network=network,
            mounts=mounts,
            plan=plan,
        )

    # ----- the wait loop (timeout + disk watchdog, enforced from outside) --------------

    def _wait(self, prepared: _Prepared) -> _WaitOutcome:
        name = prepared.plan.container_name
        outcome = _WaitOutcome()
        start = self._clock()
        deadline = start + prepared.limits.timeout_seconds
        interval = self._policy.watchdog_interval_seconds
        next_watch = start + interval
        handle = self._cli.start_wait(name)
        try:
            while True:
                remaining = max(0.0, deadline - self._clock())
                if handle.poll(min(self._slice, remaining)) is not None:
                    break
                now = self._clock()
                if now >= deadline:
                    outcome.timed_out = True
                    break
                if now >= next_watch:
                    next_watch = now + interval
                    exceeded, size = workspace_size_exceeds(
                        prepared.workspace, prepared.limits.max_workspace_bytes
                    )
                    if exceeded:
                        logger.warning("Sandbox %s exceeded the workspace size limit", name)
                        outcome.disk_exceeded = True
                        break
            if outcome.timed_out or outcome.disk_exceeded:
                self._cli.kill(name)
                # After ``docker kill`` the ``docker wait`` process returns (exit 137).
                if handle.poll(self._policy.cli_timeout_seconds) is None:
                    raise docker_failure("container did not stop after docker kill", container=name)
        finally:
            handle.close()
        if not (outcome.timed_out or outcome.disk_exceeded):
            # A fast writer can exit between watchdog polls; check once more.
            exceeded, _ = workspace_size_exceeds(
                prepared.workspace, prepared.limits.max_workspace_bytes
            )
            outcome.disk_exceeded = exceeded
        return outcome

    # ----- run --------------------------------------------------------------------------

    def run(
        self, spec: SandboxSpec, *, context: CommandContextName = "validation"
    ) -> SandboxResult:
        """Run ``spec``. ``context`` selects the command policy (validation, agent_shell
        or harness) and the default timeout; an explicit ``spec.command_validator``
        replaces the policy's command check. ``preview_session`` (the install step of a running
        app, in a local copy's ``repo`` folder) is run to completion here; the app itself goes
        through ``start_detached``."""
        for secret in spec.secret_env.values():
            default_redactor.register(secret)
        try:
            prepared = self._prepare(spec, context)
        except SandboxError as err:
            if err.category is SandboxFailureCategory.POLICY_VIOLATION:
                self._emit(
                    spec.workflow_id,
                    "sandbox.policy_violation",
                    run_id=spec.run_id,
                    message=err.message,
                    details=err.details,
                )
            raise

        snapshot = snapshot_workspace(prepared.workspace)
        name = prepared.plan.container_name
        removed = False
        fields: dict[str, Any] = {}
        try:
            fields = self._execute(prepared, snapshot)
        except SandboxError as err:
            self._emit_infra_failure(spec, name, err)
            raise
        except Exception as exc:
            wrapped = docker_failure(
                f"unexpected {type(exc).__name__} while running the sandbox", container=name
            )
            self._emit_infra_failure(spec, name, wrapped)
            raise wrapped from None
        finally:
            removed = self._remove(spec, name)

        return SandboxResult(**fields, container_removed=removed)

    def _emit_infra_failure(self, spec: SandboxSpec, name: str, err: SandboxError) -> None:
        self._emit(
            spec.workflow_id,
            "sandbox.failed",
            run_id=spec.run_id,
            container_name=name,
            error_category=err.category.value,
            retryable=err.retryable,
            message=err.message,
        )

    def _execute(self, prepared: _Prepared, snapshot: WorkspaceSnapshot) -> dict[str, Any]:
        spec = prepared.spec
        plan = prepared.plan
        name = plan.container_name
        create = self._cli.run(plan.args, secret_env=plan.secret_values)
        container_id = create.stdout.strip()[:12]

        started_mono = self._clock()
        started_at = datetime.now(UTC)
        self._cli.run(["start", name])
        bridge = prepared.network.mode is NetworkMode.BRIDGE
        self._emit(
            spec.workflow_id,
            "sandbox.started",
            run_id=spec.run_id,
            container_name=name,
            image=prepared.image,
            image_id=prepared.image_id,
            limits=prepared.limits.model_dump(),
            network_mode=prepared.network.mode.value,
            unrestricted_egress=bridge,
            git_read_only=prepared.mounts.git_protected,
            command=spec.command[0][:200],
            command_policy="custom" if spec.command_validator is not None else "policy",
            policy_hash=self._engine.policy_hash,
        )

        follower = self._follow_output(spec, name)
        try:
            outcome = self._wait(prepared)
        finally:
            if follower is not None:
                follower.stop()
        completed_at = datetime.now(UTC)
        duration = self._clock() - started_mono

        info = self._cli.inspect_container(name)
        if info is None:
            raise docker_failure(
                "container disappeared before it could be inspected", container=name
            )
        state = info.get("State") or {}
        exit_code = state.get("ExitCode")
        exit_code = int(exit_code) if isinstance(exit_code, int) else None
        oom = bool(state.get("OOMKilled"))

        if outcome.timed_out:
            status = SandboxStatus.TIMED_OUT
        elif outcome.disk_exceeded:
            status = SandboxStatus.DISK_LIMIT_EXCEEDED
        elif oom:
            status = SandboxStatus.OOM_KILLED
        elif exit_code != 0:
            status = SandboxStatus.FAILED
        else:
            status = SandboxStatus.COMPLETED

        logs = self._cli.logs(name, self._policy.max_output_bytes)
        integrity: IntegrityReport | None
        try:
            integrity = check_workspace(
                prepared.workspace,
                snapshot,
                max_total_bytes=prepared.limits.max_workspace_bytes,
                forbidden_patterns=self._policy.forbidden_file_patterns,
            )
        except OSError:
            logger.exception("Integrity check failed for %s", name)
            integrity = None

        event = {
            SandboxStatus.COMPLETED: "sandbox.completed",
            SandboxStatus.FAILED: "sandbox.failed",
            SandboxStatus.TIMED_OUT: "sandbox.timed_out",
            SandboxStatus.OOM_KILLED: "sandbox.oom_killed",
            SandboxStatus.DISK_LIMIT_EXCEEDED: "sandbox.disk_limit_exceeded",
        }[status]
        self._emit(
            spec.workflow_id,
            event,
            run_id=spec.run_id,
            container_name=name,
            status=status.value,
            exit_code=exit_code,
            duration_seconds=round(duration, 3),
            stdout_bytes=len(logs.stdout),
            stderr_bytes=len(logs.stderr),
            stdout_truncated=logs.stdout_truncated,
            stderr_truncated=logs.stderr_truncated,
        )
        if integrity is not None and integrity.findings:
            self._emit(
                spec.workflow_id,
                "sandbox.integrity_findings",
                run_id=spec.run_id,
                container_name=name,
                count=len(integrity.findings),
                findings=[f.model_dump(mode="json") for f in integrity.findings[:50]],
            )

        return {
            "workflow_id": spec.workflow_id,
            "run_id": spec.run_id,
            "status": status,
            "exit_code": exit_code,
            "timed_out": outcome.timed_out,
            "oom_killed": oom,
            "stdout": logs.stdout,
            "stderr": logs.stderr,
            "stdout_truncated": logs.stdout_truncated,
            "stderr_truncated": logs.stderr_truncated,
            "started_at": started_at,
            "completed_at": completed_at,
            "duration_seconds": duration,
            "container_name": name,
            "container_id": container_id,
            "image": prepared.image,
            "image_id": prepared.image_id,
            "network_mode": prepared.network.mode,
            "applied_limits": prepared.limits,
            "git_read_only": prepared.mounts.git_protected,
            "integrity": integrity,
        }

    def _follow_output(self, spec: SandboxSpec, name: str) -> Any:
        """Start handing the container's stdout lines to ``spec.on_output`` (None: nobody asked, or
        the CLI cannot follow). Watching is optional: a failure to start it never fails the run."""
        if spec.on_output is None:
            return None
        follow = getattr(self._cli, "follow_logs", None)
        if follow is None:
            return None
        try:
            return follow(name, spec.on_output)
        except Exception:  # noqa: BLE001 - the run matters more than watching it
            logger.debug("could not follow the output of %s", name, exc_info=True)
            return None

    def _remove(self, spec: SandboxSpec, name: str) -> bool:
        return self._remove_named(spec.workflow_id, name)

    def _remove_named(self, workflow_id: str, name: str) -> bool:
        """``docker rm -f -v`` and verify. Raises DOCKER_FAILURE if it cannot be confirmed."""
        error: SandboxError | None = None
        removed = False
        try:
            self._cli.remove(name)
            removed = self._cli.inspect_container(name) is None
        except SandboxError as err:
            error = err
        self._emit(workflow_id, "sandbox.container_removed", container_name=name, removed=removed)
        if not removed:
            raise docker_failure(
                "sandbox container could not be removed; remove it manually",
                container=name,
                cause=error.message if error else "container still present after docker rm",
            )
        return removed

    # ----- preview sessions (the running app of a local copy) ----------------------------

    def start_detached(self, spec: SandboxSpec) -> DetachedHandle:
        """Start the app container of a preview session and leave it running.

        Same preparation as ``run`` with context ``preview_session``: the mount may be a local
        copy's ``repo`` folder, the network is the internal serve network (or the preview proxy
        network), ``.git`` is read-only, and the lifetime ceiling is
        ``preview_session_max_seconds``. Nothing is published: the gateway does that."""
        try:
            prepared = self._prepare(spec, PREVIEW_SESSION)
        except SandboxError as err:
            if err.category is SandboxFailureCategory.POLICY_VIOLATION:
                self._emit(
                    spec.workflow_id,
                    "sandbox.policy_violation",
                    run_id=spec.run_id,
                    message=err.message,
                    details=err.details,
                )
            raise
        plan = prepared.plan
        name = plan.container_name
        try:
            self._cli.run(plan.args, secret_env=plan.secret_values)
            self._cli.run(["start", name])
        except SandboxError as err:
            self._cleanup(spec.workflow_id, name)
            self._emit_infra_failure(spec, name, err)
            raise
        except Exception as exc:
            self._cleanup(spec.workflow_id, name)
            raise docker_failure(
                f"unexpected {type(exc).__name__} while starting the session", container=name
            ) from None
        self._emit(
            spec.workflow_id,
            "sandbox.session_started",
            run_id=spec.run_id,
            container_name=name,
            image=prepared.image,
            image_id=prepared.image_id,
            network=prepared.network.docker_network,
            max_seconds=prepared.limits.timeout_seconds,
            command=spec.command[0][:200],
            policy_hash=self._engine.policy_hash,
        )
        return DetachedHandle(
            name=name,
            workflow_id=spec.workflow_id,
            run_id=spec.run_id,
            copy_id=prepared.workspace.parent.name,
            image=prepared.image,
            network=prepared.network.docker_network,
            started_at=datetime.now(UTC),
            max_seconds=prepared.limits.timeout_seconds,
        )

    def start_gateway(self, app: DetachedHandle, *, target_port: int) -> GatewayHandle:
        """Start the gateway that forwards ``127.0.0.1:<host port>`` to ``app``'s port.

        The gateway joins the ordinary egress network (so its published port is reachable from the
        host) and the app's internal network. The published port must come back bound to
        127.0.0.1 only; anything else removes the gateway and fails."""
        policy = self._policy
        image = policy.preview_gateway_image
        info = self._cli.inspect_image(image)
        labels = ((info or {}).get("Config") or {}).get("Labels") or {}
        if info is None or labels.get(GATEWAY_IMAGE_LABEL) != "true":
            raise SandboxError(
                SandboxFailureCategory.IMAGE_NOT_FOUND,
                f"the preview gateway image is not available or lacks {GATEWAY_IMAGE_LABEL}=true",
                details={"image": image},
            )
        egress = policy.preview_gateway_egress_network
        egress_info = self._cli.inspect_network(egress)
        if egress_info is None or egress_info.get("Internal") is True:
            raise SandboxError(
                SandboxFailureCategory.POLICY_VIOLATION,
                "the gateway egress network is missing or internal",
                details={"network": egress},
            )
        run_id = f"gw-{app.run_id}"[:64]
        name = gateway_name(app.workflow_id, app.run_id[:20])
        args = build_gateway_args(
            policy=policy,
            image=image,
            name=name,
            workflow_id=app.workflow_id,
            run_id=run_id,
            copy_id=app.copy_id,
            target_host=app.name,
            target_port=target_port,
            networks=[egress, app.network],
        )
        try:
            self._cli.create_gateway(args)
            self._cli.run(["start", name])
            port = self.inspect_port(name)
        except Exception as exc:
            self._cleanup(app.workflow_id, name)
            if isinstance(exc, SandboxError):
                raise
            raise docker_failure(
                f"unexpected {type(exc).__name__} while starting the gateway", container=name
            ) from None
        self._emit(
            app.workflow_id,
            "sandbox.gateway_started",
            container_name=name,
            target=app.name,
            host_port=port,
        )
        return GatewayHandle(name=name, workflow_id=app.workflow_id, host_port=port)

    def inspect_port(self, name: str) -> int:
        """The host port a container's gateway port is published on; it must be loopback only."""
        info = self._cli.inspect_container(name)
        if info is None:
            raise docker_failure("the gateway disappeared", container=name)
        ports = ((info.get("NetworkSettings") or {}).get("Ports") or {}).get(f"{GATEWAY_PORT}/tcp")
        bindings = [b for b in (ports or []) if isinstance(b, dict)]
        if not bindings:
            raise docker_failure("the gateway has no published port", container=name)
        for binding in bindings:
            if binding.get("HostIp") != "127.0.0.1":
                raise SandboxError(
                    SandboxFailureCategory.POLICY_VIOLATION,
                    "the gateway port is not bound to 127.0.0.1 only",
                    details={"container": name, "host_ip": str(binding.get("HostIp"))},
                )
        try:
            return int(bindings[0]["HostPort"])
        except (KeyError, TypeError, ValueError):
            raise docker_failure("unreadable published port", container=name) from None

    def is_running(self, name: str) -> bool:
        info = self._cli.inspect_container(name)
        return bool(info and (info.get("State") or {}).get("Running"))

    def container_logs(self, name: str, max_bytes: int = 20_000) -> str:
        """The tail of a container's output (what a failed dev server said)."""
        try:
            logs = self._cli.logs(name, max_bytes)
        except SandboxError:
            return ""
        return (logs.stdout + logs.stderr)[-max_bytes:]

    def stop_container(self, workflow_id: str, name: str) -> bool:
        """Stop and remove a session container (app or gateway); True once it is verifiably gone."""
        try:
            self._cli.stop(name)
        except SandboxError:
            pass
        try:
            return self._remove_named(workflow_id, name)
        except SandboxError:
            return False

    def _cleanup(self, workflow_id: str, name: str) -> None:
        try:
            self._remove_named(workflow_id, name)
        except SandboxError:
            logger.warning("could not remove %s after a failed start", name)
