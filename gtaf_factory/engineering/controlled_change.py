"""``ControlledChangePipeline``: chains the controlled-change services in the intended order.

Trusted side (this process; holds the tokens): preflight, verification, clone,
branch, snapshots, integrity and path checks, commit, push, diff, Draft MR.
Untrusted side (a container with no tokens and a read-only ``.git``): the modify
step and the validation step. The pipeline only calls the public methods of
``GitLabService``, ``DockerRunner`` and ``PolicyEngine``; it never runs git or
docker itself, and every sandbox command goes through ``PolicyEngine.check_command``.

On any failure it stops, records the failing step and category, cleans up, and never
pushes a partial result. The OpenCode engineering run replaces only the ``sandbox_modify`` step.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from gtaf_factory.engineering.guard import assert_disposable_project, configured_allowlist
from gtaf_factory.engineering.models import (
    ControlledChangeRequest,
    DiffSummary,
    FileChange,
    IntegritySummary,
    LeftoverArtifact,
    MergeRequestSummary,
    PipelineResult,
    SandboxRunSummary,
    StepRecord,
    ValidationSummary,
)
from gtaf_factory.engineering.modifiers import Modifier, ModifierPlan, builtin_modifier
from gtaf_factory.engineering.secret_scan import scan_text
from gtaf_factory.engineering.workspace_digest import (
    JUNK_EXCLUDES,
    changed_paths,
    digest_workspace,
    write_local_excludes,
)
from gtaf_factory.factory_common.audit import AuditEvent, AuditSink, LoggingAuditSink
from gtaf_factory.factory_common.redaction import default_redactor, get_logger
from gtaf_factory.integrations.gitlab.errors import (
    RETRYABLE_CATEGORIES as GITLAB_RETRYABLE,
)
from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.integrations.gitlab.models import (
    BranchInfo,
    CloneResult,
    CommitInfo,
    CommitSummary,
    DiffResult,
    MergeRequestInfo,
    PushResult,
    RepositoryVerification,
)
from gtaf_factory.integrations.gitlab.workspace import Workspace, WorkspaceManager
from gtaf_factory.policy_engine import PolicyEngine, SelfCheckFailed, run_selfcheck
from gtaf_factory.policy_engine import PolicyViolationError as EnginePolicyViolation
from gtaf_factory.sandbox import (
    NetworkMode,
    SandboxError,
    SandboxPolicy,
    SandboxResult,
    SandboxSpec,
    SandboxStatus,
    check_workspace,
    reap_orphaned_containers,
    snapshot_workspace,
)
from gtaf_factory.sandbox.errors import RETRYABLE_CATEGORIES as SANDBOX_RETRYABLE
from gtaf_factory.sandbox.errors import SandboxFailureCategory

logger = get_logger(__name__)

ACTOR_ID = "engineering_pipeline"
IMAGE_LABEL = "ai-factory.sandbox.image"
SANDBOX_ENV = {"PYTHONDONTWRITEBYTECODE": "1"}
OUTPUT_TAIL_CHARS = 2000
_MESSAGE_CHARS = 500


# ----- collaborators, as the pipeline sees them (the public surface only) -----------------


class GitLabLike(Protocol):
    def verify_repository(
        self, workflow_id: str, *, force_refresh: bool = False
    ) -> RepositoryVerification: ...
    def get_remote_ref_sha(self, workflow_id: str, ref: str) -> str: ...
    def clone_repository(
        self, workspace: Workspace, *, depth: int | None = None
    ) -> CloneResult: ...
    def checkout_base_branch(self, workspace: Workspace) -> Any: ...
    def create_feature_branch(
        self, workspace: Workspace, story_id: str, title: str, if_exists: Any = "fail"
    ) -> BranchInfo: ...
    def commit_changes(
        self,
        workspace: Workspace,
        workflow_id: str,
        story_id: str,
        message_summary: str,
        engineering_run_id: str | None = None,
    ) -> CommitInfo: ...
    def push_branch(self, workspace: Workspace) -> PushResult: ...
    def get_commit_history(self, workspace: Workspace, limit: int = 50) -> list[CommitSummary]: ...
    def get_diff(self, workspace: Workspace, max_bytes: int | None = None) -> DiffResult: ...
    def create_draft_merge_request(
        self,
        workflow_id: str,
        source_branch: str,
        title: str,
        description: str,
        target_branch: str | None = None,
    ) -> MergeRequestInfo: ...


class RunnerLike(Protocol):
    @property
    def policy(self) -> SandboxPolicy: ...

    def run(self, spec: SandboxSpec, *, context: Any = "validation") -> SandboxResult: ...


class DockerCliLike(Protocol):
    def run(
        self,
        args: Any,
        *,
        check: bool = True,
        timeout: float | None = None,
        secret_env: Any = None,
    ) -> Any: ...
    def inspect_image(self, image: str) -> dict[str, Any] | None: ...
    def list_labelled(self, label: str) -> list[dict[str, str]]: ...
    def remove(self, name: str) -> None: ...


class StepFailure(Exception):
    """A pipeline assertion failed (carries the category the result will record)."""

    def __init__(self, category: str, message: str, *, rule_id: str | None = None) -> None:
        super().__init__(message)
        self.category = category
        self.rule_id = rule_id


@dataclass
class _Step:
    ids: dict[str, str] = field(default_factory=dict)
    skipped: bool = False


@dataclass
class _Run:
    request: ControlledChangeRequest
    result: PipelineResult
    workspace: Workspace | None = None
    plan: ModifierPlan | None = None
    snapshot: Any = None
    digest_before: dict[str, str] = field(default_factory=dict)
    digest_after: dict[str, str] = field(default_factory=dict)
    head_text_before: str = ""
    head_sha_before: str = ""
    diff_before: DiffResult | None = None
    verification: RepositoryVerification | None = None
    commit: CommitInfo | None = None
    push_started: bool = False
    sandbox_started: bool = False
    integrity_clean: bool | None = None
    interrupted: bool = False


def _short(text: str) -> str:
    redacted: str = default_redactor.redact(str(text))
    return redacted if len(redacted) <= _MESSAGE_CHARS else redacted[:_MESSAGE_CHARS] + "..."


def classify_error(exc: BaseException) -> tuple[str, str | None]:
    """``(error_category, rule_id)`` for any exception the pipeline can meet."""
    if isinstance(exc, StepFailure):
        return exc.category, exc.rule_id
    if isinstance(exc, GitLabIntegrationError):
        return exc.category.value, _rule(exc.details)
    if isinstance(exc, SandboxError):
        return exc.category.value, _rule(exc.details)
    if isinstance(exc, EnginePolicyViolation):
        return "POLICY_VIOLATION", exc.rule_id
    if isinstance(exc, SelfCheckFailed):
        return "POLICY_VIOLATION", "selfcheck.failed"
    if isinstance(exc, KeyboardInterrupt):
        return "INTERRUPTED", None
    return "INTERNAL_ERROR", None


def error_details(exc: BaseException) -> dict[str, Any]:
    """Redacted, size-capped details of an error (violation lists, finding paths, ...)."""
    raw = getattr(exc, "details", None)
    if not isinstance(raw, Mapping):
        return {}
    capped: dict[str, Any] = {}
    for key, value in list(raw.items())[:20]:
        if isinstance(value, list | tuple):
            capped[str(key)] = [_short(str(item)) for item in value[:20]]
        elif isinstance(value, bool | int | float) or value is None:
            capped[str(key)] = value
        else:
            capped[str(key)] = _short(str(value))
    return capped


def _rule(details: Mapping[str, Any]) -> str | None:
    rule = details.get("rule_id")
    return str(rule) if rule else None


_PASSED_RE = re.compile(r"(\d+) passed")
_FAILED_RE = re.compile(r"(\d+) failed")
_ERRORS_RE = re.compile(r"(\d+) errors?\b")


def parse_pytest_counts(output: str) -> tuple[int | None, int | None, int | None]:
    """Best effort ``(passed, failed, errors)`` from pytest's summary; never raises."""
    try:
        tail = output[-4000:]

        def find(pattern: re.Pattern[str]) -> int | None:
            matches = pattern.findall(tail)
            return int(matches[-1]) if matches else None

        return find(_PASSED_RE), find(_FAILED_RE), find(_ERRORS_RE)
    except Exception:
        return None, None, None


