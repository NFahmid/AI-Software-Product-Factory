"""Startup self-check: proves the policy and the environment are safe before anything runs.

Offline checks always run. Online checks (GitLab and Docker) run only when asked
and only use read-only calls. Collaborators are duck-typed so this module never
imports the GitLab or sandbox packages.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from gtaf_factory.policy_engine.credentials import (
    evaluate_factory_environment,
    evaluate_sandbox_environment,
    sandbox_always_denied,
)
from gtaf_factory.policy_engine.engine import PolicyEngine
from gtaf_factory.policy_engine.errors import PolicyLoadError
from gtaf_factory.policy_engine.invariants import (
    ALLOWED_ACTIONS,
    ALWAYS_PROTECTED_BRANCHES,
    FORBIDDEN_ACTIONS,
    MIN_FORBIDDEN_FILE_PATTERNS,
    MIN_PRODUCTION_CREDENTIAL_PATTERNS,
    NON_RETRYABLE_CATEGORIES,
)
from gtaf_factory.policy_engine.loader import check_policy_directory, default_workspace_root

Status = Literal["ok", "warn", "fail"]
CANARY_SANDBOX_NAMES = (
    "GITLAB_WRITE_TOKEN",
    "FACTORY_REPO_GITLAB_TOKEN",
    "DATABASE_URL",
    "AWS_SECRET_ACCESS_KEY",
)
DANGEROUS_TOKEN_SCOPES = frozenset({"sudo", "admin_mode"})
IMAGE_LABEL = "ai-factory.sandbox.image"


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str


@dataclass
class SelfCheckReport:
    policy_hash: str
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.status != "fail" for c in self.checks)

    def add(self, name: str, status: Status, detail: str) -> None:
        self.checks.append(CheckResult(name, status, detail))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "policy_hash": self.policy_hash,
            "checks": [c.__dict__ for c in self.checks],
        }


class SelfCheckFailed(RuntimeError):
    def __init__(self, report: SelfCheckReport) -> None:
        self.report = report
        failed = [f"{c.name}: {c.detail}" for c in report.checks if c.status == "fail"]
        super().__init__("policy self-check failed: " + "; ".join(failed))


def _offline(
    engine: PolicyEngine,
    report: SelfCheckReport,
    env: Mapping[str, str],
    workspace_root: Path,
    known_categories: Mapping[str, bool] | None,
    legacy_settings: Mapping[str, int] | None,
) -> None:
    # invariants
    problems = []
    if not ALWAYS_PROTECTED_BRANCHES <= engine.effective_protected_branches:
        problems.append("main/master missing from protected branches")
    if not set(MIN_FORBIDDEN_FILE_PATTERNS) <= set(engine.forbidden_file_patterns()):
        problems.append("minimum forbidden file patterns missing")
    if not set(MIN_PRODUCTION_CREDENTIAL_PATTERNS) <= set(engine.effective_production_patterns()):
        problems.append("minimum production patterns missing")
    if FORBIDDEN_ACTIONS & ALLOWED_ACTIONS:
        problems.append("an action is both forbidden and allowed")
    report.add(
        "invariants",
        "fail" if problems else "ok",
        "; ".join(problems) or "main/master protected; minimum sets intact",
    )

    # factory environment (names only)
    findings = evaluate_factory_environment(env.keys(), engine.security.credentials)
    if findings:
        names = ", ".join(f.name for f in findings)
        report.add(
            "factory_environment",
            "fail",
            f"production credential names present: {names}. Unset them; there is no override.",
        )
    else:
        report.add("factory_environment", "ok", "no production credential names")

    # policy directory location / permissions
    try:
        check_policy_directory(engine.directory, workspace_root)
        report.add("policy_directory", "ok", f"{engine.directory} is outside the workspace root")
    except PolicyLoadError as exc:
        report.add("policy_directory", "fail", exc.message)

    # credential boundary table
    leaks = [
        f"{component}:{name}"
        for component in ("agents", "sandbox_container")
        for name in engine.credential_names_for(component)
        if name.startswith("GITLAB_") or sandbox_always_denied(name)
    ]
    report.add(
        "credential_boundaries",
        "fail" if leaks else "ok",
        f"forbidden credentials granted: {leaks}"
        if leaks
        else "agents and sandbox hold no GitLab/DB",
    )

    # sandbox env checker rejects canaries
    rejected = {
        f.name
        for f in evaluate_sandbox_environment(CANARY_SANDBOX_NAMES, engine.security.credentials)
    }
    missed = sorted(set(CANARY_SANDBOX_NAMES) - rejected)
    report.add(
        "sandbox_env_checker",
        "fail" if missed else "ok",
        f"canaries accepted: {missed}" if missed else "canary credential names rejected",
    )

    # retry consistency
    retry_problems = [c for c in NON_RETRYABLE_CATEGORIES if engine.retry_for(c).max_attempts != 1]
    for category, retryable in (known_categories or {}).items():
        attempts = engine.retry_for(category).max_attempts
        if not retryable and attempts != 1:
            retry_problems.append(f"{category} is non-retryable in code but retried by policy")
    report.add(
        "retry_consistency",
        "fail" if retry_problems else "ok",
        "; ".join(retry_problems) or "policy never retries non-retryable categories",
    )

    # legacy settings that still live outside the policy files
    expected = engine.schema_correction_attempts()
    drift = {k: v for k, v in (legacy_settings or {}).items() if v != expected}
    if drift:
        report.add(
            "legacy_settings",
            "warn",
            f"settings differ from schema_validation.max_correction_attempts={expected}: {drift}",
        )

    # the egress proxy reads its allowlist from the environment; it must not exceed the policy
    env_allow = {d.strip() for d in env.get("SANDBOX_EGRESS_ALLOWLIST", "").split(",") if d.strip()}
    extra = sorted(env_allow - set(engine.security.sandbox.network.egress_allowlist))
    if extra:
        report.add(
            "egress_allowlist",
            "warn",
            f"SANDBOX_EGRESS_ALLOWLIST allows domains not in the policy: {extra}",
        )


def _online(
    report: SelfCheckReport,
    gitlab_service: Any | None,
    docker_cli: Any | None,
    sandbox_image: str | None,
) -> None:
    if gitlab_service is not None:
        try:
            gitlab_service.verify_repository("selfcheck", force_refresh=True)
            report.add("gitlab_repository", "ok", "Developer access, base branch protected")
        except Exception as exc:  # noqa: BLE001 - any failure is a fail
            report.add("gitlab_repository", "fail", str(exc)[:300])
        try:
            scopes = gitlab_service.token_scopes("selfcheck")
            if hasattr(scopes, "model_dump"):  # the GitLab module's TokenScopes model
                scopes = scopes.model_dump()
            for role, granted in dict(scopes).items():
                if granted is None:
                    report.add(f"token_scopes_{role}", "warn", "scope endpoint unsupported")
                elif DANGEROUS_TOKEN_SCOPES & set(granted):
                    report.add(
                        f"token_scopes_{role}",
                        "fail",
                        f"token has {sorted(DANGEROUS_TOKEN_SCOPES & set(granted))} scope",
                    )
                else:
                    report.add(f"token_scopes_{role}", "ok", f"scopes: {sorted(granted)}")
        except Exception as exc:  # noqa: BLE001
            report.add("token_scopes", "warn", f"could not read token scopes: {str(exc)[:200]}")
    if docker_cli is not None:
        try:
            docker_cli.run(["info"])
            report.add("docker_daemon", "ok", "reachable")
            info = docker_cli.inspect_image(sandbox_image) if sandbox_image else None
            labels = ((info or {}).get("Config") or {}).get("Labels") or {}
            if info is None:
                report.add("sandbox_image", "fail", f"{sandbox_image} not found locally")
            elif labels.get(IMAGE_LABEL) != "true":
                report.add("sandbox_image", "fail", f"{sandbox_image} lacks {IMAGE_LABEL}=true")
            else:
                report.add("sandbox_image", "ok", f"{sandbox_image} present and labelled")
        except Exception as exc:  # noqa: BLE001
            report.add("docker_daemon", "fail", str(exc)[:300])


def run_selfcheck(
    engine: PolicyEngine,
    *,
    env: Mapping[str, str] | None = None,
    online: bool = False,
    gitlab_service: Any | None = None,
    docker_cli: Any | None = None,
    sandbox_image: str | None = None,
    workspace_root: Path | str | None = None,
    known_categories: Mapping[str, bool] | None = None,
    legacy_settings: Mapping[str, int] | None = None,
) -> SelfCheckReport:
    report = SelfCheckReport(policy_hash=engine.policy_hash)
    root = Path(workspace_root) if workspace_root is not None else default_workspace_root()
    _offline(
        engine,
        report,
        env if env is not None else os.environ,
        root,
        known_categories,
        legacy_settings,
    )
    if online:
        _online(report, gitlab_service, docker_cli, sandbox_image)
    engine.emit(
        "policy.selfcheck_passed" if report.ok else "policy.selfcheck_failed",
        None,
        online=online,
        checks={c.name: c.status for c in report.checks},
    )
    return report


def assert_selfcheck_ok(report: SelfCheckReport) -> None:
    if not report.ok:
        raise SelfCheckFailed(report)
