"""The UI consistency gate on the host: the pinned profile + the design -> a CI check.

``gtaf_factory.factory_common.ui_check`` does the judging (standard library only, the same code the Engineer
runs in its sandbox). This module supplies what it judges with:

* ``vocab_for_workflow``: the project's measured look from the profile pinned to the workflow, and
  the design's ``ui_consistency`` section when the design has one. None when there is nothing to
  judge against (no profile, or a repository without UI files).
* ``ui_check_for``: a host check for ``run_and_record_validation``. In the CI checkout it finds the
  commit the branch started from, collects the change, runs the rules and returns a
  ``CheckResult`` named ``ui-consistency`` (required: a blocking violation fails CI and the change
  goes back to the Engineer with each violation and its fix) plus the findings, stored
  structured in the CI result.

A check that cannot run (no base commit in the checkout, git failing) is recorded as skipped, not
failed: it says nothing about the code, and the rest of CI still decides.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

import gtaf_factory.factory_common.ui_check as ui_check_package
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.factory_common.redaction import get_logger
from gtaf_factory.factory_common.ui_check.changes import collect_changes
from gtaf_factory.factory_common.ui_check.cli import LAUNCHER
from gtaf_factory.factory_common.ui_check.core import Violation, check, summary
from gtaf_factory.factory_common.ui_check.vocab import build_vocab
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.schemas.ci_result import UI_CHECK_NAME, CheckKind, CheckStatus, CiFailureCategory
from gtaf_factory.schemas.repo_profile import RepoProfileContent
from gtaf_factory.validation_engine.models import CheckResult

logger = get_logger(__name__)

UI_CHECK_COMMAND = "factory ui-check (host, profile-pinned)"
#: (CheckResult, findings) for one checkout, or None when nothing is checked.
HostCheck = Callable[[Path], tuple[CheckResult, list[dict[str, Any]]] | None]


def design_ui_section(db: Session, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    """The latest design's ``ui_consistency`` section, if it has one."""
    designs = [
        a
        for a in ArtefactService(db).get_for_workflow(workflow_id)
        if a.type is ArtefactType.DESIGN
    ]
    if not designs:
        return None
    latest = max(designs, key=lambda a: (a.version, a.created_at))
    section = latest.content.get("ui_consistency")
    return section if isinstance(section, dict) else None


def _mentions(text: str, path: str, names: Sequence[str]) -> bool:
    """Whether ``text`` names the component at ``path``: by path, or by name as a whole word."""
    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    pascal = "".join(p[:1].upper() + p[1:] for p in re.split(r"[-_]", stem))
    # Element labels ("page", "link") are ordinary words; only a component-like name counts.
    words = {pascal, *(n for n in names if re.fullmatch(r"[A-Z][A-Za-z0-9]+", n))}
    return path in text or any(re.search(rf"\b{re.escape(w)}\b", text) for w in words)


def objected_components(
    db: Session, workflow_id: uuid.UUID, design: Mapping[str, Any]
) -> list[str]:
    """The design's components that a review of this workflow objected to.

    A review is a blocking finding of the Reviewer or a person's comment on the merge request.
    Both rank above the design: when they object to a component the design asks for, rule UI-08
    must not send the change back for leaving it out.
    """
    names: dict[str, list[str]] = {}
    for spec in design.get("element_specs") or []:
        build = str(spec.get("build_with") or "")
        if "/" in build and not build.startswith("recipe:"):
            names.setdefault(build, []).append(str(spec.get("element") or ""))
    for comp in design.get("components_reused") or []:
        if comp.get("path"):
            names.setdefault(str(comp["path"]), []).append(str(comp.get("name") or ""))
    texts: list[str] = []
    for artefact in ArtefactService(db).get_for_workflow(workflow_id):
        if artefact.type is ArtefactType.REVIEW_REPORT:
            for issue in artefact.content.get("blocking_issues") or []:
                if isinstance(issue, Mapping):  # review/2; the older reports hold plain strings
                    texts += [str(issue.get(k) or "") for k in ("description", "suggested_fix")]
                else:
                    texts.append(str(issue))
        elif artefact.type is ArtefactType.MR_REVIEW_FEEDBACK:
            texts.append(json.dumps(artefact.content.get("threads") or [], ensure_ascii=False))
    text = "\n".join(texts)
    return sorted(path for path, known in names.items() if _mentions(text, path, known))


def vocab_for_workflow(db: Session, workflow_id: uuid.UUID) -> dict[str, Any] | None:
    """The checker's input for ``workflow_id``; None when there is nothing to check against."""
    workflow = db.get(Workflow, workflow_id)
    if workflow is None or workflow.repo_profile_id is None:
        return None
    row = db.get(RepoProfile, workflow.repo_profile_id)
    if row is None:
        return None
    content = RepoProfileContent.model_validate(row.content)
    style = content.facts.style
    if not style.ui_files_scanned:
        return None
    design = design_ui_section(db, workflow_id)
    if design is not None:
        design = {**design, "objected": objected_components(db, workflow_id, design)}
    return build_vocab(style.model_dump(), base=content.commit_sha, design=design)


def _git(repo: Path, *args: str) -> str | None:
    result = subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def resolve_base(
    repo: Path, candidates: Sequence[str | None], base_branch: str | None
) -> str | None:
    """The commit the branch started from: its merge base with the base branch, else the first
    candidate commit the checkout knows."""
    if base_branch:
        for ref in (f"origin/{base_branch}", base_branch):
            found = _git(repo, "merge-base", "HEAD", ref)
            if found:
                return found
    for candidate in candidates:
        if candidate and _git(repo, "cat-file", "-e", f"{candidate}^{{commit}}") is not None:
            return candidate
    return None


