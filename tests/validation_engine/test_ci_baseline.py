"""Failed optional checks are re-run on the base commit: "already failing" vs "this change broke it".

Real git repositories in a temporary folder; the sandbox is replaced by a function that reports
which commit it ran on, so the tests prove the base was checked out and the branch restored.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gtaf_factory.schemas.ci_result import (
    CheckKind,
    CheckStatus,
    CiFailureCategory,
    CiResultArtefact,
    RunStatus,
)
from gtaf_factory.validation_engine.baseline import (
    BaselineCache,
    annotate_with_base,
    describe,
)
from gtaf_factory.validation_engine.config import ValidationConfig
from gtaf_factory.validation_engine.models import CheckResult, ValidationRunResult
from tests.validation_engine.support import make_config

CONFIG = make_config(
    "install: npm ci",
    "lint: npm run lint|, required: false",
    "test: npm test",
    "build: npm run build|, required: false",
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path, *, change_manifest: bool = False) -> tuple[Path, str]:
    """A repository whose ``feature`` branch (checked out) is one commit past ``main``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    (repo / "where.txt").write_text("base\n")
    (repo / "package.json").write_text("{}\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-qb", "feature")
    (repo / "where.txt").write_text("feature\n")
    if change_manifest:
        (repo / "package.json").write_text('{"dependencies": {"x": "1"}}\n')
    _git(repo, "commit", "-qam", "change")
    return repo, base


def _check(name: str, status: CheckStatus, *, required: bool) -> CheckResult:
    failed = status is not CheckStatus.PASSED
    return CheckResult(
        name=name,
        kind=CheckKind.BUILD if name == "build" else CheckKind.OTHER,
        command=f"npm run {name}",
        required=required,
        timeout_seconds=60,
        status=status,
        exit_code=1 if failed else 0,
        failure_category=CiFailureCategory.BUILD_FAILURE if failed else None,
        failure_reason="exit 1" if failed else None,
    )


def _run(*checks: CheckResult) -> ValidationRunResult:
    now = datetime.now(UTC)
    return ValidationRunResult(
        status=RunStatus.PASSED, checks=list(checks), started_at=now, ended_at=now,
        duration_seconds=0.0,
    )  # fmt: skip


class OnBase:
    """Stands in for the sandbox: each check's status on the commit it finds checked out."""

    def __init__(self, statuses: dict[str, CheckStatus]) -> None:
        self.statuses = statuses
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, path: Path, config: ValidationConfig) -> ValidationRunResult:
        where = (path / "where.txt").read_text().strip()
        self.calls.append((where, [c.name for c in config.checks]))
        return _run(
            *(
                _check(c.name, self.statuses.get(c.name, CheckStatus.PASSED), required=c.required)
                for c in config.checks
            )
        )


FEATURE_RUN = _run(
    _check("install", CheckStatus.PASSED, required=True),
    _check("lint", CheckStatus.PASSED, required=False),
    _check("test", CheckStatus.FAILED, required=True),
    _check("build", CheckStatus.FAILED, required=False),
)


def _annotate(repo: Path, base: str, on_base: OnBase, cache: BaselineCache, run=FEATURE_RUN):
    return annotate_with_base(
        run, CONFIG, repo, repository="team/app", base_sha=base, run_checks=on_base, cache=cache
    )


def _by_name(run: ValidationRunResult) -> dict[str, CheckResult]:
    return {c.name: c for c in run.checks}


def test_an_optional_check_that_also_fails_on_base_is_marked_already_failing(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)
    on_base = OnBase({"build": CheckStatus.FAILED})

    checks = _by_name(_annotate(repo, base, on_base, BaselineCache(tmp_path / "cache")))

    assert on_base.calls == [("base", ["build"])]  # only the failed optional check, on base
    assert checks["build"].fails_on_base is True and checks["build"].base_commit == base
    assert checks["build"].status is CheckStatus.FAILED  # the verdict itself never changes
    assert checks["test"].fails_on_base is None  # a required check is never re-run
    assert checks["lint"].fails_on_base is None
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "feature"  # restored
    assert (repo / "where.txt").read_text().strip() == "feature"


