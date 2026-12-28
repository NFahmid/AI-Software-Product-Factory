"""How the UI checks are wired into the pipeline: CI results, feedback, the Engineer's task."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from gtaf_factory.agents.repo_profile.style import collect_style_facts
from gtaf_factory.factory_common.ui_check.vocab import build_vocab
from gtaf_factory.orchestrator.ui_check.service import (
    SELF_CHECK_DIR,
    install_self_check,
    self_check_installed,
    ui_check_for,
)
from gtaf_factory.schemas.ci_result import (
    UI_CHECK_NAME,
    CheckKind,
    CheckStatus,
    RunStatus,
    UiFinding,
)
from gtaf_factory.validation_engine.models import CheckResult, ValidationRunResult
from gtaf_factory.validation_engine.recording import _with_host_checks
from gtaf_factory.validation_engine.review import ui_feedback_lines
from tests.agents.engineer.context.test_render import render_input
from tests.ui_check.support import git, make_repo, write
from tests.ui_check.test_rules import NEW_404

NOW = datetime(2026, 10, 14, tzinfo=UTC)


def passed_run() -> ValidationRunResult:
    test = CheckResult(
        name="test",
        kind=CheckKind.TEST,
        command="node --test",
        required=True,
        timeout_seconds=60,
        status=CheckStatus.PASSED,
        exit_code=0,
        started_at=NOW,
        ended_at=NOW,
    )
    return ValidationRunResult(
        status=RunStatus.PASSED, checks=[test], started_at=NOW, ended_at=NOW, duration_seconds=0
    )


def test_a_blocking_ui_check_fails_ci_and_its_findings_are_kept(tmp_path: Path) -> None:
    root, base = make_repo(tmp_path / "repo")
    vocab = build_vocab(collect_style_facts(root).model_dump(), base=base)
    write(root, {"pages/404.jsx": NEW_404})
    git(root, "commit", "-qam", "change")
    host_check = ui_check_for(vocab, base_branch=None, base_candidates=[base])
    assert host_check is not None

    seen: list[str] = []
    run = _with_host_checks(passed_run(), root, [host_check], lambda c: seen.append(c.name))

    assert run.status is RunStatus.FAILED and seen == [UI_CHECK_NAME]
    ui = run.checks[-1]
    assert ui.required and ui.status is CheckStatus.FAILED and "UI-01 [BLOCKING]" in ui.stdout
    assert any(f["rule"] == "UI-01" and f["blocking"] for f in run.ui_findings)


def test_a_check_without_a_base_commit_is_skipped_not_failed(tmp_path: Path) -> None:
    root, _ = make_repo(tmp_path / "repo")
    vocab = build_vocab(collect_style_facts(root).model_dump(), base="0" * 40)
    host_check = ui_check_for(vocab, base_branch=None, base_candidates=[])
    assert host_check is not None

    run = _with_host_checks(passed_run(), root, [host_check], lambda c: None)

    assert run.status is RunStatus.PASSED
    assert run.checks[-1].status is CheckStatus.SKIPPED and not run.checks[-1].required


def test_each_blocking_finding_reaches_the_engineer_as_one_line_with_its_fix() -> None:
    findings = [
        UiFinding(
            rule="UI-01",
            blocking=True,
            path="pages/404.jsx",
            line=13,
            message="`text-blue-600` is not used anywhere in the project.",
            fix="use what the project uses: text-primary-6 (x4)",
        ),
        UiFinding(rule="UI-09", blocking=False, path="pages/404.jsx", line=2, message="m", fix="f"),
    ]
    lines = ui_feedback_lines(findings)

    assert lines[0] == (
        "ui-consistency UI-01 pages/404.jsx:13: `text-blue-600` is not used anywhere in the "
        "project. Fix: use what the project uses: text-primary-6 (x4)"
    )
    assert "1 advisory finding(s)" in lines[1] and "ui_check.py --all" in lines[1]
    assert all(len(line) <= 600 for line in lines)


def test_the_self_check_is_installed_outside_the_work_tree_and_runs(tmp_path: Path) -> None:
    root, base = make_repo(tmp_path / "repo")
    vocab = build_vocab(collect_style_facts(root).model_dump(), base=base)

    assert install_self_check(root, vocab, base_branch=None)
    assert self_check_installed(root)
    stored = json.loads((root / SELF_CHECK_DIR / "ui-vocab.json").read_text(encoding="utf-8"))
    assert stored["base"] == base

    write(root, {"pages/404.jsx": NEW_404})
    result = subprocess.run(
        [sys.executable, "-I", ".git/ai-factory/ui_check.py"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1 and "UI-01 [BLOCKING]" in result.stdout
    assert git(root, "status", "--short") == "M pages/404.jsx"


def test_the_engineer_task_starts_section_8_with_the_reference_files_and_asks_for_the_check() -> (
    None
):
    from gtaf_factory.agents.engineer.context.render import render_instructions
    from gtaf_factory.prompts.engineer import v7

    rendered = render_instructions(
        render_input(
            reference_files="#### pages/about.jsx (a page wrapped in Layout)\n--- begin ---",
            style_guide="## Rules\n- always",
            element_specs=True,
            ui_self_check=True,
        )
    )
    text = rendered.text

    assert rendered.template_version == "engineer-task-v13"
    assert v7.RULES_REFERENCES in text and v7.RULES_ELEMENT_SPECS in text
    assert v7.RULES_UI_CHECK in text and "python .git/ai-factory/ui_check.py" in text
    section8 = text.split(v7.UNTRUSTED_NOTICE, 1)[1]
    assert section8.index(v7.REFERENCE_FILES_HEADING) < section8.index(v7.STYLE_GUIDE_HEADING)

    plain = render_instructions(render_input()).text
    assert v7.RULES_UI_CHECK not in plain and v7.REFERENCE_FILES_HEADING not in plain