def _known_categories() -> dict[str, bool]:
    """Every failure category the code knows, with the code's own retryable flag."""
    categories = {c.value: c in GITLAB_RETRYABLE for c in FailureCategory}
    categories.update({c.value: c in SANDBOX_RETRYABLE for c in SandboxFailureCategory})
    return categories


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ControlledChangePipeline:
    def __init__(
        self,
        gitlab: GitLabLike,
        runner: RunnerLike,
        policy: PolicyEngine,
        workspaces: WorkspaceManager,
        audit_sink: AuditSink | None = None,
        clock: Callable[[], datetime] = _utcnow,
        *,
        target_project: str,
        allowed_projects: Collection[str] | None = None,
        docker_cli: DockerCliLike | None = None,
        modifier: Modifier = builtin_modifier,
        online_selfcheck: bool = False,
        selfcheck_env: Mapping[str, str] | None = None,
        bot_name: str | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._gitlab = gitlab
        self._runner = runner
        self._policy = policy
        self._workspaces = workspaces
        self._audit: AuditSink = audit_sink or LoggingAuditSink()
        self._clock = clock
        self._target_project = target_project
        self._allowed = None if allowed_projects is None else tuple(allowed_projects)
        self._cli = docker_cli
        self._modifier = modifier
        self._online = online_selfcheck
        self._selfcheck_env = selfcheck_env
        self._bot_name = bot_name
        self._monotonic = monotonic

    # ----- audit / step plumbing --------------------------------------------------------

    def _emit(self, run: _Run, event_type: str, **metadata: Any) -> None:
        try:
            self._audit.emit(
                AuditEvent(
                    workflow_id=run.request.workflow_id,
                    event_type=event_type,
                    actor_id=ACTOR_ID,
                    metadata={
                        "policy_hash": self._policy.policy_hash,
                        "run_id": run.request.run_id,
                        **metadata,
                    },
                )
            )
        except Exception:
            logger.exception("Audit sink failed for %s", event_type)

    @contextmanager
    def _step(self, run: _Run, name: str) -> Iterator[_Step]:
        step = _Step()
        started_at = self._clock()
        started = self._monotonic()
        self._emit(run, "pipeline.step_started", step=name)

        def record(status: str, category: str | None = None, message: str | None = None) -> None:
            duration = round(self._monotonic() - started, 3)
            run.result.steps.append(
                StepRecord(
                    name=name,
                    status="skipped" if step.skipped and status == "ok" else status,  # type: ignore[arg-type]
                    started_at=started_at,
                    duration_seconds=duration,
                    key_ids={k: str(v) for k, v in step.ids.items()},
                    error_category=category,
                    error_message=message,
                )
            )

        try:
            yield step
        except BaseException as exc:
            category, rule_id = classify_error(exc)
            message = _short(str(exc))
            record("failed", category, message)
            if run.result.failed_step is None:
                run.result.failed_step = name
                run.result.error_category = category
                run.result.error_rule_id = rule_id
                run.result.error_message = message
                run.result.error_details = error_details(exc)
            self._emit(
                run,
                "pipeline.step_failed",
                step=name,
                error_category=category,
                rule_id=rule_id,
                message=message,
                key_ids=dict(step.ids),
            )
            if isinstance(exc, KeyboardInterrupt | SystemExit):
                run.interrupted = True
            raise
        else:
            record("ok")
            self._emit(run, "pipeline.step_completed", step=name, key_ids=dict(step.ids))

    # ----- the run ----------------------------------------------------------------------

    def run(self, request: ControlledChangeRequest) -> PipelineResult:
        result = PipelineResult(
            workflow_id=request.workflow_id,
            run_id=request.run_id,
            story_id=request.story_id,
            change_mode=request.change.mode,
            policy_hash=self._policy.policy_hash,
            started_at=self._clock(),
        )
        run = _Run(request=request, result=result)
        try:
            try:
                self._execute(run)
            except Exception:
                pass  # recorded by ``_step`` (failed_step, category, message)
        finally:
            try:
                self._cleanup(run)
            finally:
                self._finish(run)
        return result

    def _execute(self, run: _Run) -> None:
        self._preflight(run)
        self._verify_repository(run)
        self._record_base_before(run)
        with self._open_workspace(run) as workspace:
            run.workspace = workspace
            self._clone(run)
            self._checkout_base(run)
            self._create_feature_branch(run)
            self._snapshot(run)
            self._sandbox_modify(run)
            self._integrity_check(run)
            self._sandbox_validate(run)
            self._changed_path_check(run)
            self._commit(run)
            self._push(run)
            self._history_and_diff(run)
            self._draft_mr(run)
            self._verify_base_after(run)

    @contextmanager
    def _open_workspace(self, run: _Run) -> Iterator[Workspace]:
        request = run.request
        with self._step(run, "create_workspace") as step:
            workspace = self._workspaces.create(
                request.workflow_id, request.run_id, keep=request.keep_workspace
            )
            step.ids["workspace"] = workspace.path.name
        # ``Workspace.__exit__`` removes the directory even when a step raised.
        with workspace:
            yield workspace

    def _require_workspace(self, run: _Run) -> Workspace:
        if run.workspace is None:
            raise StepFailure("INTERNAL_ERROR", "no workspace is open")
        return run.workspace

    # ----- 1: preflight -----------------------------------------------------------------

    def _preflight(self, run: _Run) -> None:
        request = run.request
        with self._step(run, "preflight") as step:
            allowed = self._allowed if self._allowed is not None else configured_allowlist()
            assert_disposable_project(self._target_project, allowed)
            step.ids["project"] = self._target_project

            if not isinstance(self._policy, PolicyEngine):
                raise StepFailure("POLICY_VIOLATION", "no policy engine is loaded")
            step.ids["policy_hash"] = self._policy.policy_hash[:16]

            sandbox_policy = self._runner.policy
            if self._workspaces.root.resolve() != Path(sandbox_policy.workspace_root).resolve():
                raise StepFailure(
                    "INVALID_INPUT",
                    "the workspace manager and the sandbox use different workspace roots "
                    f"({self._workspaces.root} vs {sandbox_policy.workspace_root}); set "
                    "FACTORY_WORKSPACE_ROOT once for both",
                )
            limit = request.sandbox_timeout_seconds
            if limit is not None and limit > sandbox_policy.timeout_seconds:
                raise StepFailure(
                    "POLICY_VIOLATION",
                    "sandbox_timeout_seconds may only tighten the policy value "
                    f"({sandbox_policy.timeout_seconds}s)",
                    rule_id="pipeline.timeout_loosened",
                )

            report = run_selfcheck(
                self._policy,
                env=self._selfcheck_env if self._selfcheck_env is not None else os.environ,
                online=self._online,
                gitlab_service=self._gitlab if self._online else None,
                docker_cli=self._cli if self._online else None,
                sandbox_image=sandbox_policy.image,
                workspace_root=self._workspaces.root,
                known_categories=_known_categories(),
            )
            step.ids["selfcheck"] = "online" if self._online else "offline"
            if not report.ok:
                failed = ", ".join(c.name for c in report.checks if c.status == "fail")
                raise StepFailure(
                    "POLICY_VIOLATION", f"policy self-check failed: {failed}", rule_id="selfcheck"
                )

            if self._cli is not None:
                self._cli.run(["info"])  # DOCKER_UNAVAILABLE when the daemon is unreachable
                image = sandbox_policy.image
                info = self._cli.inspect_image(image)
                labels = ((info or {}).get("Config") or {}).get("Labels") or {}
                if info is None:
                    raise StepFailure("IMAGE_NOT_FOUND", f"sandbox image {image} is not available")
                if labels.get(IMAGE_LABEL) != "true":
                    raise StepFailure("IMAGE_NOT_FOUND", f"{image} lacks the {IMAGE_LABEL} label")
                step.ids["image"] = image
                reaped = reap_orphaned_containers(
                    self._cli, sandbox_policy.effective_timeout_ceiling + 300, self._audit
                )
                step.ids["reaped"] = str(len(reaped))
            else:
                step.ids["docker"] = "not checked"

    # ----- 2/3: verify, record base ------------------------------------------------------

    def _verify_repository(self, run: _Run) -> None:
        workflow_id = run.request.workflow_id
        with self._step(run, "verify_repository") as step:
            verification = self._gitlab.verify_repository(workflow_id)
            run.verification = verification
            run.result.base_branch = verification.base_branch
            step.ids["project"] = verification.path_with_namespace
            step.ids["base_branch"] = verification.base_branch
            allowed = self._allowed if self._allowed is not None else configured_allowlist()
            assert_disposable_project(
                self._target_project,
                allowed,
                resolved=[verification.path_with_namespace, str(verification.project_id)],
            )

    def _record_base_before(self, run: _Run) -> None:
        assert run.verification is not None
        with self._step(run, "record_base_before") as step:
            sha = self._gitlab.get_remote_ref_sha(
                run.request.workflow_id, run.verification.base_branch
            )
            run.result.base_sha_before = sha
            step.ids["base_sha"] = sha

    # ----- 4: clone, checkout, branch ----------------------------------------------------

    def _clone(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        with self._step(run, "clone") as step:
            clone = self._gitlab.clone_repository(workspace)
            step.ids["base_commit"] = clone.base_commit_sha

    def _checkout_base(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        with self._step(run, "checkout_base") as step:
            checkout = self._gitlab.checkout_base_branch(workspace)
            step.ids["head"] = checkout.head_sha

    def _create_feature_branch(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        request = run.request
        with self._step(run, "create_feature_branch") as step:
            branch = self._gitlab.create_feature_branch(
                workspace, request.story_id, request.title, request.if_branch_exists
            )
            run.result.branch = branch.name
            run.head_sha_before = branch.head_sha
            step.ids.update(branch=branch.name, reused=str(branch.reused), head=branch.head_sha)
            run.diff_before = self._gitlab.get_diff(workspace, max_bytes=1024)

    # ----- 5: snapshot -------------------------------------------------------------------

    def _snapshot(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        repo = workspace.repo_path
        with self._step(run, "snapshot") as step:
            added = write_local_excludes(repo, JUNK_EXCLUDES)
            step.ids["local_excludes"] = ",".join(JUNK_EXCLUDES)
            step.ids["excludes_added"] = str(len(added))
            self._assert_git_config_clean(repo)
            run.snapshot = snapshot_workspace(repo)
            run.digest_before = digest_workspace(repo)
            run.head_text_before = self._read_head(repo)
            step.ids["files"] = str(len(run.digest_before))

    @staticmethod
    def _read_head(repo: Path) -> str:
        return (repo / ".git" / "HEAD").read_text(encoding="utf-8", errors="replace").strip()

    @staticmethod
    def _assert_git_config_clean(repo: Path) -> None:
        text = (repo / ".git" / "config").read_text(encoding="utf-8", errors="replace")
        if default_redactor.redact(text) != text or scan_text(text, where=".git/config"):
            raise StepFailure("POLICY_VIOLATION", ".git/config contains credential material")

    # ----- 6/8: sandbox steps ------------------------------------------------------------

    def _sandbox(
        self, run: _Run, step_name: str, argv: list[str]
    ) -> tuple[SandboxResult, SandboxRunSummary]:
        workspace = self._require_workspace(run)
        request = run.request
        # The real policy check, before any container exists.
        self._policy.check_command(argv, context="validation", workflow_id=request.workflow_id)
        spec = SandboxSpec(
            workflow_id=request.workflow_id,
            run_id=f"{request.run_id}-{step_name}",
            workspace_path=workspace.repo_path,
            command=argv,
            env=dict(SANDBOX_ENV),
            timeout_seconds=request.sandbox_timeout_seconds,
            network_mode=NetworkMode.NONE,
            git_read_only=True,
        )
        run.sandbox_started = True
        result = self._runner.run(spec, context="validation")
        # The end of the output is what explains a failure; it is already redacted and capped.
        tail = default_redactor.redact((result.stdout + result.stderr)[-OUTPUT_TAIL_CHARS:])
        summary = SandboxRunSummary(
            step=step_name,
            status=result.status.value,
            exit_code=result.exit_code,
            duration_seconds=round(result.duration_seconds, 3),
            image_id=result.image_id,
            network_mode=result.network_mode.value,
            git_read_only=result.git_read_only,
            container_id=result.container_id,
            container_name=result.container_name,
            container_removed=result.container_removed,
            limits=result.applied_limits.model_dump(),
            stdout_truncated=result.stdout_truncated,
            stderr_truncated=result.stderr_truncated,
            output_tail=tail,
        )
        run.result.sandbox_runs.append(summary)
        return result, summary

    def _sandbox_modify(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        with self._step(run, "sandbox_modify") as step:
            plan = self._modifier(run.request, workspace.repo_path)
            run.plan = plan
            result, summary = self._sandbox(run, "modify", list(plan.argv))
            step.ids.update(status=summary.status, container=summary.container_id)
            if result.status is not SandboxStatus.COMPLETED:
                raise StepFailure(
                    result.failure_category or "COMMAND_FAILED",
                    f"the modify step ended with status {result.status.value}"
                    f" (exit code {result.exit_code}): {summary.output_tail[-200:]}",
                )

    # ----- 7: integrity ------------------------------------------------------------------

    def _check_integrity(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        repo = workspace.repo_path
        sandbox_policy = self._runner.policy
        report = check_workspace(
            repo,
            run.snapshot,
            max_total_bytes=sandbox_policy.max_workspace_bytes,
            forbidden_patterns=sandbox_policy.forbidden_file_patterns,
        )
        run.result.integrity = IntegritySummary(
            clean=report.clean,
            files_scanned=report.files_scanned,
            findings=[f.model_dump(mode="json") for f in report.findings[:50]],
        )
        run.integrity_clean = report.clean
        report.assert_clean()
        if self._read_head(repo) != run.head_text_before:
            raise StepFailure("POLICY_VIOLATION", ".git/HEAD changed during the sandbox step")
        self._assert_git_config_clean(repo)
        head = self._gitlab.get_diff(workspace, max_bytes=1024).head_sha
        branch_head = run.diff_before.head_sha if run.diff_before else run.head_sha_before
        if head != branch_head:
            raise StepFailure("POLICY_VIOLATION", "HEAD moved during the sandbox step")

    def _integrity_check(self, run: _Run) -> None:
        with self._step(run, "integrity_check") as step:
            self._check_integrity(run)
            step.ids["findings"] = "0"

    # ----- 9: validation -----------------------------------------------------------------

    def _sandbox_validate(self, run: _Run) -> None:
        command = run.request.validation_command
        with self._step(run, "sandbox_validate") as step:
            if command is None:
                step.skipped = True
                run.result.validation = ValidationSummary(status="skipped")
                return
            result, summary = self._sandbox(run, "validate", list(command))
            output = result.stdout + "\n" + result.stderr
            passed, failed, errors = parse_pytest_counts(output)
            ok = result.status is SandboxStatus.COMPLETED and result.exit_code == 0
            new_test: bool | None = None
            if run.plan is not None and run.plan.new_test_name:
                name = run.plan.new_test_name
                new_test = bool(re.search(rf"PASSED\s+\S*::{re.escape(name)}\b", output)) or (
                    f"{name} PASSED" in output
                )
                if not new_test and not re.search(r"\bPASSED\b", output):
                    new_test = None  # output carries no per-test lines (e.g. plain ``-q``)
            run.result.validation = ValidationSummary(
                status="passed" if ok else "failed",
                command=list(command),
                exit_code=result.exit_code,
                passed=passed,
                failed=failed,
                errors=errors,
                new_test_passed=new_test,
            )
            step.ids.update(status=summary.status, passed=str(passed), failed=str(failed))
            if not ok and run.request.require_validation_pass:
                raise StepFailure(
                    "VALIDATION_FAILED",
                    f"validation did not pass (status {result.status.value}, "
                    f"exit code {result.exit_code})",
                )

    # ----- 9b: changed paths -------------------------------------------------------------

    def _changed_path_check(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        with self._step(run, "changed_path_check") as step:
            self._check_integrity(run)  # the validation step is untrusted too
            run.digest_after = digest_workspace(workspace.repo_path)
            changed = changed_paths(run.digest_before, run.digest_after)
            step.ids["changed"] = ",".join(sorted(changed)) or "(none)"
            expected = run.request.expected_paths
            if expected is not None:
                extra = sorted(changed - expected)
                if extra:
                    raise StepFailure(
                        "POLICY_VIOLATION",
                        f"changed paths outside expected_paths: {', '.join(extra[:10])}",
                        rule_id="pipeline.unexpected_path",
                    )

    # ----- 10/11: commit, push -----------------------------------------------------------

    def _expected_files(self, run: _Run) -> frozenset[str] | None:
        before = {f.path for f in run.diff_before.files} if run.diff_before else set()
        if run.plan is not None and run.plan.paths is not None:
            return frozenset(before | run.plan.paths)
        return None

    def _commit(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        request = run.request
        with self._step(run, "commit") as step:
            commit = self._gitlab.commit_changes(
                workspace,
                request.workflow_id,
                request.story_id,
                request.title,
                engineering_run_id=request.run_id,
            )
            run.commit = commit
            run.result.commit_sha = commit.sha
            step.ids.update(commit=commit.sha, files=str(commit.files_changed))
            # Before anything is pushed: the commit must hold exactly what the host saw change.
            diff = self._gitlab.get_diff(workspace, max_bytes=1024)
            committed = {f.path for f in diff.files}
            before = {f.path for f in run.diff_before.files} if run.diff_before else set()
            host_changed = changed_paths(run.digest_before, run.digest_after)
            if committed != before | host_changed:
                raise StepFailure(
                    "POLICY_VIOLATION",
                    "the commit does not match the host's view of the changed paths: "
                    f"committed={sorted(committed)} host={sorted(before | host_changed)}",
                    rule_id="pipeline.commit_mismatch",
                )
            expected = request.expected_paths
            if expected is not None and not (committed - before) <= expected:
                raise StepFailure(
                    "POLICY_VIOLATION",
                    "the commit contains paths outside expected_paths",
                    rule_id="pipeline.unexpected_path",
                )

    def _push(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        with self._step(run, "push") as step:
            run.push_started = True
            pushed = self._gitlab.push_branch(workspace)
            run.result.pushed = True
            run.result.remote_branch_sha = pushed.remote_sha
            step.ids.update(branch=pushed.branch, sha=pushed.sha)
            if pushed.sha != (run.commit.sha if run.commit else None) or not pushed.remote_verified:
                raise StepFailure("GIT_CONFLICT", "the pushed SHA differs from the commit")

    # ----- 12: history and diff ----------------------------------------------------------

    def _history_and_diff(self, run: _Run) -> None:
        workspace = self._require_workspace(run)
        request = run.request
        assert run.commit is not None
        with self._step(run, "history_and_diff") as step:
            history = self._gitlab.get_commit_history(workspace)
            if not history or history[0].sha != run.commit.sha:
                raise StepFailure("POLICY_VIOLATION", "the newest commit is not the one created")
            newest = history[0]
            trailers = {
                "Workflow-ID": newest.workflow_id or "",
                "Story-ID": newest.story_id or "",
                "Engineering-Run": newest.engineering_run or "",
            }
            run.result.commit_trailers = trailers
            run.result.commit_author = newest.author_name
            expected_trailers = {
                "Workflow-ID": request.workflow_id,
                "Story-ID": request.story_id,
                "Engineering-Run": request.run_id,
            }
            trailers_ok = trailers == expected_trailers and bool(newest.author_name)
            if self._bot_name is not None:
                trailers_ok = trailers_ok and newest.author_name == self._bot_name
            self._set(run, "commit_has_trailers_and_bot_author", trailers_ok)
            if not trailers_ok:
                raise StepFailure(
                    "POLICY_VIOLATION", "commit trailers or author are not as expected"
                )

            diff = self._gitlab.get_diff(workspace)
            run.result.diff = DiffSummary(
                base_sha=diff.base_sha,
                head_sha=diff.head_sha,
                files=[
                    FileChange(
                        path=f.path,
                        status=f.status.value,
                        additions=f.additions,
                        deletions=f.deletions,
                    )
                    for f in diff.files
                ],
                additions=diff.total_additions,
                deletions=diff.total_deletions,
            )
            step.ids.update(files=str(diff.files_changed), additions=str(diff.total_additions))
            exact = self._diff_is_expected(run, diff)
            self._set(run, "diff_is_exactly_expected", exact)
            if not exact:
                raise StepFailure(
                    "POLICY_VIOLATION",
                    "the diff is not exactly the expected change: "
                    f"{[(f.path, f.additions, f.deletions) for f in diff.files]}",
                    rule_id="pipeline.unexpected_diff",
                )

    def _diff_is_expected(self, run: _Run, diff: DiffResult) -> bool:
        if diff.truncated or run.commit is None or diff.head_sha != run.commit.sha:
            return False
        files = {f.path: f for f in diff.files}
        expected = self._expected_files(run)
        if expected is None:
            expected = frozenset(changed_paths(run.digest_before, run.digest_after)) | {
                f.path for f in (run.diff_before.files if run.diff_before else [])
            }
        if set(files) != set(expected):
            return False
        if run.plan is None or run.plan.additions is None:
            return True
        before = {f.path: f for f in (run.diff_before.files if run.diff_before else [])}
        for path in run.plan.paths or ():
            prior = before.get(path)
            want_add = (prior.additions if prior else 0) + run.plan.additions
            want_del = (prior.deletions if prior else 0) + (run.plan.deletions or 0)
            if files[path].additions != want_add or files[path].deletions != want_del:
                return False
        return True

    # ----- 13: Draft MR ------------------------------------------------------------------

    def _mr_description(self, run: _Run) -> str:
        request = run.request
        validation = run.result.validation
        lines = [
            f"Automated controlled change `{request.run_id}` for `{request.story_id}`.",
            "",
            f"- Workflow: `{request.workflow_id}`",
            f"- Change: `{request.change.mode}` on `{request.change.target_file}`",
            f"- Commit: `{run.commit.sha if run.commit else ''}`",
            f"- Policy hash: `{self._policy.policy_hash[:16]}`",
        ]
        if validation is not None:
            lines.append(
                f"- Validation (sandbox, network none): {validation.status}"
                f" (passed={validation.passed}, failed={validation.failed})"
            )
        lines += ["", "Draft only: a human must review and merge. Nothing here auto-merges."]
        return "\n".join(lines)

    def _draft_mr(self, run: _Run) -> None:
        request = run.request
        with self._step(run, "draft_mr") as step:
            if not request.create_draft_mr:
                step.skipped = True
                self._set(run, "draft_mr_open_and_idempotent", None)
                return
            assert run.result.branch is not None
            description = self._mr_description(run)
            args = (request.workflow_id, run.result.branch, request.title, description)
            first = self._gitlab.create_draft_merge_request(*args)
            second = self._gitlab.create_draft_merge_request(*args)
            idempotent = second.iid == first.iid and second.reused
            run.result.merge_request = MergeRequestSummary(
                iid=first.iid,
                url=first.url,
                state=first.state,
                draft=first.draft,
                title=first.title,
                first_call_reused=first.reused,
                second_call_iid=second.iid,
                idempotent=idempotent,
            )
            step.ids.update(iid=str(first.iid), idempotent=str(idempotent))
            ok = first.draft and first.state == "opened" and idempotent
            self._set(run, "draft_mr_open_and_idempotent", ok)
            if not ok:
                raise StepFailure(
                    "POLICY_VIOLATION",
                    f"the merge request is not an open Draft or the second call returned "
                    f"!{second.iid} instead of !{first.iid}",
                )

    # ----- 14: base unchanged ------------------------------------------------------------

    def _verify_base_after(self, run: _Run) -> None:
        assert run.verification is not None and run.commit is not None
        workflow_id = run.request.workflow_id
        with self._step(run, "verify_base_after") as step:
            base_after = self._gitlab.get_remote_ref_sha(workflow_id, run.verification.base_branch)
            run.result.base_sha_after = base_after
            branch = run.result.branch
            assert branch is not None
            remote_branch = self._gitlab.get_remote_ref_sha(workflow_id, branch)
            run.result.remote_branch_sha = remote_branch
            unchanged = base_after == run.result.base_sha_before
            matches = remote_branch == run.commit.sha
            self._set(run, "base_sha_unchanged", unchanged)
            self._set(run, "branch_on_remote_matches_commit", matches)
            step.ids.update(base_after=base_after, remote_branch=remote_branch)
            if not unchanged:
                raise StepFailure(
                    "POLICY_VIOLATION",
                    "the base branch moved while the pipeline ran",
                    rule_id="pipeline.base_moved",
                )
            if not matches:
                raise StepFailure("GIT_CONFLICT", "the remote branch is not at the commit SHA")

    # ----- 15: cleanup, verdict ----------------------------------------------------------

    @staticmethod
    def _set(run: _Run, name: str, value: bool | None) -> None:
        run.result.criteria[name] = value

    def _cleanup(self, run: _Run) -> None:
        """Always runs. Verifies the workspace and containers are gone and lists leftovers."""
        result = run.result
        request = run.request
        started_at = self._clock()
        started = self._monotonic()
        leftovers = result.leftover_artifacts
        problems: list[str] = []

        workspace = run.workspace
        if workspace is not None:
            if request.keep_workspace:
                leftovers.append(
                    LeftoverArtifact(kind="workspace", ref=str(workspace.path), detail="kept")
                )
                self._set(run, "workspace_removed", None)
            elif workspace.path.exists():
                leftovers.append(LeftoverArtifact(kind="workspace", ref=str(workspace.path)))
                self._set(run, "workspace_removed", False)
                problems.append("workspace still exists")
            else:
                self._set(run, "workspace_removed", True)
        else:
            self._set(run, "workspace_removed", None)

        removed_flags = [s.container_removed for s in result.sandbox_runs]
        remaining = self._remaining_containers(run)
        for name in remaining:
            leftovers.append(LeftoverArtifact(kind="container", ref=name))
            problems.append(f"container {name} still exists")
        self._set(run, "containers_removed", all(removed_flags) and not remaining)

        if run.push_started and result.branch:
            leftovers.append(
                LeftoverArtifact(
                    kind="branch",
                    ref=result.branch,
                    detail="pushed" if result.pushed else "push attempted; verify on the remote",
                )
            )
        if result.merge_request is not None:
            leftovers.append(
                LeftoverArtifact(
                    kind="merge_request",
                    ref=f"!{result.merge_request.iid}",
                    detail=result.merge_request.url,
                )
            )
        if run.integrity_clean is not None:
            self._set(run, "integrity_clean", run.integrity_clean)
        validation = result.validation
        self._set(
            run, "validation_passed", validation is not None and validation.status == "passed"
        )

        duration = round(self._monotonic() - started, 3)
        status: Any = "failed" if problems else "ok"
        result.steps.append(
            StepRecord(
                name="cleanup",
                status=status,
                started_at=started_at,
                duration_seconds=duration,
                key_ids={"leftovers": str(len(leftovers))},
                error_category="CLEANUP_INCOMPLETE" if problems else None,
                error_message="; ".join(problems) or None,
            )
        )
        self._emit(
            run,
            "pipeline.step_failed" if problems else "pipeline.step_completed",
            step="cleanup",
            leftovers=len(leftovers),
            problems=problems,
        )

    def _remaining_containers(self, run: _Run) -> list[str]:
        if self._cli is None or not run.sandbox_started:
            return []
        request = run.request
        prefix = f"ai-factory-{request.workflow_id}-{request.run_id}-"
        try:
            rows = self._cli.list_labelled(f"ai-factory.workflow_id={request.workflow_id}")
        except Exception:
            logger.exception("Could not list sandbox containers during cleanup")
            return []
        names = (row.get("Names", "").split(",")[0].strip() for row in rows)
        return [name for name in names if name.startswith(prefix)]

    def _finish(self, run: _Run) -> None:
        run.result.finished_at = self._clock()
