"""Factory GitLab Publisher: pushes ``improve/<slug>`` and opens a Draft MR on ``development``.

Reads ``FACTORY_REPO_GITLAB_TOKEN`` exclusively here, registers it with the redactor, pins the
target project ID, refuses pushes to protected or existing branches, enforces the house commit/MR
style (zero AI attribution), runs scoped ``pytest`` / ``ruff`` / ``mypy`` before pushing, and opens
ONLY a Draft MR.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import requests

from gtaf_factory.factory_common.network import wait_if_offline
from gtaf_factory.factory_common.redaction import default_redactor, scrub
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.orchestrator.self_improve.config import (
    FactoryRepoSettings,
    load_factory_repo_settings,
)
from gtaf_factory.orchestrator.self_improve.path_guard import assert_allowed_factory_paths

PROTECTED_BRANCHES = frozenset({"development", "develop", "production", "main", "master"})
BRANCH_PREFIX = "improve/"
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{2,55}$")
FORBIDDEN_ATTRIBUTION_RE = re.compile(
    r"\b(claude|anthropic|openai|gpt|llm|language model|ai[- ]generated|artificial intelligence|"
    r"coding agent|co-authored-by|generated with)\b",
    re.IGNORECASE,
)


class FactoryPublishError(RuntimeError):
    """Refusal or failure while verifying, committing, pushing, or opening a Factory Draft MR."""


class GitLabRestApi(Protocol):
    def get(self, path: str, **params: Any) -> Any: ...
    def post(self, path: str, body: dict[str, Any]) -> Any: ...


class RequestsGitLabRestApi:
    def __init__(self, base_url: str, token: str, *, timeout: float = 30.0) -> None:
        self._base = base_url.rstrip("/") + "/api/v4"
        self._token = token
        self._timeout = timeout

    def get(self, path: str, **params: Any) -> Any:
        while True:
            try:
                resp = requests.get(
                    self._base + path,
                    headers={"PRIVATE-TOKEN": self._token},
                    params=params,
                    timeout=self._timeout,
                )
                resp.raise_for_status()
                return resp.json()
            except requests.RequestException:
                if not wait_if_offline("Factory GitLab request"):
                    raise

    def post(self, path: str, body: dict[str, Any]) -> Any:
        while True:
            try:
                resp = requests.post(
                    self._base + path,
                    headers={"PRIVATE-TOKEN": self._token},
                    json=body,
                    timeout=self._timeout,
                )
                resp.raise_for_status()
                return resp.json()
            except requests.RequestException:
                if not wait_if_offline("Factory GitLab request"):
                    raise


@dataclass(frozen=True)
class PreparedPatch:
    branch_slug: str
    commit_title: str
    commit_message: str
    mr_title: str
    mr_description: str
    files: dict[str, str]
    verification_summary: str


@dataclass(frozen=True)
class PublishedImprovementMR:
    project_path: str
    target_branch: str
    source_branch: str
    commit_sha: str
    mr_iid: int
    mr_url: str
    changed_files: tuple[str, ...]
    verification_summary: str


def assert_no_ai_attribution(*texts: str) -> None:
    for text in texts:
        match = FORBIDDEN_ATTRIBUTION_RE.search(text)
        if match:
            raise FactoryPublishError(
                f"Forbidden attribution/model term {match.group(0)!r} found in commit/MR/patch text"
            )


def sanitize_attribution(text: str) -> str:
    """Replace accidental model/attribution words in generated prose before checking."""
    replacements = {
        r"(?im)^.*co-authored-by:.*$\n?": "",
        r"(?im)^.*generated with.*$\n?": "",
        r"\b(Claude|Anthropic|OpenAI|GPT-\d[\w.-]*)\b": "the model",
        r"\bLLM\b": "model",
        r"\blanguage model\b": "model",
        r"\bcoding agent\b": "engineer stage",
        r"\bAI[- ]generated\b": "automated",
        r"\bartificial intelligence\b": "automation",
    }
    cleaned = text
    for pattern, repl in replacements.items():
        cleaned = re.sub(pattern, repl, cleaned, flags=re.IGNORECASE)
    # Second pass in case "the model" matched anything: none of the words in `repl` match FORBIDDEN_ATTRIBUTION_RE
    return cleaned.strip()


def run_scoped_factory_checks(
    repo_clone: Path,
    changed_files: list[str],
    *,
    python_executable: str | None = None,
) -> tuple[bool, str]:
    """Run ruff format/check, mypy, and scoped pytest on the touched factory files."""
    py_exe = python_executable or sys.executable
    py_files = [f for f in changed_files if f.endswith(".py")]
    test_files = [f for f in py_files if f.startswith("tests/")]
    if not test_files:
        return False, "No unit test files (`tests/.../test_*.py`) were included in the patch."

    # Isolated env so unit tests CANNOT connect to the dev `gtaf_product_factory` database!
    # The patch (and its tests) were written by a model: they run with a scrubbed environment (no
    # model keys, no tokens) and a database URL that cannot connect anywhere.
    from gtaf_factory.orchestrator.self_improve.replay.prompt_text import scrubbed_env

    env = scrubbed_env(repo_clone)

    logs: list[str] = []

    # Auto-format ONLY our owned changed files first (matching CLAUDE.md rule: `ruff format` only files you own)
    subprocess.run(  # noqa: S603
        [py_exe, "-m", "ruff", "format", "--", *py_files],
        cwd=repo_clone,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    steps = [
        ("ruff check", [py_exe, "-m", "ruff", "check", "--", *py_files]),
        ("mypy", [py_exe, "-m", "mypy", "--follow-imports=silent", "--", *py_files]),
        (
            "pytest",
            [
                py_exe,
                "-m",
                "pytest",
                "-q",
                "--tb=short",
                "-p",
                "no:cacheprovider",
                "--",
                *test_files,
            ],
        ),
    ]
    for label, cmd in steps:
        proc = subprocess.run(  # noqa: S603
            cmd,
            cwd=repo_clone,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        logs.append(f"[{label}] exit={proc.returncode}\n{combined[-1500:]}")
        if proc.returncode != 0:
            return False, "\n\n".join(logs)

    return True, "\n\n".join(logs)


class FactoryRepoPublisher:
    """Clones the factory repo, runs patch builder + scoped checks, pushes branch, opens Draft MR."""

    def __init__(
        self,
        settings: FactoryRepoSettings | None = None,
        *,
        api: GitLabRestApi | None = None,
        git: GitRunner | None = None,
        scratch_root: Path | None = None,
        clone_url: str | None = None,
        python_executable: str | None = None,
    ) -> None:
        self._s = settings or load_factory_repo_settings()
        if self._s.token:
            default_redactor.register(self._s.factory_repo_gitlab_token)
        self._api = api or RequestsGitLabRestApi(self._s.factory_repo_gitlab_url, self._s.token)
        self._git = git or GitRunner(timeout_seconds=300)
        self._scratch_root = scratch_root
        self._clone_url = clone_url
        self._python = python_executable
        self._project_id: int | None = None

    def _pin_project(self) -> int:
        if self._project_id is not None:
            return self._project_id
        wanted = self._s.factory_repo_project.strip().strip("/").lower()
        project = self._api.get(f"/projects/{quote(wanted, safe='')}")
        actual = str(project.get("path_with_namespace") or "").lower()
        if actual != wanted or not isinstance(project.get("id"), int):
            raise FactoryPublishError(
                "GitLab returned a project that does not match FACTORY_REPO_PROJECT; aborting."
            )
        self._project_id = int(project["id"])
        return self._project_id

    def list_open_self_improve_mrs(self) -> list[dict[str, Any]]:
        """Return currently open ``improve/*`` merge requests targeting the factory target branch."""
        if self._s.problems():
            return []
        try:
            pid = self._pin_project()
            target = self._s.factory_repo_target_branch.strip()
            mrs = self._api.get(
                f"/projects/{pid}/merge_requests",
                state="opened",
                target_branch=target,
                per_page=20,
            )
            if not isinstance(mrs, list):
                return []
            return [
                m
                for m in mrs
                if isinstance(m, dict)
                and str(m.get("source_branch") or "").startswith(BRANCH_PREFIX)
            ]
        except Exception:  # noqa: BLE001
            return []

    @staticmethod
    def validate_branch_slug(slug: str) -> str:
        clean = slug.strip().lower()
        if not _SLUG_RE.fullmatch(clean):
            raise FactoryPublishError(
                f"Invalid branch slug {slug!r}; must match lowercase [a-z0-9-] (3..56 chars)."
            )
        assert_no_ai_attribution(clean)
        branch = BRANCH_PREFIX + clean
        if branch in PROTECTED_BRANCHES:
            raise FactoryPublishError(f"Refusing protected branch {branch!r}")
        return branch

    def clone_and_publish(
        self,
        build_patch_fn: Callable[[Path], PreparedPatch],
    ) -> PublishedImprovementMR:
        problems = self._s.problems()
        if problems:
            raise FactoryPublishError("; ".join(problems))
        pid = self._pin_project()
        target = self._s.factory_repo_target_branch.strip()
        if target in {"main", "master", "production"}:
            raise FactoryPublishError(
                f"Refusing to target {target!r} directly; FACTORY_REPO_TARGET_BRANCH must be 'development'."
            )

        root = Path(tempfile.mkdtemp(prefix="factory-self-improve-", dir=self._scratch_root))
        scratch = root / ".git-scratch"
        repo = root / "factory-clone"
        url = self._clone_url or (
            f"{self._s.factory_repo_gitlab_url.rstrip('/')}/{self._s.factory_repo_project}.git"
        )
        token = self._s.factory_repo_gitlab_token

        try:
            self._git.run(
                ["clone", "--depth", "1", "--single-branch", "--branch", target, url, str(repo)],
                cwd=root,
                scratch_dir=scratch,
                credential=token if self._clone_url is None else None,
            )

            prepared = build_patch_fn(repo)
            branch = self.validate_branch_slug(prepared.branch_slug)
            norm_files = assert_allowed_factory_paths(prepared.files.keys())

            assert_no_ai_attribution(
                prepared.commit_title,
                prepared.commit_message,
                prepared.mr_title,
                prepared.mr_description,
                *prepared.files.values(),
            )

            existing = self._git.run(
                ["ls-remote", "--heads", "origin", branch],
                cwd=repo,
                scratch_dir=scratch,
                credential=token if self._clone_url is None else None,
            ).stdout.strip()
            if existing:
                # Append short commit-ish suffix if a historical branch used the same slug
                head_short = self._git.run(
                    ["rev-parse", "--short", "HEAD"], cwd=repo, scratch_dir=scratch
                ).stdout.strip()
                branch = self.validate_branch_slug(f"{prepared.branch_slug[:45]}-{head_short}")
                existing2 = self._git.run(
                    ["ls-remote", "--heads", "origin", branch],
                    cwd=repo,
                    scratch_dir=scratch,
                    credential=token if self._clone_url is None else None,
                ).stdout.strip()
                if existing2:
                    raise FactoryPublishError(f"Remote branch {branch} already exists; aborting.")

            self._git.run(["switch", "-c", branch], cwd=repo, scratch_dir=scratch)

            # Re-write verified files cleanly (including any ruff format applied during build_patch_fn)
            for rel in norm_files:
                dest = repo / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(prepared.files[rel], encoding="utf-8", newline="\n")

            ok, check_summary = run_scoped_factory_checks(
                repo, norm_files, python_executable=self._python
            )
            if not ok:
                raise FactoryPublishError(
                    f"Scoped verification failed prior to commit:\n{check_summary}"
                )

            self._git.run(["add", "--", *norm_files], cwd=repo, scratch_dir=scratch)
            self._git.run(
                ["config", "--local", "user.name", self._s.factory_repo_git_author_name.strip()],
                cwd=repo,
                scratch_dir=scratch,
            )
            self._git.run(
                ["config", "--local", "user.email", self._s.factory_repo_git_author_email.strip()],
                cwd=repo,
                scratch_dir=scratch,
            )
            self._git.run(
                ["commit", "-m", prepared.commit_message],
                cwd=repo,
                scratch_dir=scratch,
            )
            commit_sha = self._git.run(
                ["rev-parse", "HEAD"], cwd=repo, scratch_dir=scratch
            ).stdout.strip()

            if self._pin_project() != pid:
                raise FactoryPublishError("Pinned project ID changed unexpectedly; aborting push.")

            self._git.run(
                ["push", "origin", branch],
                cwd=repo,
                scratch_dir=scratch,
                credential=token if self._clone_url is None else None,
            )

            mr_title = prepared.mr_title.strip()
            if not mr_title.lower().startswith("draft:"):
                mr_title = f"Draft: {mr_title}"

            mr = self._api.post(
                f"/projects/{pid}/merge_requests",
                {
                    "source_branch": branch,
                    "target_branch": target,
                    "title": mr_title,
                    "description": prepared.mr_description,
                    "remove_source_branch": False,
                },
            )
            return PublishedImprovementMR(
                project_path=self._s.factory_repo_project,
                target_branch=target,
                source_branch=branch,
                commit_sha=commit_sha,
                mr_iid=int(mr.get("iid") or 0),
                mr_url=str(mr.get("web_url") or ""),
                changed_files=tuple(norm_files),
                verification_summary=scrub(check_summary)[-2500:],
            )
        finally:
            shutil.rmtree(root, ignore_errors=True)
