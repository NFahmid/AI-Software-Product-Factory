"""Was an optional check already failing before the change? Run it once on the base commit.

An optional (advisory) check can fail for a reason the change did not cause: a ``next build`` that
prerenders pages from an API the sandbox cannot reach, a lint rule the repository already breaks.
Shown as a plain failure, the Reviewer reports it and the Engineer "fixes" it by rewriting code that
has nothing to do with the story. So, when an optional check fails, the same check runs once more on
the untouched base commit, in the same checkout:

* it fails there too -> ``fails_on_base=True``: already failing, not this change's doing;
* it passes there    -> ``fails_on_base=False``: this change broke it (worth knowing);
* it cannot be told  -> ``None`` (the base could not be checked out, its install failed, ...).

Results are cached per repository, base commit and check (command, directory, image, env), so the
extra run is paid once per base commit, not once per workflow or correction round. Required checks
are never re-run: they gate the workflow on their own result, whatever the base does.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.schemas.ci_result import CheckKind, CheckStatus
from gtaf_factory.validation_engine.config import CheckConfig, ValidationConfig
from gtaf_factory.validation_engine.models import CheckResult, ValidationRunResult

logger = get_logger("factory.validation.baseline")

#: Statuses that mean "the check did not pass" (a skip is not a verdict either way).
_NOT_PASSED = frozenset({CheckStatus.FAILED, CheckStatus.TIMED_OUT, CheckStatus.ERROR})
#: Files that decide what an install puts on disk: when the change touches one, the base commit
#: needs its own install before its checks can run.
MANIFEST_NAMES = frozenset(
    {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "requirements.txt",
        "pyproject.toml",
        "poetry.lock",
        "Pipfile",
        "Pipfile.lock",
        "setup.py",
        "setup.cfg",
        "go.mod",
        "go.sum",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
        "gradle.properties",
        "pubspec.yaml",
        "pubspec.lock",
        "Gemfile",
        "Gemfile.lock",
        "Cargo.toml",
        "Cargo.lock",
        "composer.json",
        "composer.lock",
    }
)
GIT_TIMEOUT_SECONDS = 120
CACHE_DIR_NAME = "ci-baselines"

#: Runs ``config``'s checks on the checkout at the given path (``run_validation`` with the caller's
#: runner, image and network already bound).
RunChecks = Callable[[Path, ValidationConfig], ValidationRunResult]


def default_cache_dir() -> Path:
    from gtaf_factory.factory_common.home import factory_home

    return factory_home() / CACHE_DIR_NAME


class BaselineCache:
    """One small JSON file per (repository, base commit, check): ``{"status": ..., ...}``."""

    def __init__(self, directory: Path | None = None) -> None:
        self._dir = directory or default_cache_dir()

    def key(self, repository: str, base_sha: str, check: CheckConfig, image: str | None) -> str:
        identity = {
            "repository": repository,
            "base": base_sha,
            "command": check.command,
            "dir": check.working_directory,
            "env": dict(sorted(check.env.items())),
            "network": check.network,
            "image": image or "",
        }
        return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:40]

    def get(self, key: str) -> CheckStatus | None:
        try:
            data = json.loads((self._dir / f"{key}.json").read_text(encoding="utf-8"))
            return CheckStatus(data["status"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def put(self, key: str, status: CheckStatus, *, check: str, base_sha: str) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            record = {
                "status": status.value,
                "check": check,
                "base_sha": base_sha,
                "checked_at": datetime.now(UTC).isoformat(),
            }
            (self._dir / f"{key}.json").write_text(json.dumps(record), encoding="utf-8")
        except OSError as exc:  # a cache that cannot be written only costs a re-run next time
            logger.warning("could not cache the base-branch result of %s: %s", check, exc)


def failed_optional(run: ValidationRunResult, config: ValidationConfig) -> list[CheckConfig]:
    """The configured optional checks that did not pass (host checks are not re-runnable)."""
    failed = {c.name for c in run.checks if not c.required and c.status in _NOT_PASSED}
    return [c for c in config.checks if c.name in failed and not c.required]


def annotate_with_base(
    run: ValidationRunResult,
    config: ValidationConfig,
    workspace: Path,
    *,
    repository: str,
    base_sha: str,
    run_checks: RunChecks,
    image: str | None = None,
    cache: BaselineCache | None = None,
) -> ValidationRunResult:
    """``run`` with ``fails_on_base`` set on each failed optional check (see the module doc).

    Never raises: anything that goes wrong leaves the checks unannotated (``None``), which reads as
    "not known" and changes nothing about the gate.
    """
    targets = failed_optional(run, config)
    if not targets or not base_sha:
        return run
    cache = cache or BaselineCache()
    keys = {c.name: cache.key(repository, base_sha, c, image) for c in targets}
    known: dict[str, CheckStatus | None] = {name: cache.get(key) for name, key in keys.items()}
    missing = [c for c in targets if known[c.name] is None]
    if missing:
        try:
            measured = _run_on_base(workspace, config, missing, base_sha, run_checks)
        except Exception as exc:  # noqa: BLE001 - a baseline is extra information, never a failure
            logger.warning("base-branch re-run of %s failed: %s", [c.name for c in missing], exc)
            measured = {}
        for check in missing:
            status = measured.get(check.name)
            known[check.name] = status
            if status is not None and status is not CheckStatus.SKIPPED:
                cache.put(keys[check.name], status, check=check.name, base_sha=base_sha)
    return run.model_copy(update={"checks": [_mark(c, known, base_sha) for c in run.checks]})


def _mark(check: CheckResult, known: dict[str, CheckStatus | None], base_sha: str) -> CheckResult:
    if check.name not in known:
        return check
    status = known[check.name]
    if status is None or status is CheckStatus.SKIPPED:
        return check
    return check.model_copy(
        update={"fails_on_base": status in _NOT_PASSED, "base_commit": base_sha}
    )


def _run_on_base(
    workspace: Path,
    config: ValidationConfig,
    checks: list[CheckConfig],
    base_sha: str,
    run_checks: RunChecks,
) -> dict[str, CheckStatus]:
    """Check out ``base_sha`` in place, run ``checks`` (after an install if needed), restore."""
    if not (workspace / ".git").exists():
        return {}
    head = _git(workspace, "rev-parse", "HEAD").strip()
    branch = _git(workspace, "rev-parse", "--abbrev-ref", "HEAD").strip()
    changed = _git(workspace, "diff", "--name-only", base_sha, head).splitlines()
    needs_install = any(Path(p).name in MANIFEST_NAMES for p in changed)
    installs = (
        [c for c in config.checks if c.resolved_kind is CheckKind.INSTALL] if needs_install else []
    )
    selected = installs + [c for c in checks if c not in installs]
    _git(workspace, "checkout", "--quiet", "--detach", base_sha)
    try:
        result = run_checks(workspace, config.model_copy(update={"checks": selected}))
    finally:
        _git(workspace, "checkout", "--quiet", "--force", branch if branch != "HEAD" else head)
    by_name = {c.name: c.status for c in result.checks}
    if any(by_name.get(c.name) is not CheckStatus.PASSED for c in installs):
        return {}  # the base could not even be installed: its other results say nothing
    return {c.name: by_name[c.name] for c in checks if c.name in by_name}


def _git(workspace: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(workspace), *args],
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
        check=True,
    )
    return done.stdout


def describe(fails_on_base: bool | None, base_commit: str | None) -> str:
    """The note a person, the Reviewer and the Engineer read next to a failed optional check."""
    short = (base_commit or "")[:8]
    if fails_on_base is True:
        return (
            f"already failing on the base branch ({short}) before this change: not caused by "
            "it; do not change code to work around it"
        )
    if fails_on_base is False:
        return f"passes on the base branch ({short}): this change made it fail"
    return ""


__all__ = [
    "BaselineCache",
    "MANIFEST_NAMES",
    "RunChecks",
    "annotate_with_base",
    "describe",
    "failed_optional",
]
