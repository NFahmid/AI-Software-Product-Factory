"""``python -m devtools.bot_access_check read|write``: prove the bot's access to a real
project with the smallest possible footprint.

``read`` is completely read-only: it authenticates the three credentials, verifies the
repository, audits the protection of the branches that must never be touched
(``BOT_CHECK_NEVER_TOUCH``), records their commit SHAs, clones the base branch into a
temporary workspace (removed afterwards) and reports what a push or a Draft MR could
trigger (CI jobs, CODEOWNERS). If the protection gate passes it writes a plan file.

``write`` runs only with a fresh plan from a passed gate and ``--confirm``. It creates one
``ai-factory/`` branch, one new file, one commit by the bot, pushes that branch only, opens
one Draft MR (checked to be idempotent) and proves that the never-touch branches and the
base branch did not move. It never deletes anything; leftovers are reported for manual
cleanup.

Only public ``GitLabService`` methods are used for git and GitLab writes; facts the
service does not expose are read through a GET-only helper
(``tests/e2e/helpers/protection_audit.py``). A developer tool run from a source checkout; it is
not part of the installed package.

Exit codes: 0 PASS, 1 FAIL, 2 refused / configuration error, 3 a report would have
contained a secret (nothing was written).
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from pydantic_settings import BaseSettings, SettingsConfigDict

from gtaf_factory.engineering.ci_side_effects import analyse
from gtaf_factory.engineering.report import (
    CollectingAuditSink,
    SecretInReportError,
    audit_rows,
    scan_evidence,
)
from gtaf_factory.engineering.secret_scan import scan_text
from gtaf_factory.engineering.workspace_digest import changed_paths, digest_workspace
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.integrations.gitlab.branch_policy import build_branch_name, is_protected
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import GitLabIntegrationError
from gtaf_factory.integrations.gitlab.service import GitLabService, find_forbidden_paths
from gtaf_factory.integrations.gitlab.workspace import Workspace, WorkspaceManager
from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine import PolicyViolationError as EnginePolicyViolation

PLAN_SCHEMA = "bot-access-check-plan/1"
RESULT_SCHEMA = "bot-access-check-result/1"
PLAN_MAX_AGE = timedelta(minutes=60)
PLAN_CLOCK_SKEW = timedelta(minutes=2)
BRANCH_PREFIX = "ai-factory/"
BRANCH_TITLE = "bot-access-check"
BRANCH_RE = re.compile(r"^ai-factory/US-9[0-9]{5}-bot-access-check$")
RUN_ID_RE = re.compile(r"^[0-9a-f]{10}$")
COMMIT_SUMMARY = "bot access check [skip ci]"
MR_TITLE = "Draft: [ai-factory bot access check] please ignore"
MR_DESCRIPTION = (
    "This is an automated access test created by the AI Product Factory bot access check.\n\n"
    "Nothing here is to be reviewed or merged. The branch and this merge request can be "
    "deleted at any time."
)
EXIT_PASS, EXIT_FAIL, EXIT_REFUSED, EXIT_SECRET = 0, 1, 2, 3

T = TypeVar("T")


class BotCheckSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True
    )

    bot_check_never_touch: str = "main,dev,release/*"
    bot_check_file_dir: str = "ai-factory-smoke"
    bot_check_report_dir: str = "reports/bot-access-check"

    @property
    def never_touch(self) -> tuple[str, ...]:
        return tuple(p.strip() for p in self.bot_check_never_touch.split(",") if p.strip())


class RefusedError(Exception):
    """Phase 2 refuses to start. Raised before any network call."""


class StepFailed(Exception):
    def __init__(self, message: str, category: str = "ASSERTION", **details: Any) -> None:
        super().__init__(message)
        self.message = message
        self.category = category
        self.details = details


class _Stop(Exception):
    """A step failed; the remaining steps are skipped."""


@dataclass
class Step:
    id: str
    check: str
    result: str
    evidence: Any = None
    category: str | None = None


@dataclass
class Deps:
    """Everything that talks to the outside world, created lazily so that the phase-2
    refusal checks provably run before any of it exists."""

    settings: GitLabSettings
    check: BotCheckSettings
    engine: PolicyEngine
    service_factory: Callable[[], GitLabService]
    audit_api_factory: Callable[[], Any]
    workspaces: WorkspaceManager
    sink: CollectingAuditSink = field(default_factory=CollectingAuditSink)
    out: Callable[[str], None] = print
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    _service: GitLabService | None = None
    _api: Any = None

    @property
    def service(self) -> GitLabService:
        if self._service is None:
            self._service = self.service_factory()
        return self._service

    @property
    def api(self) -> Any:
        if self._api is None:
            self._api = self.audit_api_factory()
        return self._api

    def secrets(self) -> list[str]:
        tokens = (
            self.settings.gitlab_read_token,
            self.settings.gitlab_write_token,
            self.settings.gitlab_mr_token,
        )
        return [t.get_secret_value() for t in tokens if t.get_secret_value()]


def build_deps() -> Deps:
    settings = GitLabSettings()
    sink = CollectingAuditSink()
    engine = PolicyEngine.from_directory(
        audit_sink=sink, workspace_root=settings.factory_workspace_root
    )

    def audit_api() -> Any:
        # Test-tree helper on purpose (see module docstring): GET only, read credential.
        from tests.e2e.helpers.protection_audit import ReadOnlyGitLab

        return ReadOnlyGitLab.from_settings(settings)

    return Deps(
        settings=settings,
        check=BotCheckSettings(),
        engine=engine,
        service_factory=lambda: GitLabService(settings, policy=engine, audit_sink=sink),
        audit_api_factory=audit_api,
        workspaces=WorkspaceManager(settings.factory_workspace_root),
        sink=sink,
    )


# ----- output, records, reports (all secret-scanned) --------------------------------------


class Run:
    def __init__(self, deps: Deps, phase: str) -> None:
        self.deps = deps
        self.phase = phase
        self.steps: list[Step] = []
        self.remote_actions: list[str] = []
        self.secret_hits = 0
        self.failed: Step | None = None

    def emit(self, text: str = "") -> None:
        safe = default_redactor.redact(text)
        if scan_text(safe, known=self.deps.secrets()):
            self.secret_hits += 1
            safe = "[line withheld: the secret scan matched it]"
        self.deps.out(safe)

    def step(self, step_id: str, check: str, fn: Callable[[], tuple[T, Any]]) -> T:
        if self.failed is not None:
            self.steps.append(Step(step_id, check, "SKIPPED"))
            raise _Stop
        try:
            value, evidence = fn()
        except StepFailed as exc:
            self._fail(step_id, check, exc.category, exc.message, exc.details)
            raise _Stop from None
        except GitLabIntegrationError as exc:
            self._fail(step_id, check, exc.category.value, exc.message, exc.details)
            raise _Stop from None
        except Exception as exc:  # anything else is unexpected: stop
            name = type(exc).__name__
            self._fail(step_id, check, name, default_redactor.redact(str(exc))[:300], {})
            raise _Stop from None
        self.steps.append(Step(step_id, check, "PASS", evidence))
        return value

    def record(self, step_id: str, check: str, result: str, evidence: Any) -> None:
        self.steps.append(Step(step_id, check, result, evidence))

    def skip_rest(self, remaining: Sequence[tuple[str, str]]) -> None:
        done = {s.id for s in self.steps}
        for step_id, check in remaining:
            if step_id not in done:
                self.steps.append(Step(step_id, check, "SKIPPED"))

    def _fail(self, step_id: str, check: str, category: str, message: str, details: Any) -> None:
        step = Step(step_id, check, "FAIL", {"message": message, "details": details}, category)
        self.steps.append(step)
        self.failed = step
        self.emit(f"STOP at {step_id} ({check}): [{category}] {message}")

    def table(self) -> None:
        self.emit("")
        self.emit("| Check | Result | Evidence |")
        self.emit("|---|---|---|")
        for s in self.steps:
            evidence = _short(s.evidence)
            if s.category:
                evidence = f"[{s.category}] {evidence}"
            self.emit(f"| {s.id} {s.check} | {s.result} | {evidence} |")

    def write(self, directory: Path, prefix: str, payload: dict[str, Any]) -> Path:
        hits = scan_evidence(payload, self.deps.secrets())
        if hits:
            raise SecretInReportError(hits)
        stamp = self.deps.now().strftime("%Y%m%dT%H%M%SZ")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{prefix}-{stamp}.json"
        path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
        return path

    def result_payload(self, extra: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema": RESULT_SCHEMA,
            "phase": self.phase,
            "generated_at": self.deps.now().isoformat(),
            "verdict": "PASS" if self.failed is None else "FAIL",
            "failed_step": None if self.failed is None else self.failed.id,
            "steps": [s.__dict__ for s in self.steps],
            "remote_actions": self.remote_actions,
            "secret_scan": {"withheld_output_lines": self.secret_hits},
            "audit_events": audit_rows(self.deps.sink.snapshot()),
            **extra,
        }


def _short(evidence: Any, limit: int = 160) -> str:
    if evidence is None:
        return ""
    text = evidence if isinstance(evidence, str) else json.dumps(evidence, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ----- shared helpers -------------------------------------------------------------------------


def current_branch(workspace: Workspace) -> str | None:
    """The checked-out branch, read from ``.git/HEAD`` (no git process)."""
    head = (workspace.repo_path / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    return head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else None


def in_never_touch(name: str, never_touch: Sequence[str]) -> bool:
    return is_protected(name, never_touch)


def assert_safe_to_push(
    workspace: Workspace,
    *,
    expected_branch: str,
    never_touch: Sequence[str],
    engine: PolicyEngine,
    base_branch: str,
) -> str:
    """Our own last check before ``push_branch`` (the service has its own guards too)."""
    branch = current_branch(workspace)
    if branch is None:
        raise StepFailed("HEAD is detached; refusing to push", "POLICY_VIOLATION")
    if branch != expected_branch:
        raise StepFailed(
            "the checked-out branch is not the planned branch", "POLICY_VIOLATION", branch=branch
        )
    if not branch.startswith(BRANCH_PREFIX):
        raise StepFailed(f"branch does not start with {BRANCH_PREFIX}", "POLICY_VIOLATION")
    if in_never_touch(branch, never_touch):
        raise StepFailed("branch is in BOT_CHECK_NEVER_TOUCH", "POLICY_VIOLATION", branch=branch)
    try:
        engine.check_branch_writable(
            branch, base_branch=base_branch, extra_protected=never_touch, component="bot_check"
        )
    except EnginePolicyViolation as exc:
        raise StepFailed(exc.message, "POLICY_VIOLATION", rule_id=exc.rule_id) from None
    return branch


def guarded_push(
    service: GitLabService,
    workspace: Workspace,
    *,
    expected_branch: str,
    never_touch: Sequence[str],
    engine: PolicyEngine,
    base_branch: str,
) -> Any:
    assert_safe_to_push(
        workspace,
        expected_branch=expected_branch,
        never_touch=never_touch,
        engine=engine,
        base_branch=base_branch,
    )
    return service.push_branch(workspace)


def compare_shas(baseline: dict[str, str], current: dict[str, str]) -> list[str]:
    """Human-readable differences; empty when every baseline SHA is unchanged."""
    problems = []
    for name, sha in baseline.items():
        now = current.get(name)
        if now != sha:
            problems.append(f"{name}: {sha} -> {now}")
    for name in current.keys() - baseline.keys():
        problems.append(f"{name}: not in the baseline")
    return problems


def read_shas(service: GitLabService, workflow_id: str, names: Sequence[str]) -> dict[str, str]:
    return {name: service.get_remote_ref_sha(workflow_id, name) for name in names}


def _ok(api_result: Any, what: str) -> Any:
    if not api_result.ok:
        raise StepFailed(f"{what}: HTTP {api_result.status}", "READ_FAILED")
    return api_result.data


def _git_config_is_clean(workspace: Workspace, secrets: Sequence[str]) -> list[str]:
    text = (workspace.repo_path / ".git" / "config").read_text(encoding="utf-8", errors="replace")
    problems = []
    if any(s and s in text for s in secrets):
        problems.append("a credential value is present in .git/config")
    if re.search(r"://[^/\s]*@", text):
        problems.append("a remote URL in .git/config carries user information")
    return problems


UNPROTECTED_FINDING = "branch is not protected"


def gate_with_acceptance(audits: Sequence[Any], accepted: Sequence[str]) -> tuple[str, list[str]]:
    """The protection gate, where branches the operator explicitly accepted may be
    unprotected. Only that one finding is accepted: a branch with any other failure or an
    unclear result (for example a rule that lets the bot or Developers push) still fails."""
    from tests.e2e.helpers.protection_audit import gate

    accepted_now: list[str] = []
    remaining = []
    for audit in audits:
        if audit.branch in accepted and audit.failures == [UNPROTECTED_FINDING]:
            if not audit.unclear:
                accepted_now.append(audit.branch)
                continue
        remaining.append(audit)
    if not audits:
        return "FAILED", []
    return (gate(remaining) if remaining else "PASSED"), accepted_now


def _protection_summary(audits: Sequence[Any]) -> dict[str, Any]:
    return {a.branch: a.to_dict() for a in audits}


# ----- phase 1: read ------------------------------------------------------------------------

READ_STEPS = (
    ("R1", "authenticate (3 credentials)"),
    ("R2", "verify repository / Developer role"),
    ("R3", "metadata"),
    ("R4", "protection audit"),
    ("R5", "baseline SHAs"),
    ("R6", "clone (read-only)"),
    ("R7", "CI / CODEOWNERS side effects"),
)


def run_read(deps: Deps, accept_unprotected: Sequence[str] = ()) -> int:
    from tests.e2e.helpers.protection_audit import audit_branch, project_owner_ids

    run = Run(deps, "read")
    settings, check, engine = deps.settings, deps.check, deps.engine
    never_touch = check.never_touch
    unknown = sorted(set(accept_unprotected) - set(never_touch))
    if unknown:
        run.emit(
            "REFUSED (nothing was contacted): --accept-unprotected names branches that are "
            f"not in BOT_CHECK_NEVER_TOUCH: {', '.join(unknown)}"
        )
        return EXIT_REFUSED
    run_id = uuid.uuid4().hex[:10]
    story_id = f"US-9{random.randint(0, 99999):05d}"
    workflow_id = f"botcheck-{run_id}"
    branch = build_branch_name(story_id, BRANCH_TITLE, engine, workflow_id=workflow_id)
    new_file = f"{check.bot_check_file_dir.strip('/')}/bot-access-check-{run_id}.txt"
    facts: dict[str, Any] = {"run_id": run_id, "story_id": story_id, "workflow_id": workflow_id}
    gate_verdict = "NOT_RUN"
    findings: dict[str, Any] | None = None
    plan_path: Path | None = None
    baseline: dict[str, str] | None = None

    run.emit(f"Bot access check, phase 1 (read-only). run_id={run_id}")
    run.emit(f"Never touch: {', '.join(never_touch)}")
    if accept_unprotected:
        run.emit(f"Operator accepts these may be unprotected: {', '.join(accept_unprotected)}")
    try:

        def r1() -> tuple[Any, Any]:
            ident = deps.service.authenticate(workflow_id)
            run.remote_actions.append("GET /user with each of the 3 credentials")
            users = {(c.user_id, c.username) for c in (ident.read, ident.write, ident.mr)}
            if len(users) != 1:
                raise StepFailed(
                    "the three credentials belong to different users",
                    "CREDENTIAL_MISMATCH",
                    users=sorted(u[1] for u in users),
                )
            project = _ok(deps.api.project(), "GET project")
            run.remote_actions.append("GET project details (read-only helper)")
            owners = project_owner_ids(project)
            bot_id = ident.read.user_id
            if bot_id in {owners["creator_id"], owners["owner_id"]}:
                raise StepFailed(
                    "the bot is the project's creator/owner; this looks like a personal account",
                    "WRONG_ACCOUNT",
                    **owners,
                )
            scopes = deps.service.token_scopes(workflow_id)
            run.remote_actions.append("GET /personal_access_tokens/self with each credential")
            same = len(set(deps.secrets())) == 1 and len(deps.secrets()) == 3
            facts["bot"] = {"user_id": bot_id, "username": ident.read.username}
            facts["project"] = project
            return ident, {
                "bot_username": ident.read.username,
                "bot_user_id": bot_id,
                "bot_name": ident.read.name,
                "project_creator_id": owners["creator_id"],
                "project_owner_id": owners["owner_id"],
                "token_scopes": scopes.model_dump(),
                "same_token_for_all_three": same,
                "please_confirm": "this bot username is NOT your personal account",
            }

        ident = run.step("R1", "authenticate (3 credentials)", r1)
        bot_id = ident.read.user_id

        def r2() -> tuple[Any, Any]:
            if settings.gitlab_allow_elevated_access:
                raise StepFailed("GITLAB_ALLOW_ELEVATED_ACCESS must be false", "CONFIGURATION")
            ver = deps.service.verify_repository(workflow_id)
            run.remote_actions.append("GET project, base branch, access levels (verify)")
            if ver.write_access_level != 30 or ver.mr_access_level != 30:
                raise StepFailed(
                    "the bot must have exactly the Developer role (30)",
                    "PERMISSION",
                    write=ver.write_access_level,
                    mr=ver.mr_access_level,
                )
            return ver, {
                "project": ver.path_with_namespace,
                "project_id": ver.project_id,
                "visibility": facts["project"].get("visibility"),
                "default_branch": ver.default_branch,
                "base_branch": ver.base_branch,
                "access_level": {"write": ver.write_access_level, "mr": ver.mr_access_level},
                "gitlab_protected_branches": ver.gitlab_protected_branches,
                "protection_source": ver.protection_source,
            }

        ver = run.step("R2", "verify repository / Developer role", r2)

        def r3() -> tuple[Any, Any]:
            meta = deps.service.get_repository_metadata(workflow_id)
            return meta, {
                "name": meta.name,
                "web_url": meta.web_url,
                "visibility": meta.visibility,
                "last_activity_at": meta.last_activity_at,
            }

        run.step("R3", "metadata", r3)

        def r4() -> tuple[Any, Any]:
            found = [audit_branch(deps.api, name, bot_id) for name in never_touch]
            run.remote_actions.append("GET branch + protection rules for each never-touch branch")
            return found, None

        audits = run.step("R4", "protection audit", r4)
        gate_verdict, accepted = gate_with_acceptance(audits, accept_unprotected)
        facts["protection_audit"] = _protection_summary(audits)
        facts["accepted_unprotected"] = accepted
        # Replace the generic PASS with the gate's own verdict; a non-passing gate is a
        # finding, not a crash, so the remaining read-only steps still run.
        r4_result = "PASS" if gate_verdict == "PASSED" else gate_verdict
        if gate_verdict == "PASSED" and accepted:
            r4_result = "PASS (accepted risk)"
        run.steps[-1] = Step(
            "R4",
            "protection audit",
            r4_result,
            {
                "verdicts": {a.branch: a.verdict for a in audits},
                "accepted_unprotected": accepted,
            },
        )
        for audit in audits:
            d = audit.to_dict()
            run.emit(
                f"  R4 {audit.branch}: {audit.verdict}; protected={d['protected']}; "
                f"push={d['who_may_push']}; merge={d['who_may_merge']}; "
                f"force-push allowed={audit.allow_force_push}; bot_can_push={d['bot_can_push']}"
            )
            for reason in audit.failures + audit.unclear:
                run.emit(f"     - {reason}")
            if audit.branch in accepted:
                run.emit(
                    "     - ACCEPTED by the operator (--accept-unprotected): the bot could push "
                    "here; only this tool's own guards and the SHA checks protect it"
                )

        def r5() -> tuple[Any, Any]:
            names = list(dict.fromkeys([*never_touch, ver.base_branch]))
            shas = read_shas(deps.service, workflow_id, names)
            run.remote_actions.append("GET branch SHA for each never-touch branch and the base")
            existing = deps.api.branch_names()
            run.remote_actions.append("GET list of all branch names")
            facts["existing_branches"] = existing.data if existing.ok else None
            return shas, {**shas, "existing_branch_count": len(existing.data or [])}

        baseline = run.step("R5", "baseline SHAs", r5)

        with deps.workspaces.create(workflow_id, f"{run_id}r") as workspace:

            def r6() -> tuple[Any, Any]:
                clone = deps.service.clone_repository(workspace, depth=1)
                checkout = deps.service.checkout_base_branch(workspace)
                run.remote_actions.append(
                    f"git clone --depth 1 --single-branch {ver.base_branch} (read credential)"
                )
                problems = _git_config_is_clean(workspace, deps.secrets())
                if problems:
                    raise StepFailed("; ".join(problems), "CREDENTIAL_LEAK")
                if clone.base_commit_sha != baseline[ver.base_branch]:
                    raise StepFailed(
                        "the base branch moved during the read phase",
                        "BASE_MOVED",
                        baseline=baseline[ver.base_branch],
                        clone=clone.base_commit_sha,
                    )
                return clone, {
                    "base_commit_sha": clone.base_commit_sha,
                    "head": checkout.head_sha,
                    "git_config_clean": True,
                }

            run.step("R6", "clone (read-only)", r6)

            def r7() -> tuple[Any, Any]:
                project = facts["project"]
                result = analyse(
                    workspace.repo_path,
                    branch=branch,
                    base_branch=ver.base_branch,
                    default_branch=ver.default_branch,
                    project_path=ver.path_with_namespace,
                    new_file=new_file,
                    ci_config_path=project.get("ci_config_path") or None,
                    auto_devops_enabled=project.get("auto_devops_enabled"),
                ).to_dict()
                rules = deps.api.approval_rules()
                run.remote_actions.append("GET approval rules")
                result["approval_rules"] = (
                    [
                        {"name": r.get("name"), "approvals_required": r.get("approvals_required")}
                        for r in rules.data
                    ]
                    if rules.ok and isinstance(rules.data, list)
                    else f"not visible to the bot (HTTP {rules.status})"
                )
                return result, result

            findings = run.step("R7", "CI / CODEOWNERS side effects", r7)
        workspace_removed = not workspace.path.exists()
        facts["workspace_removed"] = workspace_removed
        if not workspace_removed:
            raise StepFailed("the local workspace was not removed", "CLEANUP")
    except _Stop:
        run.skip_rest(READ_STEPS)
    except StepFailed as exc:
        run._fail("cleanup", "workspace cleanup", exc.category, exc.message, exc.details)

    if findings is not None:
        _print_findings(run, findings)

    if (
        run.failed is None
        and gate_verdict == "PASSED"
        and findings is not None
        and baseline is not None
    ):
        decision = bool(findings["requires_explicit_decision"])
        plan = {
            "schema": PLAN_SCHEMA,
            "created_at": deps.now().isoformat(),
            "gate": gate_verdict,
            "accepted_unprotected": facts.get("accepted_unprotected", []),
            "requires_explicit_decision": decision,
            "decision_reasons": findings["decision_reasons"],
            **{k: facts[k] for k in ("run_id", "story_id", "workflow_id")},
            "gitlab_host": settings.gitlab_host,
            "target_project": settings.require_target_project(),
            "project_path": ver.path_with_namespace,
            "project_id": ver.project_id,
            "base_branch": ver.base_branch,
            "base_sha": baseline[ver.base_branch],
            "default_branch": ver.default_branch,
            "never_touch": list(never_touch),
            "protected_branches": ver.protected_branches,
            "baseline_shas": baseline,
            "existing_branches": facts.get("existing_branches"),
            "bot": facts["bot"],
            "proposed_branch": branch,
            "proposed_file": new_file,
            "merge_request": {"title": MR_TITLE, "target_branch": ver.base_branch},
            "protection_audit": facts["protection_audit"],
            "side_effects": findings,
        }
        try:
            plan_path = run.write(Path(check.bot_check_report_dir), "plan", plan)
        except SecretInReportError as exc:
            run.emit(f"Plan NOT written: {exc}")
            return EXIT_SECRET
    else:
        reason = f"gate {gate_verdict}" if run.failed is None else f"step {run.failed.id} failed"
        run.emit(f"No write plan produced ({reason}).")

    run.table()
    result = run.result_payload(
        {
            "gate": gate_verdict,
            "plan_file": str(plan_path) if plan_path else None,
            "protection_audit": facts.get("protection_audit"),
            "baseline_shas": baseline,
        }
    )
    try:
        result_path = run.write(Path(check.bot_check_report_dir), "result-read", result)
    except SecretInReportError as exc:
        run.emit(f"Result NOT written: {exc}")
        return EXIT_SECRET
    run.emit(f"Result: {result_path}")
    if plan_path:
        run.emit(f"Plan:   {plan_path}")
        if findings and findings["requires_explicit_decision"]:
            run.emit("Plan is marked REQUIRES_EXPLICIT_DECISION (see the R7 findings above).")
        run.emit("Phase 2 runs only after an explicit 'PROCEED WITH WRITE'.")
    return EXIT_PASS if plan_path and run.failed is None else EXIT_FAIL


def _print_findings(run: Run, findings: dict[str, Any]) -> None:
    run.emit("")
    run.emit("R7 findings (nothing was executed):")
    run.emit(f"  CI files read: {findings['files_read'] or 'none'}")
    run.emit(f"  workflow: {findings['workflow']}")
    for job in findings["jobs"]:
        flag = f"  DEPLOY-LIKE: {'; '.join(job['deploy_reasons'])}" if job["deploy_like"] else ""
        run.emit(
            f"  job {job['name']} (stage {job['stage']}): push={job['push']} "
            f"merge_request={job['merge_request']}{flag}"
        )
    run.emit(f"  MR templates: {findings['merge_request_templates'] or 'none'}")
    run.emit(f"  CODEOWNERS: {findings['codeowners']}")
    run.emit(f"  approval rules: {findings.get('approval_rules')}")
    for note in findings["notes"]:
        run.emit(f"  note: {note}")
    if findings["requires_explicit_decision"]:
        run.emit("  REQUIRES_EXPLICIT_DECISION because:")
        for reason in findings["decision_reasons"]:
            run.emit(f"    - {reason}")


# ----- phase 2: write ------------------------------------------------------------------------

WRITE_STEPS = (
    ("W0", "re-check protection and SHAs"),
    ("W1", "workspace + clone"),
    ("W2", "branch created"),
    ("W3", "one new file"),
    ("W4", "pre-commit assertions"),
    ("W5", "commit (bot author, trailers)"),
    ("W6", "pre-push assertions"),
    ("W7", "push to the new branch only"),
    ("W8", "diff = one new file"),
    ("M1", "Draft MR"),
    ("M2", "idempotent"),
    ("S1", "the never-touch branches unchanged"),
)


def preflight_write(
    plan_path: Path | None,
    *,
    confirm: bool,
    accept_ci_risk: bool,
    settings: GitLabSettings,
    check: BotCheckSettings,
    engine: PolicyEngine,
    now: datetime,
) -> dict[str, Any]:
    """Every refusal condition, checked locally before anything touches the network."""
    if not confirm:
        raise RefusedError("--confirm is required")
    if plan_path is None or not plan_path.is_file():
        raise RefusedError("the plan file does not exist")
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RefusedError(f"the plan file cannot be read: {type(exc).__name__}") from None
    if not isinstance(plan, dict) or plan.get("schema") != PLAN_SCHEMA:
        raise RefusedError("not a bot-access-check plan")
    if plan.get("gate") != "PASSED":
        raise RefusedError("the plan was not produced by a passed protection gate")
    accepted = plan.get("accepted_unprotected", [])
    if not isinstance(accepted, list) or not set(accepted) <= set(check.never_touch):
        raise RefusedError("the plan accepts unprotected branches outside BOT_CHECK_NEVER_TOUCH")
    try:
        created = datetime.fromisoformat(str(plan.get("created_at")))
    except ValueError:
        raise RefusedError("the plan has no valid creation time") from None
    if created.tzinfo is None:
        raise RefusedError("the plan creation time has no time zone")
    if now - created > PLAN_MAX_AGE:
        raise RefusedError("the plan is older than 60 minutes; run phase 1 again")
    if created - now > PLAN_CLOCK_SKEW:
        raise RefusedError("the plan creation time is in the future")
    if plan.get("requires_explicit_decision") and not accept_ci_risk:
        raise RefusedError(
            "the plan is marked REQUIRES_EXPLICIT_DECISION; --accept-ci-risk was not given"
        )
    if settings.gitlab_host.casefold() != str(plan.get("gitlab_host", "")).casefold():
        raise RefusedError("GITLAB_URL does not match the plan")
    if settings.gitlab_target_project.strip() != plan.get("target_project"):
        raise RefusedError("GITLAB_TARGET_PROJECT does not match the plan")
    base = plan.get("base_branch")
    if settings.base_branch_override not in (None, base):
        raise RefusedError("GITLAB_BASE_BRANCH does not match the plan")
    never_touch = check.never_touch
    if not set(plan.get("never_touch") or []) <= set(never_touch) or not never_touch:
        raise RefusedError("BOT_CHECK_NEVER_TOUCH differs from the plan")
    if not RUN_ID_RE.fullmatch(str(plan.get("run_id"))):
        raise RefusedError("the plan run id is malformed")
    branch = str(plan.get("proposed_branch"))
    if not branch.startswith(BRANCH_PREFIX) or not BRANCH_RE.fullmatch(branch):
        raise RefusedError(f"the proposed branch must be {BRANCH_PREFIX}US-9NNNNN-{BRANCH_TITLE}")
    if in_never_touch(branch, never_touch) or branch == base:
        raise RefusedError("the proposed branch is in BOT_CHECK_NEVER_TOUCH or is the base")
    try:
        engine.check_branch_writable(
            branch,
            base_branch=base,
            extra_protected=[*never_touch, *(plan.get("protected_branches") or [])],
            component="bot_check",
        )
    except EnginePolicyViolation as exc:
        raise RefusedError(f"the policy refuses the branch: {exc.message}") from None
    expected_file = f"{check.bot_check_file_dir.strip('/')}/bot-access-check-{plan['run_id']}.txt"
    if plan.get("proposed_file") != expected_file:
        raise RefusedError("the proposed file path does not match the plan run id")
    baseline = plan.get("baseline_shas")
    if not isinstance(baseline, dict) or set(never_touch) - set(baseline) or base not in baseline:
        raise RefusedError("the plan has no baseline SHA for every never-touch branch")
    return plan


def file_content(run_id: str, created: datetime) -> str:
    return (
        "AI Product Factory - bot access check\n"
        f"run_id: {run_id}\n"
        f"created_at_utc: {created.isoformat()}\n"
        "created by the AI Product Factory bot access check; safe to delete; do not merge\n"
    )


def run_write(deps: Deps, plan_path: Path | None, *, confirm: bool, accept_ci_risk: bool) -> int:
    run = Run(deps, "write")
    try:
        plan = preflight_write(
            plan_path,
            confirm=confirm,
            accept_ci_risk=accept_ci_risk,
            settings=deps.settings,
            check=deps.check,
            engine=deps.engine,
            now=deps.now(),
        )
    except RefusedError as exc:
        run.emit(f"REFUSED (nothing was contacted): {exc}")
        return EXIT_REFUSED

    from tests.e2e.helpers.protection_audit import audit_branch, merge_request_flags

    never_touch = deps.check.never_touch
    accepted_unprotected: list[str] = list(plan.get("accepted_unprotected") or [])
    workflow_id, run_id, story_id = plan["workflow_id"], plan["run_id"], plan["story_id"]
    branch, base, new_file = plan["proposed_branch"], plan["base_branch"], plan["proposed_file"]
    baseline: dict[str, str] = plan["baseline_shas"]
    engine = deps.engine
    content = file_content(run_id, deps.now())
    state: dict[str, Any] = {"pushed": False, "mr": None}
    run.emit(f"Bot access check, phase 2 (write). run_id={run_id} branch={branch}")
    if accepted_unprotected:
        run.emit(f"Accepted as unprotected (from the plan): {', '.join(accepted_unprotected)}")

    try:

        def w0() -> tuple[Any, Any]:
            ident = deps.service.authenticate(workflow_id)
            run.remote_actions.append("GET /user with each of the 3 credentials")
            if ident.read.user_id != plan["bot"]["user_id"]:
                raise StepFailed(
                    "the credential no longer maps to the planned bot", "WRONG_ACCOUNT"
                )
            audits = [audit_branch(deps.api, name, ident.read.user_id) for name in never_touch]
            run.remote_actions.append("GET protection audit for each never-touch branch")
            verdict, _ = gate_with_acceptance(audits, accepted_unprotected)
            if verdict != "PASSED":
                raise StepFailed(
                    f"protection gate is now {verdict}", "GATE", audit=_protection_summary(audits)
                )
            ver = deps.service.verify_repository(workflow_id)
            if ver.base_branch != base or ver.path_with_namespace != plan["project_path"]:
                raise StepFailed("project/base branch differ from the plan", "PLAN_MISMATCH")
            current = read_shas(deps.service, workflow_id, list(baseline))
            run.remote_actions.append("GET branch SHAs (baseline re-check)")
            moved = compare_shas(baseline, current)
            if moved:
                raise StepFailed(
                    "a branch moved since the plan was made", "SHA_CHANGED", moved=moved
                )
            return ver, {"gate": verdict, "shas_unchanged": True}

        run.step("W0", "re-check protection and SHAs", w0)

        with deps.workspaces.create(workflow_id, f"{run_id}w") as workspace:
            repo = workspace.repo_path

            def w1() -> tuple[Any, Any]:
                clone = deps.service.clone_repository(workspace, depth=1)
                deps.service.checkout_base_branch(workspace)
                run.remote_actions.append(f"git clone --depth 1 --single-branch {base} (read)")
                if clone.base_commit_sha != plan["base_sha"]:
                    raise StepFailed("the base branch moved since W0", "SHA_CHANGED")
                return clone, {"base_commit_sha": clone.base_commit_sha}

            run.step("W1", "workspace + clone", w1)

            def w2() -> tuple[Any, Any]:
                info = deps.service.create_feature_branch(
                    workspace, story_id, BRANCH_TITLE, if_exists="fail"
                )
                run.remote_actions.append("git ls-remote for the new branch name (read)")
                if info.name != branch:
                    raise StepFailed("created branch name differs from the plan", "PLAN_MISMATCH")
                return info, {"name": info.name, "base_sha": info.base_sha}

            run.step("W2", "branch created", w2)

            def w3() -> tuple[Any, Any]:
                target = repo / new_file
                if target.exists() or target.is_symlink():
                    raise StepFailed("the new file already exists", "PLAN_MISMATCH")
                before = digest_workspace(repo)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
                changed = changed_paths(before, digest_workspace(repo))
                return changed, {"path": new_file, "bytes": len(content.encode())}

            changed = run.step("W3", "one new file", w3)

            def w4() -> tuple[Any, Any]:
                if current_branch(workspace) != branch:
                    raise StepFailed("not on the new branch", "POLICY_VIOLATION")
                if set(changed) != {new_file}:
                    raise StepFailed(
                        "the working tree changed more than the one new file",
                        "UNEXPECTED_CHANGES",
                        changed=sorted(changed),
                    )
                problems = find_forbidden_paths(
                    [new_file],
                    repo,
                    max_file_bytes=engine.max_file_bytes(),
                    patterns=engine.forbidden_file_patterns(),
                )
                if problems:
                    raise StepFailed(
                        "the new file is refused by the file guard", "POLICY_VIOLATION"
                    )
                return None, {"changed_paths": sorted(changed), "file_guard": "pass"}

            run.step("W4", "pre-commit assertions", w4)

            def w5() -> tuple[Any, Any]:
                commit = deps.service.commit_changes(
                    workspace, workflow_id, story_id, COMMIT_SUMMARY, engineering_run_id=run_id
                )
                if commit.files_changed != 1 or commit.branch != branch:
                    raise StepFailed(
                        "the commit is not exactly one file on the new branch", "ASSERTION"
                    )
                return commit, {"sha": commit.sha, "subject": commit.message.splitlines()[0]}

            commit = run.step("W5", "commit (bot author, trailers)", w5)

            def w6() -> tuple[Any, Any]:
                assert_safe_to_push(
                    workspace,
                    expected_branch=branch,
                    never_touch=never_touch,
                    engine=engine,
                    base_branch=base,
                )
                history = deps.service.get_commit_history(workspace)
                if len(history) != 1 or history[0].sha != commit.sha:
                    raise StepFailed(
                        "HEAD is not exactly one commit ahead of the base", "ASSERTION"
                    )
                top = history[0]
                if top.author_name != deps.settings.gitlab_bot_name:
                    raise StepFailed("the commit author is not the bot", "ASSERTION")
                if (top.workflow_id, top.story_id, top.engineering_run) != (
                    workflow_id,
                    story_id,
                    run_id,
                ):
                    raise StepFailed("the commit trailers are wrong", "ASSERTION")
                return history, {"ahead_of_base": 1, "author": top.author_name}

            run.step("W6", "pre-push assertions", w6)

            def w7() -> tuple[Any, Any]:
                result = guarded_push(
                    deps.service,
                    workspace,
                    expected_branch=branch,
                    never_touch=never_touch,
                    engine=engine,
                    base_branch=base,
                )
                state["pushed"] = True
                run.remote_actions.append(f"git push HEAD:refs/heads/{branch} (write credential)")
                remote = deps.service.get_remote_ref_sha(workflow_id, branch)
                if result.branch != branch or remote != commit.sha:
                    raise StepFailed("the remote branch does not match the commit", "ASSERTION")
                return result, {"branch": result.branch, "remote_sha": remote}

            run.step("W7", "push to the new branch only", w7)

            def w8() -> tuple[Any, Any]:
                diff = deps.service.get_diff(workspace)
                files = [(f.path, f.status.value, f.additions, f.deletions) for f in diff.files]
                expected = [(new_file, "added", content.count("\n"), 0)]
                if files != expected:
                    raise StepFailed(
                        "the diff is not exactly the one new file", "ASSERTION", files=files
                    )
                return diff, {"files": files}

            run.step("W8", "diff = one new file", w8)

        if workspace.path.exists():
            raise StepFailed("the local workspace was not removed", "CLEANUP")

        def m1() -> tuple[Any, Any]:
            mr = deps.service.create_draft_merge_request(
                workflow_id, branch, MR_TITLE, MR_DESCRIPTION, target_branch=base
            )
            state["mr"] = mr
            run.remote_actions.append("GET open MRs for the branch, then POST one Draft MR")
            flags = merge_request_flags(_ok(deps.api.merge_request(mr.iid), "GET MR"))
            if mr.reused:
                raise StepFailed("an MR for this branch already existed", "ASSERTION")
            if (
                not (mr.draft and flags["draft"])
                or flags["state"] != "opened"
                or flags["auto_merge"]
            ):
                raise StepFailed(
                    "the MR is not an open Draft without automatic merge", "ASSERTION", flags=flags
                )
            return mr, {"iid": mr.iid, "url": mr.url, "flags": flags}

        mr = run.step("M1", "Draft MR", m1)

        def m2() -> tuple[Any, Any]:
            again = deps.service.create_draft_merge_request(
                workflow_id, branch, MR_TITLE, MR_DESCRIPTION, target_branch=base
            )
            run.remote_actions.append("GET open MRs for the branch (reused, no second POST)")
            if again.iid != mr.iid or not again.reused:
                raise StepFailed("the second call did not return the same MR", "ASSERTION")
            return again, {"iid": again.iid, "reused": again.reused}

        run.step("M2", "idempotent", m2)

        def s1() -> tuple[Any, Any]:
            after = read_shas(deps.service, workflow_id, list(baseline))
            moved = compare_shas(baseline, after)
            if moved:
                raise StepFailed("a never-touch or base branch changed", "SHA_CHANGED", moved=moved)
            before_names = plan.get("existing_branches")
            names = deps.api.branch_names()
            new_branches = None
            if before_names is not None and names.ok:
                new_branches = sorted(set(names.data) - set(before_names))
                if new_branches != [branch]:
                    raise StepFailed(
                        "unexpected new remote branches", "ASSERTION", new_branches=new_branches
                    )
            pipelines = _pipelines(deps.api, branch, mr.iid)
            run.remote_actions.append("GET branch SHAs, branch list, pipelines and jobs")
            return after, {
                "before": baseline,
                "after": after,
                "new_branches": new_branches,
                "pipelines": pipelines,
            }

        run.step("S1", "the never-touch branches unchanged", s1)
    except _Stop:
        run.skip_rest(WRITE_STEPS)
    except StepFailed as exc:
        run._fail("cleanup", "workspace cleanup", exc.category, exc.message, exc.details)

    remote_state = _remote_state(deps.api, branch) if state["pushed"] or state["mr"] else {}
    run.table()
    leftovers = []
    if state["pushed"]:
        leftovers.append(f"remote branch: {branch}")
    if state["mr"] is not None:
        leftovers.append(f"Draft MR !{state['mr'].iid}: {state['mr'].url}")
    result = run.result_payload(
        {"plan_file": str(plan_path), "leftovers": leftovers, "remote_state": remote_state}
    )
    try:
        path = run.write(Path(deps.check.bot_check_report_dir), "result", result)
    except SecretInReportError as exc:
        run.emit(f"Result NOT written: {exc}")
        return EXIT_SECRET
    run.emit("")
    run.emit("Remote actions taken:")
    for action in run.remote_actions:
        run.emit(f"  - {action}")
    run.emit("Leftovers to clean up in the GitLab UI:" if leftovers else "Nothing left remotely.")
    for item in leftovers:
        run.emit(f"  - {item}")
    run.emit(f"Result: {path}")
    return EXIT_PASS if run.failed is None else EXIT_FAIL


def _pipelines(api: Any, branch: str, iid: int) -> list[dict[str, Any]]:
    found: dict[int, dict[str, Any]] = {}
    for result in (api.pipelines_for_ref(branch), api.merge_request_pipelines(iid)):
        for p in result.data if result.ok and isinstance(result.data, list) else []:
            found[p["id"]] = {"id": p["id"], "status": p.get("status"), "source": p.get("source")}
    for pid, info in found.items():
        jobs = api.pipeline_jobs(pid)
        info["jobs"] = (
            [
                {"name": j.get("name"), "stage": j.get("stage"), "status": j.get("status")}
                for j in jobs.data
            ]
            if jobs.ok
            else f"HTTP {jobs.status}"
        )
    return list(found.values())


def _remote_state(api: Any, branch: str) -> dict[str, Any]:
    try:
        exists = api.branch(branch)
        mrs = api.open_merge_requests(branch)
    except Exception as exc:  # reporting only
        return {"error": type(exc).__name__}
    return {
        "branch_exists": exists.ok,
        "branch_sha": (exists.data or {}).get("commit", {}).get("id") if exists.ok else None,
        "open_merge_requests": [m.get("web_url") for m in mrs.data] if mrs.ok else None,
    }


# ----- CLI ---------------------------------------------------------------------------------------


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m devtools.bot_access_check")
    sub = parser.add_subparsers(dest="phase", required=True)
    read = sub.add_parser("read", help="phase 1: read-only checks and a write plan")
    read.add_argument(
        "--accept-unprotected",
        action="append",
        default=[],
        metavar="BRANCH",
        help="a BOT_CHECK_NEVER_TOUCH branch the operator accepts may be unprotected on "
        "GitLab (repeatable); only the 'not protected' finding is accepted",
    )
    write = sub.add_parser("write", help="phase 2: one branch, one file, one Draft MR")
    write.add_argument("--plan", type=Path, required=True)
    write.add_argument("--confirm", action="store_true")
    write.add_argument("--accept-ci-risk", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, deps: Deps | None = None) -> int:
    args = parse_args(argv)
    try:
        deps = deps or build_deps()
    except Exception as exc:
        print(f"configuration error: {type(exc).__name__}: {default_redactor.redact(str(exc))}")
        return EXIT_REFUSED
    if args.phase == "read":
        return run_read(deps, accept_unprotected=args.accept_unprotected)
    return run_write(deps, args.plan, confirm=args.confirm, accept_ci_risk=args.accept_ci_risk)


if __name__ == "__main__":
    sys.exit(main())
