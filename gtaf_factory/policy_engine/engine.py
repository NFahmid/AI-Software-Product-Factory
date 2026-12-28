"""``PolicyEngine``: the single enforcement point for the factory's security policy.

Every ``check_*`` method returns ``None`` when allowed and otherwise emits one
``policy.violation`` audit event and raises ``PolicyViolationError``. Every
audit event carries ``policy_hash`` so a run can be tied to the exact policy
that governed it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Literal

from gtaf_factory.factory_common.audit import AuditEvent, AuditSink, LoggingAuditSink
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.policy_engine import rules
from gtaf_factory.policy_engine.commands import CommandVerdict, evaluate_command
from gtaf_factory.policy_engine.credentials import (
    credential_names_for,
    evaluate_factory_environment,
    evaluate_sandbox_environment,
    production_patterns,
)
from gtaf_factory.policy_engine.errors import PolicyViolationError
from gtaf_factory.policy_engine.invariants import (
    ALLOWED_ACTIONS,
    ALWAYS_PROTECTED_BRANCHES,
    FORBIDDEN_ACTIONS,
    HUMAN_ACTOR_TYPE,
    MIN_FORBIDDEN_CHANGE_PATHS,
    MIN_FORBIDDEN_FILE_PATTERNS,
    NON_RETRYABLE_CATEGORIES,
)
from gtaf_factory.policy_engine.loader import LoadedPolicy, PolicyFingerprint, load_policy
from gtaf_factory.policy_engine.models import (
    ApprovalPolicy,
    CiGateSpec,
    EngineeringRetry,
    RetryPolicy,
    RetrySpec,
    ReviewLoopSpec,
    RiskyChangesSection,
    SecurityPolicy,
    parse_size,
)
from gtaf_factory.policy_engine.paths import find_forbidden_changes
from gtaf_factory.policy_engine.tools import HarnessToolPolicy, evaluate_tool, harness_tool_policy

logger = get_logger(__name__)

ACTOR_ID = "policy_engine"
NO_WORKFLOW = "none"
_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f]")

TimeoutComponent = Literal[
    "llm_call",
    "gitlab_api",
    "git_command",
    "docker_cli",
    "sandbox_agent",
    "sandbox_validation",
    "ci_step",
]


@dataclass(frozen=True)
class SandboxBaseline:
    """Sandbox values from the policy, as plain data (the sandbox builds its own model)."""

    memory: str
    memory_bytes: int
    cpus: float
    pids: int
    nofile: int
    tmpfs_size: str
    max_workspace_bytes: int
    max_output_bytes: int
    memory_ceiling: str
    cpus_ceiling: float
    timeout_ceiling_seconds: int
    pids_ceiling: int
    default_network_mode: str
    agent_step_network_mode: str
    egress_allowlist: tuple[str, ...]
    git_read_only: bool
    max_file_bytes: int
    forbidden_file_patterns: tuple[str, ...]
    allowed_secret_env_names: frozenset[str]
    validation_timeout_seconds: int
    agent_timeout_seconds: int
    docker_cli_timeout_seconds: int


class PolicyEngine:
    def __init__(self, loaded: LoadedPolicy, *, audit_sink: AuditSink | None = None) -> None:
        self._loaded = loaded
        self._audit: AuditSink = audit_sink or LoggingAuditSink()
        self._production_patterns = production_patterns(loaded.security.credentials)
        self._emit(
            "policy.loaded",
            NO_WORKFLOW,
            directory=str(loaded.directory),
            files=dict(loaded.fingerprint.files),
        )

    @classmethod
    def from_directory(
        cls,
        path: Path | str | None = None,
        audit_sink: AuditSink | None = None,
        *,
        workspace_root: Path | str | None = None,
    ) -> PolicyEngine:
        return cls(load_policy(path, workspace_root=workspace_root), audit_sink=audit_sink)

    # ----- read-only views ----------------------------------------------------------------

    @property
    def fingerprint(self) -> PolicyFingerprint:
        return self._loaded.fingerprint

    @property
    def policy_hash(self) -> str:
        return self._loaded.fingerprint.sha256

    @property
    def directory(self) -> Path:
        return self._loaded.directory

    @property
    def security(self) -> SecurityPolicy:
        return self._loaded.security

    @property
    def retry(self) -> RetryPolicy:
        return self._loaded.retry

    @property
    def approval(self) -> ApprovalPolicy:
        return self._loaded.approval

    @property
    def branch_prefix(self) -> str:
        return self.security.branches.required_prefix

    @property
    def effective_protected_branches(self) -> frozenset[str]:
        return ALWAYS_PROTECTED_BRANCHES | frozenset(self.security.branches.additional_protected)

    @property
    def protected_globs(self) -> tuple[str, ...]:
        return self.security.branches.protected_globs

    def effective_production_patterns(self) -> tuple[str, ...]:
        return tuple(p.pattern for p in self._production_patterns)

    def forbidden_file_patterns(self) -> tuple[str, ...]:
        extra = self.security.sandbox.additional_forbidden_file_patterns
        return tuple(dict.fromkeys((*MIN_FORBIDDEN_FILE_PATTERNS, *extra)))

    def forbidden_change_paths(self) -> tuple[str, ...]:
        extra = self.security.sandbox.forbidden_change_paths
        return tuple(dict.fromkeys((*MIN_FORBIDDEN_CHANGE_PATHS, *extra)))

    def max_file_bytes(self) -> int:
        return self.security.sandbox.max_file_bytes

    def risky_changes(self) -> RiskyChangesSection:
        """What makes a pushed change set wait for a person before CI (``risky_changes``)."""
        return self.security.risky_changes

    def credential_names_for(self, component: str) -> tuple[str, ...]:
        return credential_names_for(component, self.security.credentials)

    def harness_tool_policy(self) -> HarnessToolPolicy:
        return harness_tool_policy(self.security.tools)

    # ----- audit ----------------------------------------------------------------------------

    def _emit(self, event_type: str, workflow_id: str | None, **metadata: Any) -> None:
        try:
            self._audit.emit(
                AuditEvent(
                    workflow_id=workflow_id or NO_WORKFLOW,
                    event_type=event_type,
                    actor_id=ACTOR_ID,
                    metadata={"policy_hash": self.policy_hash, **metadata},
                )
            )
        except Exception:
            logger.exception("Audit sink failed for %s", event_type)

    def emit(self, event_type: str, workflow_id: str | None = None, **metadata: Any) -> None:
        """Emit a policy event (used by the self-check)."""
        self._emit(event_type, workflow_id, **metadata)

    def _deny(
        self,
        rule_id: str,
        message: str,
        *,
        workflow_id: str | None,
        component: str,
        category: str,
        **details: Any,
    ) -> PolicyViolationError:
        error = PolicyViolationError(rule_id, message, details)
        self._emit(
            "policy.violation",
            workflow_id,
            rule_id=rule_id,
            component=component,
            category=category,
            message=error.message,
            details=error.details,
        )
        return error

    def _check(
        self,
        verdict: CommandVerdict,
        *,
        workflow_id: str | None,
        component: str,
        category: str,
        **details: Any,
    ) -> None:
        if not verdict.allowed:
            assert verdict.rule_id is not None
            raise self._deny(
                verdict.rule_id,
                verdict.message,
                workflow_id=workflow_id,
                component=component,
                category=category,
                **details,
            )

    # ----- changed paths --------------------------------------------------------------------

    def check_changed_paths(
        self,
        paths: Collection[str],
        *,
        workflow_id: str | None = None,
        component: str = "engineering",
    ) -> None:
        """Deny a change set touching CI configuration, credential-like files, git internals
        or anything outside the repository (the lists come from the policy)."""
        problems = find_forbidden_changes(
            paths,
            file_patterns=self.forbidden_file_patterns(),
            path_patterns=self.forbidden_change_paths(),
        )
        if problems:
            raise self._deny(
                rules.CHANGE_PATH_FORBIDDEN,
                "the change set touches forbidden paths",
                workflow_id=workflow_id,
                component=component,
                category="change",
                violations=problems[:20],
                total=len(problems),
            )

    # ----- actions --------------------------------------------------------------------------

    def check_action(self, action: str, *, component: str, workflow_id: str | None = None) -> None:
        if action in FORBIDDEN_ACTIONS:
            raise self._deny(
                rules.ACTION_FORBIDDEN,
                f"action {action!r} is forbidden and not configurable",
                workflow_id=workflow_id,
                component=component,
                category="action",
                action=action,
            )
        if action not in ALLOWED_ACTIONS:
            raise self._deny(
                rules.ACTION_FORBIDDEN,
                f"unknown action {action!r} is denied",
                workflow_id=workflow_id,
                component=component,
                category="action",
                action=action,
            )

    # ----- branches -------------------------------------------------------------------------

    def check_branch_name(
        self, name: str, *, workflow_id: str | None = None, component: str = "branch_policy"
    ) -> None:
        cfg = self.security.branches
        problem: tuple[str, str] | None = None
        if not isinstance(name, str) or not name:
            problem = (rules.BRANCH_PATTERN, "branch name must be a non-empty string")
        elif len(name) > cfg.max_length:
            problem = (rules.BRANCH_PATTERN, f"branch name longer than {cfg.max_length}")
        elif _CONTROL_OR_SPACE.search(name):
            problem = (
                rules.BRANCH_PATTERN,
                "branch name contains whitespace or control characters",
            )
        elif name.startswith("refs/") or ".." in name or name.startswith("-"):
            problem = (rules.BRANCH_PATTERN, "branch name uses refs/, '..' or a leading '-'")
        elif not name.startswith(cfg.required_prefix):
            problem = (rules.BRANCH_PREFIX, f"branch must start with {cfg.required_prefix!r}")
        elif not cfg.compiled_pattern.fullmatch(name):
            problem = (rules.BRANCH_PATTERN, "branch name does not match the required pattern")
        if problem:
            raise self._deny(
                problem[0],
                problem[1],
                workflow_id=workflow_id,
                component=component,
                category="branch",
                branch=str(name)[:200],
            )

    @property
    def allowed_mr_targets(self) -> tuple[str, ...]:
        return self.security.branches.allowed_mr_targets

    @property
    def preferred_mr_target(self) -> str | None:
        return self.security.branches.preferred_mr_target

    @property
    def repository_base_is_mr_target(self) -> bool:
        """Whether a repository's own base branch may receive a Draft MR without being listed."""
        return self.security.branches.allow_repository_base_as_mr_target

    def check_mr_target(
        self,
        target: object,
        *,
        workflow_id: str | None = None,
        component: str = "merge_request",
        repository_base: str | None = None,
    ) -> str:
        """Return ``target`` if a Draft MR may target it, else raise ``PolicyViolationError``.

        Exact, case-sensitive match against ``branches.allowed_mr_targets``. A missing or blank
        target is refused too: nothing here ever defaults to main/master.

        ``repository_base`` is the base branch the repository was registered with (by a person:
        a saved connection, or GITLAB_BASE_BRANCH). With the policy's
        ``branches.allow_repository_base_as_mr_target`` set, a target equal to it is allowed too, so
        a newly added repository needs no policy edit.
        The caller passes it only when ``target`` is that base, never for another branch.
        """
        if not isinstance(target, str) or not target.strip():
            raise self._deny(
                rules.MR_TARGET_MISSING,
                "no target branch for the merge request",
                workflow_id=workflow_id,
                component=component,
                category="branch",
            )
        is_own_base = (
            self.repository_base_is_mr_target
            and isinstance(repository_base, str)
            and bool(repository_base.strip())
            and target == repository_base
        )
        if target not in self.allowed_mr_targets and not is_own_base:
            raise self._deny(
                rules.MR_TARGET_NOT_ALLOWED,
                "target branch is not on the merge request allowlist",
                workflow_id=workflow_id,
                component=component,
                category="branch",
                branch=target[:200],
            )
        return target

    def is_protected_branch(self, name: str, extra_protected: Collection[str] = ()) -> bool:
        def norm(value: str) -> str:
            return value.strip().removeprefix("refs/heads/").casefold()

        candidate = norm(name)
        exact = {
            norm(b) for b in (*self.effective_protected_branches, *extra_protected) if b.strip()
        }
        if candidate in exact:
            return True
        globs = (*self.protected_globs, *extra_protected)
        return any(fnmatchcase(candidate, norm(g)) for g in globs if g.strip())

    def check_branch_writable(
        self,
        name: str,
        *,
        base_branch: str | None,
        extra_protected: Collection[str] = (),
        workflow_id: str | None = None,
        component: str = "branch_policy",
    ) -> None:
        shown = str(name)[:200]
        if not isinstance(name, str) or self.is_protected_branch(name, extra_protected):
            raise self._deny(
                rules.BRANCH_PROTECTED,
                "branch is protected",
                workflow_id=workflow_id,
                component=component,
                category="branch",
                branch=shown,
            )
        if base_branch and name.strip().removeprefix("refs/heads/").casefold() == (
            base_branch.strip().casefold()
        ):
            raise self._deny(
                rules.BRANCH_BASE,
                "branch is the base/default branch",
                workflow_id=workflow_id,
                component=component,
                category="branch",
                branch=shown,
            )
        self.check_branch_name(name, workflow_id=workflow_id, component=component)

    # ----- commands / tools -------------------------------------------------------------------

    def evaluate_command(self, argv: object, *, context: str) -> CommandVerdict:
        """Dry-run verdict without auditing (CLI / previews)."""
        return evaluate_command(argv, context, self.security.commands)

    def check_command(self, argv: object, *, context: str, workflow_id: str | None = None) -> None:
        verdict = evaluate_command(argv, context, self.security.commands)
        executable = argv[0] if isinstance(argv, (list, tuple)) and argv else None
        self._check(
            verdict,
            workflow_id=workflow_id,
            component="commands",
            category="command",
            context=context,
            executable=str(executable)[:64] if executable is not None else None,
        )

    def command_validator(self, context: str, workflow_id: str | None = None) -> Any:
        """A ``Callable[[list[str]], None]`` for the sandbox's command hook."""

        def validate(argv: list[str]) -> None:
            self.check_command(argv, context=context, workflow_id=workflow_id)

        return validate

    def check_tool(self, agent: str, tool: str, *, workflow_id: str | None = None) -> None:
        self._check(
            evaluate_tool(agent, tool, self.security.tools),
            workflow_id=workflow_id,
            component="tools",
            category="tool",
            agent=agent,
            tool=tool,
        )

    # ----- credentials ----------------------------------------------------------------------

    def check_credential_access(
        self, component: str, env_name: str, *, workflow_id: str | None = None
    ) -> None:
        components = self.security.credentials.components
        if component not in components:
            raise self._deny(
                rules.CREDENTIAL_COMPONENT,
                f"unknown credential component {component!r}",
                workflow_id=workflow_id,
                component=component,
                category="credential",
                name=env_name,
            )
        if component == "agents" or env_name not in components[component].allowed:
            raise self._deny(
                rules.CREDENTIAL_NOT_ALLOWED,
                f"{component} may not access {env_name!r}",
                workflow_id=workflow_id,
                component=component,
                category="credential",
                name=env_name,
            )

    def check_environment(
        self,
        env: Mapping[str, str] | Collection[str],
        *,
        target: Literal["factory", "sandbox"],
        workflow_id: str | None = None,
        placeholders: Collection[str] = (),
    ) -> None:
        """Check environment variable *names* (values are never read or logged). ``placeholders``
        are names the caller set to ``PLACEHOLDER_VALUE`` (sandbox only)."""
        names = list(env.keys()) if isinstance(env, Mapping) else list(env)
        if target == "factory":
            findings = evaluate_factory_environment(names, self.security.credentials)
        elif target == "sandbox":
            findings = evaluate_sandbox_environment(
                names, self.security.credentials, placeholders=placeholders
            )
        else:
            raise ValueError(f"unknown environment target {target!r}")
        if findings:
            first = findings[0]
            raise self._deny(
                first.rule_id,
                f"{len(findings)} environment variable(s) not allowed for the {target}: "
                + ", ".join(f.name for f in findings[:20]),
                workflow_id=workflow_id,
                component=f"{target}_environment",
                category="credential",
                names=[f.name for f in findings],
                rule_ids=sorted({f.rule_id for f in findings}),
            )

    # ----- approvals ------------------------------------------------------------------------

    def check_approval_decision(
        self,
        gate: str,
        decision: str,
        *,
        actor_type: str | None,
        comment: str | None,
        workflow_id: str | None = None,
    ) -> None:
        def deny(rule_id: str, message: str) -> PolicyViolationError:
            return self._deny(
                rule_id,
                message,
                workflow_id=workflow_id,
                component="approval",
                category="approval",
                gate=gate,
                decision=decision,
                actor_type=str(actor_type),
            )

        if not isinstance(actor_type, str) or actor_type.strip().lower() != HUMAN_ACTOR_TYPE:
            raise deny(rules.APPROVAL_AI_ACTOR, "only a human may decide an approval gate")
        cfg = self.approval.gates.get(gate)
        if cfg is None or decision not in cfg.allowed_decisions:
            raise deny(
                rules.APPROVAL_DECISION, f"decision {decision!r} is not allowed for {gate!r}"
            )
        if decision in cfg.comment_required_for and not (comment and comment.strip()):
            raise deny(rules.APPROVAL_COMMENT_REQUIRED, f"a comment is required to {decision}")

    # ----- timeouts / retries ---------------------------------------------------------------

    def timeout_for(self, component: TimeoutComponent | str) -> int:
        try:
            return int(getattr(self.retry.timeouts_seconds, component))
        except AttributeError:
            raise ValueError(f"unknown timeout component {component!r}") from None

    def retry_for(self, category: str, step: str | None = None) -> RetrySpec:
        """Resolved retry spec; non-retryable or unlisted categories get ``max_attempts=1``.

        With ``step`` the engineering step's own override (``engineering.by_step``) is applied
        on top of the per-category spec.
        """
        default = self.retry.retries.default
        spec = None
        for key, partial in self.retry.retries.by_category.items():
            if key.value == str(category):
                spec = partial
        if str(category) in NON_RETRYABLE_CATEGORIES or spec is None:
            return default.model_copy(update={"max_attempts": 1, "honor_retry_after": False})
        merged = default.model_dump() | {
            k: v for k, v in spec.model_dump().items() if v is not None
        }
        if step is not None:
            for key, partial in self.retry.engineering.by_step.get(step, {}).items():
                if key.value == str(category):
                    merged |= {k: v for k, v in partial.model_dump().items() if v is not None}
        return RetrySpec.model_validate(merged)

    def engineering_retry(self) -> EngineeringRetry:
        """Run-level limits of the engineering step (global retry cap, max resumes)."""
        return self.retry.engineering

    def review_loop(self) -> ReviewLoopSpec:
        return self.retry.review_loop

    def ci_gate(self) -> CiGateSpec:
        """How the CI gate classifies a required check that timed out."""
        return self.retry.ci_gate

    def schema_correction_attempts(self) -> int:
        return self.retry.schema_validation.max_correction_attempts

    # ----- sandbox --------------------------------------------------------------------------

    def sandbox_baseline(self) -> SandboxBaseline:
        sb = self.security.sandbox
        return SandboxBaseline(
            memory=sb.limits.memory,
            memory_bytes=parse_size(sb.limits.memory),
            cpus=float(sb.limits.cpus),
            pids=sb.limits.pids,
            nofile=sb.limits.nofile,
            tmpfs_size=sb.limits.tmpfs_size,
            max_workspace_bytes=sb.limits.max_workspace_bytes,
            max_output_bytes=sb.limits.max_output_bytes,
            memory_ceiling=sb.ceilings.memory,
            cpus_ceiling=float(sb.ceilings.cpus),
            timeout_ceiling_seconds=sb.ceilings.timeout_seconds,
            pids_ceiling=sb.ceilings.pids or sb.limits.pids,
            default_network_mode=sb.network.default_mode,
            agent_step_network_mode=sb.network.agent_step_mode,
            egress_allowlist=sb.network.egress_allowlist,
            git_read_only=sb.git_read_only,
            max_file_bytes=sb.max_file_bytes,
            forbidden_file_patterns=self.forbidden_file_patterns(),
            allowed_secret_env_names=frozenset(self.credential_names_for("sandbox_container")),
            validation_timeout_seconds=self.timeout_for("sandbox_validation"),
            agent_timeout_seconds=self.timeout_for("sandbox_agent"),
            docker_cli_timeout_seconds=self.timeout_for("docker_cli"),
        )
