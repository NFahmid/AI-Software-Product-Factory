"""``python -m gtaf_factory.scripts.preflight``: check that a real end-to-end run can start, at no cost.

Prints PASS / FAIL (or SKIP for a check whose prerequisite failed) per check and exits 0 only when
nothing failed. It never prints a secret value (only ``set`` / ``missing``), makes no LLM call and
changes nothing: the GitLab calls are GETs, and the Docker calls start only throw-away containers
without a network.

Exit codes: 0 every check passed, 1 at least one check failed.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from gtaf_factory.factory_common.colour import badge, hint, paint

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
DEVELOPER = 30  # GitLab access level: Developer. Maintainer is 40, Owner 50.
# Branches that exist in the target repository and that the bot must never touch.
DEFAULT_EXISTING_BRANCHES = (
    "main",
    "dev",
    "hotfix/seo-page-loader",
    "feature/prebuild-api-token-setup",
)


#: What to do about a failed check: shown in blue under the failure.
HINTS = {
    "environment variables": "set or correct the variables named above in .env (see .env.example)",
    "repository configuration": (
        "set GITLAB_TARGET_PROJECT in .env and add the project to ENGINEERING_ALLOWED_PROJECTS"
    ),
    "database and migrations": (
        "start the database (docker compose up -d postgres), then run: alembic upgrade head"
    ),
    "docker daemon": "start Docker Desktop (or the docker service), then run the preflight again",
    "sandbox image": "build it: sandbox/build_image.sh (or docker build -t <image> sandbox/)",
    "opencode in sandbox image": "rebuild the sandbox image: sandbox/build_image.sh",
    "gitlab tokens": (
        "check GITLAB_READ_TOKEN, GITLAB_WRITE_TOKEN and GITLAB_MR_TOKEN in .env: all three must "
        "be valid tokens of the same bot user"
    ),
    "gitlab repository and bot role": (
        "give the bot the Developer role on the project (not Maintainer or Owner) and check the "
        "project path"
    ),
    "target branch and allowlist": (
        "set GITLAB_BASE_BRANCH to an existing branch, and check allowed_mr_targets in "
        "policies/security_policy.yaml"
    ),
    "bot branch prefix": (
        "keep the branch prefix in policies/security_policy.yaml as ai-factory/ and rename any "
        "branch that already uses it"
    ),
    "loop limit and budget": "pass --budget-usd <amount> (for example --budget-usd 5)",
}


@dataclass
class Result:
    name: str
    status: str
    detail: str
    #: A suggestion for a FAIL (blue), looked up by check name; empty otherwise.
    hint: str = ""


Check = Callable[[], tuple[str, str]]


def _fail(detail: str) -> tuple[str, str]:
    return FAIL, detail


def _ok(detail: str = "") -> tuple[str, str]:
    return PASS, detail


def _run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603


class Preflight:
    def __init__(
        self,
        *,
        repo: str | None,
        branch_prefix_expected: str,
        budget_usd: float | None,
        image: str | None,
    ) -> None:
        self.repo = repo
        self.branch_prefix_expected = branch_prefix_expected
        self.budget_usd = budget_usd
        self.image_override = image
        self.results: list[Result] = []
        self._gl_clients: object | None = None
        self._project_id: int | None = None

    # ----- plumbing ---------------------------------------------------------------------

    def run(self, name: str, check: Check, *, needs: tuple[str, ...] = ()) -> None:
        blocked = [r.name for r in self.results if r.name in needs and r.status != PASS]
        if blocked:
            self.results.append(
                Result(name, SKIP, f"blocked by failed check: {', '.join(blocked)}")
            )
            return
        try:
            status, detail = check()
        except Exception as exc:  # a broken environment must be a FAIL line, not a traceback
            status, detail = FAIL, f"{type(exc).__name__}: {_scrub(str(exc))}"
        self.results.append(
            Result(name, status, detail, HINTS.get(name, "") if status == FAIL else "")
        )

    # ----- checks -----------------------------------------------------------------------

    def check_env(self) -> tuple[str, str]:
        from gtaf_factory.orchestrator.config_check import check_configuration

        # The same check the API and the delivery driver run at startup (one place), reported
        # as set / missing per setting: a value is never printed.
        problems = check_configuration("delivery")
        errors = [p for p in problems if p.severity == "error"]
        warnings = [p for p in problems if p.severity == "warning"]
        notes = "; ".join(f"warning {p}" for p in warnings)
        if errors:
            return _fail("; ".join(str(p) for p in errors) + (f"; {notes}" if notes else ""))
        return _ok("configuration valid (api and delivery)" + (f"; {notes}" if notes else ""))

    def check_repo_config(self) -> tuple[str, str]:
        from gtaf_factory.integrations.gitlab.config import GitLabSettings
        from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings

        configured = GitLabSettings().gitlab_target_project.strip()
        allowed = EngineeringSettings().allowed_projects
        problems = []
        if self.repo and configured.casefold() != self.repo.casefold():
            problems.append(
                f"GITLAB_TARGET_PROJECT is {configured!r}, the run was asked for {self.repo!r}"
            )
        if configured.casefold() not in allowed:
            problems.append(
                f"{configured!r} is not on ENGINEERING_ALLOWED_PROJECTS {sorted(allowed)}"
            )
        return _fail("; ".join(problems)) if problems else _ok(f"target project {configured}")

    def check_database(self) -> tuple[str, str]:
        from alembic.config import Config
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory
        from sqlalchemy import create_engine, text

        from gtaf_factory.database.config import settings

        # Own engine: a short connect timeout, so a stopped database fails fast instead of hanging.
        engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            current = set(MigrationContext.configure(conn).get_current_heads())
        heads = set(
            ScriptDirectory.from_config(
                Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            ).get_heads()
        )
        if current != heads:
            return _fail(
                f"migrations not at head: database {sorted(current)}, code {sorted(heads)}"
            )
        return _ok(f"reachable, at head {sorted(heads)}")

    def check_docker(self) -> tuple[str, str]:
        if shutil.which("docker") is None:
            return _fail("docker executable not found on PATH")
        info = _run(["docker", "info", "--format", "{{.ServerVersion}}"], 30)
        if info.returncode != 0:
            return _fail("Docker daemon not reachable (is Docker Desktop running?)")
        return _ok(f"daemon {info.stdout.strip()}")

    def _image(self) -> str:
        from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings

        return self.image_override or EngineeringSettings().engineering_sandbox_image

    def check_image(self) -> tuple[str, str]:
        image = self._image()
        inspect = _run(["docker", "image", "inspect", "--format", "{{.Id}}", image], 30)
        if inspect.returncode != 0:
            return _fail(
                f"image {image} does not exist locally (build: docker build -t {image} sandbox/)"
            )
        return _ok(f"image {image} exists")

    def check_opencode(self) -> tuple[str, str]:
        image = self._image()
        out = _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--entrypoint",
                "opencode",
                image,
                "--version",
            ],
            120,
        )
        if out.returncode != 0:
            return _fail(f"opencode did not run in {image}: {_scrub(out.stderr.strip())[:200]}")
        node = _run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "none",
                "--entrypoint",
                "node",
                image,
                "--version",
            ],
            120,
        )
        if node.returncode != 0:
            return _fail(f"node is not available in {image} (needed for node --test)")
        return _ok(f"opencode {out.stdout.strip()}, node {node.stdout.strip()} in {image}")

    def _clients(self):  # type: ignore[no-untyped-def]
        """Read / write / MR API clients, built exactly as ``GitLabService`` builds them."""
        if self._gl_clients is None:
            from gtaf_factory.integrations.gitlab.api_client import GitLabApiClient, GitLabClients
            from gtaf_factory.integrations.gitlab.config import GitLabSettings
            from gtaf_factory.policy_engine import PolicyEngine

            gl, engine = GitLabSettings(), PolicyEngine.from_directory()
            gl.require_tokens()
            common = {
                "url": gl.gitlab_url,
                "timeout_seconds": engine.timeout_for("gitlab_api"),
                "retry_for": engine.retry_for,
            }
            self._gl_clients = GitLabClients(
                read=GitLabApiClient(token=gl.gitlab_read_token, role="read", **common),
                write=GitLabApiClient(token=gl.gitlab_write_token, role="write", **common),
                mr=GitLabApiClient(token=gl.gitlab_mr_token, role="mr", **common),
            )
        return self._gl_clients

    def check_gitlab_token(self) -> tuple[str, str]:
        from gtaf_factory.integrations.gitlab.config import GitLabSettings

        clients = self._clients()
        users = {
            role: getattr(clients, role).get_current_user() for role in ("read", "write", "mr")
        }
        names = {u.username for u in users.values()}
        bot = GitLabSettings().gitlab_bot_name
        detail = ", ".join(f"{role} token -> {u.username}" for role, u in users.items())
        if len(names) != 1:
            return _fail(f"the three tokens belong to different users: {detail}")
        return _ok(detail + f" (configured bot name: {bot})")

    def check_gitlab_repo_and_role(self) -> tuple[str, str]:
        from gtaf_factory.integrations.gitlab.config import GitLabSettings

        clients = self._clients()
        project = clients.read.get_project(GitLabSettings().require_target_project())
        self._project_id = project.id
        user = clients.write.get_current_user()
        access = clients.write.get_access_level(project.id, user.id)
        scopes = clients.write.get_token_scopes()
        detail = (
            f"read {project.path_with_namespace} (default branch {project.default_branch}); "
            f"bot {user.username} access level {access.level} via {access.source}; "
            f"write token scopes {scopes}"
        )
        if access.level != DEVELOPER:
            return _fail(
                detail + f" -- must be Developer ({DEVELOPER}), not Maintainer/Owner/other"
            )
        return _ok(detail)

    def check_target_branch(self) -> tuple[str, str]:
        from gtaf_factory.integrations.gitlab.config import GitLabSettings
        from gtaf_factory.integrations.gitlab.errors import (
            GitLabIntegrationError,
            RepositoryNotFoundError,
        )
        from gtaf_factory.policy_engine import PolicyEngine

        engine = PolicyEngine.from_directory()
        base = GitLabSettings().base_branch_override or ""
        clients = self._clients()
        problems = []
        # The MR goes to the preferred target when the repository has it, else to the base branch.
        preferred = engine.preferred_mr_target
        target = base
        if preferred and preferred != base:
            try:
                clients.read.get_branch(self._project_id, preferred)
                target = preferred
            except RepositoryNotFoundError:  # a missing branch means: fall back to the base
                target = base
        try:
            clients.read.get_branch(self._project_id, base)
        except GitLabIntegrationError as exc:
            problems.append(f"base branch {base!r} could not be read: {exc.category.value}")
        if target not in engine.allowed_mr_targets and not (
            target == base and engine.repository_base_is_mr_target
        ):
            problems.append(
                f"MR target {target!r} not in allowed_mr_targets {engine.allowed_mr_targets}"
            )
        detail = (
            f"base branch {base} (GITLAB_BASE_BRANCH), preferred MR target {preferred}, "
            f"Draft MR would target {target}; allowed {list(engine.allowed_mr_targets)}"
            + (" plus the base branch" if engine.repository_base_is_mr_target else "")
        )
        return _fail("; ".join(problems) + " | " + detail) if problems else _ok(detail)

    def check_branch_prefix(self) -> tuple[str, str]:
        from gtaf_factory.integrations.gitlab.errors import RepositoryNotFoundError
        from gtaf_factory.policy_engine import PolicyEngine

        engine = PolicyEngine.from_directory()
        prefix = engine.branch_prefix
        problems = []
        if prefix != self.branch_prefix_expected:
            problems.append(
                f"policy prefix is {prefix!r}, expected {self.branch_prefix_expected!r}"
            )
        env_prefix = _env_value("GITLAB_BRANCH_PREFIX")
        if env_prefix and env_prefix != prefix:
            problems.append(f"GITLAB_BRANCH_PREFIX={env_prefix!r} disagrees with the policy prefix")
        if engine.is_protected_branch(prefix.rstrip("/")) or any(
            engine.is_protected_branch(b) and b.startswith(prefix)
            for b in DEFAULT_EXISTING_BRANCHES
        ):
            problems.append("the prefix collides with a protected branch")
        clients = self._clients()
        existing = []
        for name in (*DEFAULT_EXISTING_BRANCHES, prefix.rstrip("/")):
            try:
                clients.read.get_branch(self._project_id, name)
                existing.append(name)
            except RepositoryNotFoundError:  # not found is the expected answer for the prefix
                pass
        if prefix.rstrip("/") in existing:
            problems.append(
                f"a branch named {prefix.rstrip('/')!r} exists: git cannot hold it and {prefix}..."
            )
        clashing = [b for b in DEFAULT_EXISTING_BRANCHES if b.startswith(prefix)]
        if clashing:
            problems.append(f"existing branches already use the prefix: {clashing}")
        detail = (
            f"prefix {prefix!r}, branch pattern {engine.security.branches.name_pattern}; "
            f"existing: {existing}"
        )
        return _fail("; ".join(problems) + " | " + detail) if problems else _ok(detail)

    def check_limits(self) -> tuple[str, str]:
        from gtaf_factory.policy_engine import PolicyEngine

        engine = PolicyEngine.from_directory()
        loop = engine.review_loop()
        problems = []
        if loop.max_engineering_iterations < 1:
            problems.append("review_loop.max_engineering_iterations is not configured")
        if self.budget_usd is None or self.budget_usd <= 0:
            problems.append(
                "no cost budget: pass --budget-usd (the platform has no budget setting; "
                "scripts/run_e2e.py enforces this one by stopping the run when it is exceeded)"
            )
        detail = (
            f"correction loop max_engineering_iterations={loop.max_engineering_iterations} "
            f"(max_granted_iterations={loop.max_granted_iterations}, "
            f"on_exhaustion={loop.on_exhaustion}); "
            f"budget {self.budget_usd} USD"
        )
        stale = _env_value("MAX_CORRECTION_ITERATIONS")
        if stale:
            detail += f"; note: MAX_CORRECTION_ITERATIONS={stale} in .env is obsolete and ignored"
        return _fail("; ".join(problems) + " | " + detail) if problems else _ok(detail)


def _env_value(name: str) -> str | None:
    """A variable from the environment or ``.env`` (presence and non-secret comparisons only)."""
    import os

    if os.environ.get(name):
        return os.environ[name]
    env = Path(".env")
    if env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() == name and value.strip():
                return value.strip().strip("'\"")
    return None


def _scrub(text: str) -> str:
    from gtaf_factory.factory_common.redaction import default_redactor

    return default_redactor.redact(text)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gtaf_factory.scripts.preflight", description=__doc__
    )
    parser.add_argument(
        "--repo", help="GitLab project path the run is meant for (must equal GITLAB_TARGET_PROJECT)"
    )
    parser.add_argument("--branch-prefix", default="ai-factory/", help="expected bot branch prefix")
    parser.add_argument(
        "--budget-usd", type=float, help="cost budget of the run, enforced by scripts/run_e2e.py"
    )
    parser.add_argument("--image", help="sandbox image (default: ENGINEERING_SANDBOX_IMAGE)")
    args = parser.parse_args(argv)

    pf = Preflight(
        repo=args.repo,
        branch_prefix_expected=args.branch_prefix,
        budget_usd=args.budget_usd,
        image=args.image,
    )
    pf.run("environment variables", pf.check_env)
    pf.run("repository configuration", pf.check_repo_config, needs=("environment variables",))
    pf.run("database and migrations", pf.check_database)
    pf.run("docker daemon", pf.check_docker)
    pf.run("sandbox image", pf.check_image, needs=("docker daemon",))
    pf.run("opencode in sandbox image", pf.check_opencode, needs=("sandbox image",))
    pf.run(
        "gitlab tokens",
        pf.check_gitlab_token,
        needs=("environment variables", "repository configuration"),
    )
    pf.run(
        "gitlab repository and bot role", pf.check_gitlab_repo_and_role, needs=("gitlab tokens",)
    )
    pf.run(
        "target branch and allowlist",
        pf.check_target_branch,
        needs=("gitlab repository and bot role",),
    )
    pf.run("bot branch prefix", pf.check_branch_prefix, needs=("gitlab repository and bot role",))
    pf.run("loop limit and budget", pf.check_limits)

    width = max(len(r.name) for r in pf.results)
    for r in pf.results:
        print(f"{badge(r.status)} {r.name.ljust(width)}  {r.detail}")
        if r.hint:
            print(hint(f"       fix: {r.hint}"))
    failed = [r for r in pf.results if r.status == FAIL]
    skipped = sum(r.status == SKIP for r in pf.results)
    passed = sum(r.status == PASS for r in pf.results)
    verdict = paint(f"Preflight {'FAILED' if failed else 'PASSED'}", "fail" if failed else "pass")
    print(
        f"\n{verdict}: {paint(f'{len(failed)} failed', 'fail' if failed else 'muted')}, "
        f"{paint(f'{skipped} skipped', 'skip' if skipped else 'muted')}, "
        f"{paint(f'{passed} passed', 'pass' if passed else 'muted')}"
    )
    return 1 if failed else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