def test_an_optional_check_that_passes_on_base_was_broken_by_the_change(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)

    checks = _by_name(_annotate(repo, base, OnBase({}), BaselineCache(tmp_path / "cache")))

    assert checks["build"].fails_on_base is False
    assert "this change made it fail" in describe(False, base)


def test_the_base_result_is_cached_per_base_commit(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path)
    cache = BaselineCache(tmp_path / "cache")
    _annotate(repo, base, OnBase({"build": CheckStatus.FAILED}), cache)

    again = OnBase({})
    checks = _by_name(_annotate(repo, base, again, cache))

    assert again.calls == []  # answered from the cache: no second build
    assert checks["build"].fails_on_base is True


def test_a_changed_manifest_installs_the_base_first(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, change_manifest=True)
    on_base = OnBase({"build": CheckStatus.FAILED})

    checks = _by_name(_annotate(repo, base, on_base, BaselineCache(tmp_path / "cache")))

    assert on_base.calls == [("base", ["install", "build"])]
    assert checks["build"].fails_on_base is True


def test_a_base_that_cannot_be_installed_tells_nothing(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, change_manifest=True)
    on_base = OnBase({"install": CheckStatus.FAILED, "build": CheckStatus.FAILED})
    cache = BaselineCache(tmp_path / "cache")

    checks = _by_name(_annotate(repo, base, on_base, cache))

    assert checks["build"].fails_on_base is None
    assert list((tmp_path / "cache").glob("*.json")) == []  # an unknown is not cached


def test_nothing_runs_when_no_optional_check_failed_or_the_folder_is_not_a_repository(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)
    on_base = OnBase({})
    clean = _run(_check("build", CheckStatus.PASSED, required=False))
    assert _annotate(repo, base, on_base, BaselineCache(tmp_path / "c"), run=clean) == clean
    assert on_base.calls == []

    plain = tmp_path / "plain"
    plain.mkdir()
    checks = _by_name(_annotate(plain, base, on_base, BaselineCache(tmp_path / "c")))
    assert checks["build"].fails_on_base is None and on_base.calls == []


def test_a_crashing_base_run_leaves_the_result_unchanged_and_the_branch_restored(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)

    def broken(path: Path, config: ValidationConfig) -> ValidationRunResult:
        raise RuntimeError("docker went away")

    checks = _by_name(
        annotate_with_base(
            FEATURE_RUN, CONFIG, repo, repository="team/app", base_sha=base,
            run_checks=broken, cache=BaselineCache(tmp_path / "c"),
        )
    )  # fmt: skip

    assert checks["build"].fails_on_base is None
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "feature"


def test_the_stored_result_only_allows_the_mark_on_a_failed_optional_check() -> None:
    from gtaf_factory.schemas.ci_result import CheckOutcome

    base = {
        "name": "build", "kind": "build", "command": "npm run build", "required": False,
        "working_directory": ".", "timeout_seconds": 60, "status": "failed", "exit_code": 1,
        "duration_seconds": 1.0, "failure_category": "BUILD_FAILURE", "failure_reason": "x",
        "stdout": {"text": "", "redacted": False, "truncated": False, "omitted_chars": 0,
                   "original_chars": 0, "source_truncated": False},
        "fails_on_base": True, "base_commit": "a" * 40,
    }  # fmt: skip
    stderr = dict(base["stdout"])  # type: ignore[arg-type]
    assert CheckOutcome.model_validate({**base, "stderr": stderr}).fails_on_base is True
    with pytest.raises(ValueError, match="only for an optional check"):
        CheckOutcome.model_validate({**base, "stderr": stderr, "required": True})
    with pytest.raises(ValueError, match="go together"):
        CheckOutcome.model_validate({**base, "stderr": stderr, "base_commit": None})
    assert (
        "fails_on_base"
        in CiResultArtefact.model_json_schema()["$defs"]["CheckOutcome"]["properties"]
    )