def findings_text(violations: Sequence[Violation]) -> str:
    lines = [v.as_line() for v in violations]
    return "\n".join([*lines, f"ui-consistency: {summary(violations)}"])


def run_ui_check(repo: Path, vocab: dict[str, Any], base: str) -> list[Violation]:
    """The rules applied to what ``HEAD`` changed since ``base`` in the checkout at ``repo``."""
    files = collect_changes(repo, base, include_worktree=False)
    return check(files, vocab)


def ui_check_for(
    vocab: dict[str, Any] | None,
    *,
    base_branch: str | None,
    base_candidates: Sequence[str | None] = (),
) -> HostCheck | None:
    """A host check for the CI step, or None when there is nothing to judge against."""
    if vocab is None:
        return None

    def host_check(repo: Path) -> tuple[CheckResult, list[dict[str, Any]]] | None:
        started = datetime.now(UTC)
        clock = time.monotonic()
        base = resolve_base(repo, [*base_candidates, vocab.get("base")], base_branch)
        if base is None:
            reason = "the checkout does not hold the commit the branch started from"
            return _skipped(started, clock, reason), []
        try:
            violations = run_ui_check(repo, {**vocab, "base": base}, base)
        except Exception as exc:  # noqa: BLE001 - a broken check must not fail CI on its own
            logger.exception("ui consistency check crashed")
            return _skipped(started, clock, f"the UI check could not run: {type(exc).__name__}"), []
        blocking = [v for v in violations if v.blocking]
        result = CheckResult(
            name=UI_CHECK_NAME,
            kind=CheckKind.LINT,
            command=UI_CHECK_COMMAND,
            required=True,
            timeout_seconds=60,
            status=CheckStatus.FAILED if blocking else CheckStatus.PASSED,
            exit_code=1 if blocking else 0,
            started_at=started,
            ended_at=datetime.now(UTC),
            duration_seconds=time.monotonic() - clock,
            stdout=findings_text(violations),
            failure_category=CiFailureCategory.LINT_FAILURE if blocking else None,
            failure_reason=(
                f"{len(blocking)} UI consistency violation(s): the change does not look like the "
                "rest of the project"
                if blocking
                else None
            ),
        )
        return result, [v.as_dict() for v in violations]

    return host_check


def _skipped(started: datetime, clock: float, reason: str) -> CheckResult:
    return CheckResult(
        name=UI_CHECK_NAME,
        kind=CheckKind.LINT,
        command=UI_CHECK_COMMAND,
        required=False,
        timeout_seconds=60,
        status=CheckStatus.SKIPPED,
        started_at=started,
        ended_at=datetime.now(UTC),
        duration_seconds=time.monotonic() - clock,
        failure_reason=f"skipped: {reason}",
    )


def engineering_base(run: Artefact) -> tuple[str | None, list[str | None]]:
    """``(base_branch, candidate base commits)`` recorded by an engineering run."""
    content = run.content
    repository = content.get("repository") or {}
    branch = content.get("base_branch") or (
        repository.get("base_branch") if isinstance(repository, dict) else None
    )
    candidates = [content.get("base_commit"), content.get("base_sha_before")]
    return (branch if isinstance(branch, str) else None), [
        c if isinstance(c, str) else None for c in candidates
    ]


#: Where the Engineer's self-check lives in its workspace: inside ``.git``, so outside the work
#: tree (never part of the change) and visible in the sandbox through the ``.git`` mount.
SELF_CHECK_DIR = Path(".git") / "ai-factory"
SELF_CHECK_COMMAND = "python .git/ai-factory/ui_check.py"


def install_self_check(repo: Path, vocab: dict[str, Any], base_branch: str | None) -> bool:
    """Copy the checker and the vocabulary into ``repo/.git/ai-factory``; False if not possible.

    The base commit is resolved here, in the clone, so the self-check compares the working tree
    with the commit the branch started from (on a correction iteration too).
    """
    base = resolve_base(repo, [vocab.get("base")], base_branch)
    if base is None:
        return False
    target = repo / SELF_CHECK_DIR
    shutil.rmtree(target, ignore_errors=True)
    lib = target / "lib" / "ui_check"
    lib.mkdir(parents=True)
    for source in Path(ui_check_package.__file__).parent.glob("*.py"):
        shutil.copyfile(source, lib / source.name)
    (target / "ui_check.py").write_text(LAUNCHER, encoding="utf-8")
    (target / "ui-vocab.json").write_text(
        json.dumps({**vocab, "base": base}, indent=1), encoding="utf-8"
    )
    return True


def self_check_installed(repo: Path) -> bool:
    return (repo / SELF_CHECK_DIR / "ui_check.py").is_file()


def host_checks_for_workflows(db: Session) -> Callable[[uuid.UUID, Artefact], list[HostCheck]]:
    """The CI step's ``host_checks_for``: the UI check for a workflow's engineering run."""

    def host_checks(workflow_id: uuid.UUID, run: Artefact) -> list[HostCheck]:
        base_branch, candidates = engineering_base(run)
        check = ui_check_for(
            vocab_for_workflow(db, workflow_id), base_branch=base_branch, base_candidates=candidates
        )
        return [check] if check is not None else []

    return host_checks


__all__ = [
    "SELF_CHECK_COMMAND",
    "SELF_CHECK_DIR",
    "UI_CHECK_NAME",
    "install_self_check",
    "self_check_installed",
    "host_checks_for_workflows",
    "HostCheck",
    "design_ui_section",
    "engineering_base",
    "findings_text",
    "objected_components",
    "resolve_base",
    "run_ui_check",
    "ui_check_for",
    "vocab_for_workflow",
]
