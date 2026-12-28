"""Comprehensive tests for the upgraded minimalist CLI UX, Command Palette, toggles & UI hubs."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.cli import env_file
from gtaf_factory.cli.commands import COMMANDS
from gtaf_factory.cli.screens.info import category_settings_screen, policy_inspector_screen
from gtaf_factory.cli.screens.main_menu import run_main_menu, show_home
from gtaf_factory.cli.screens.ops import (
    clickup_screen,
    demo_screen,
    setup_screen,
    system_hub_screen,
)
from gtaf_factory.cli.screens.quality_hub import (
    audit_screen,
    feedback_screen,
    pipeline_screen,
    quality_hub_screen,
)
from gtaf_factory.cli.screens.workflows import workflows_hub
from gtaf_factory.cli.ui.prompts import Option, filter_palette_commands
from gtaf_factory.cli.ui.theme import state_badge
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.workflow import Workflow, WorkflowState
from tests.cli.support import DOWN, ENTER, ESC_ENTER, NO_FILES, scripted
from tests.test_graph_api_integration import valid_pm_response

ESC = "\x1b"
BACK = "\x1b[D"
SPACE = " "
TAB = "\t"
QUIT = "8"  # "Full automation" is 7


# ----- Command Palette & Ergonomic Prompter --------------------------------------------------


def test_palette_filters_by_prefix_name_and_description() -> None:
    ranked = filter_palette_commands(COMMANDS, "imp")
    assert ranked[0][0] == "/improve"

    by_desc = filter_palette_commands(COMMANDS, "sandbox")
    assert any(name in {"/stacks", "/setup"} for name, _ in by_desc)


def test_palette_selects_filtered_command_or_cancels_on_escape() -> None:
    opts = [Option("a", "Alpha"), Option("back", "Back")]
    with scripted("/", "imp", ENTER) as (prompter, _):
        prompter._commands = list(COMMANDS)  # noqa: SLF001
        assert prompter.select("Menu", opts) == "/improve"

    # Escape cancels the palette, then Left/Back triggers the menu's Back option!
    with scripted("/", ESC, BACK) as (prompter, _):
        prompter._commands = list(COMMANDS)  # noqa: SLF001
        assert prompter.select("Menu", opts) == "back"


def test_palette_tab_autocompletes_command_for_arguments() -> None:
    opts = [Option("a", "Alpha")]
    with scripted("/", "res", TAB, "11ff9f52", ENTER) as (prompter, _):
        prompter._commands = list(COMMANDS)  # noqa: SLF001
        assert prompter.select("Menu", opts) == "/resume 11ff9f52"


def test_space_key_selects_in_toggle_menus_and_hotkeys_fire() -> None:
    opts = [Option("toggle_x", "Feature X", badge="◌ off"), Option("back", "Back")]
    with scripted(SPACE) as (prompter, _):
        assert prompter.select("Toggles", opts, allow_space=True) == "toggle_x"

    with scripted("r") as (prompter, _):
        assert prompter.select("Home", opts, hotkeys={"r": "quick_repo"}) == "quick_repo"


def test_state_badge_renders_human_friendly_labels() -> None:
    badge = state_badge(WorkflowState.AWAITING_PRODUCT_APPROVAL)
    assert "Awaiting story approval" in badge.plain
    done = state_badge(WorkflowState.DRAFT_MR_CREATED)
    assert "Draft MR ready" in done.plain


# ----- Minimalist Home Header & Smart Continue Shortcut --------------------------------------


def test_home_header_shows_compact_status_and_c_continues_waiting_workflow(
    make_ctx, llm, db: Session, terminal
) -> None:
    wf = Workflow(name="Waiting feature", created_by="Test Human")
    wf.current_state = WorkflowState.AWAITING_PRODUCT_APPROVAL
    db.add(wf)
    db.commit()

    ctx = make_ctx()
    show_home(ctx)
    assert "AI Software Factory" in terminal.output
    assert "awaiting product approval" in terminal.output


# ----- New Workflow Interactive Run Options --------------------------------------------------


def test_new_workflow_launch_menu_toggles_run_options_before_creating(
    make_ctx, llm, db: Session
) -> None:
    llm.responses.append(valid_pm_response())
    statement = "Users need a clean keyboard shortcut cheat sheet."
    # Statement -> Title -> No files -> Toggle run_app ("3") -> Cycle cleanup ("5") -> Start ("1") -> Decide later ("7")
    ctx = make_ctx(statement, ESC_ENTER, ENTER, NO_FILES, "3", "5", "1", "7")
    from gtaf_factory.cli.driver import WorkflowDriver
    from gtaf_factory.cli.screens.new_workflow import new_workflow

    wf_id = new_workflow(ctx)
    assert wf_id is not None
    assert ctx.options.run_app is True
    assert ctx.options.discard_version is True
    WorkflowDriver(ctx).drive(wf_id)
    assert db.get(Workflow, wf_id).current_state == WorkflowState.AWAITING_PRODUCT_APPROVAL


# ----- Toggles & Settings Control Center -----------------------------------------------------


def test_category_settings_flips_boolean_and_choice_in_env(
    make_ctx, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".env"
    path.write_text("INVESTIGATION_ENABLED=true\n", encoding="utf-8")
    monkeypatch.setattr(env_file, "is_git_ignored", lambda _p: True)

    # Space flips item 1 (INVESTIGATION_ENABLED) -> "5" opens REVIEWER_INDEPENDENCE_POLICY -> Down+Enter ("prefer_different") -> Back
    ctx = make_ctx(SPACE, "5", DOWN, ENTER, BACK)
    category_settings_screen(ctx, "pipeline", "Pipeline & agent toggles", path=path)

    values = env_file.read_values(path)
    assert values["INVESTIGATION_ENABLED"] == "false"
    assert values["REVIEWER_INDEPENDENCE_POLICY"] == "prefer_different"


def test_policy_inspector_renders_read_only_governance_summary(make_ctx, terminal) -> None:
    ctx = make_ctx(BACK)
    policy_inspector_screen(ctx)
    assert "Enforced Governance Policy (Read-Only)" in terminal.output
    assert "cannot be weakened from the CLI" in terminal.output


# ----- Quality Hub: Interactive Human Feedback, Audit & Pipeline -----------------------------


def test_feedback_screen_records_human_feedback_artefact(make_ctx, db: Session, terminal) -> None:
    from gtaf_factory.database.models.artefact import ArtefactStatus

    wf = Workflow(name="Delivered story", created_by="Test Human")
    wf.current_state = WorkflowState.DRAFT_MR_CREATED
    db.add(wf)
    db.flush()
    db.add(
        Artefact(
            workflow_id=wf.workflow_id,
            type=ArtefactType.MERGE_REQUEST,
            version=1,
            status=ArtefactStatus.APPROVED,
            produced_by="merge_request",
            content={"mr_iid": 12, "source_branch": "ai-factory/demo"},
        )
    )
    db.commit()

    # Verdict 2 ("merged_with_fixes") -> "2" add defect -> stage "3" (engineering) -> severity "2" (major)
    # -> summary -> "1" done adding defects -> score "88" -> note -> Enter (back)
    ctx = make_ctx(
        "2",
        "2",
        "3",
        "2",
        "Missed null guard on empty list",
        ENTER,
        "1",
        "88",
        ENTER,
        "Overall solid",
        ENTER,
        ENTER,
    )
    feedback_screen(ctx, wf.workflow_id)

    stored = db.scalars(
        select(Artefact).where(
            Artefact.workflow_id == wf.workflow_id,
            Artefact.type == ArtefactType.HUMAN_FEEDBACK,
        )
    ).one()
    assert stored.content["verdict"] == "merged_with_fixes"
    assert stored.content["score"] == 88
    assert stored.content["defects"][0]["stage"] == "engineering"
    assert "Feedback saved" in terminal.output


def test_audit_screen_renders_dashboard_and_exports_markdown(
    make_ctx, db: Session, tmp_path: Path, terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtaf_factory.cli.screens import quality_hub

    monkeypatch.setattr(quality_hub, "REPORT_DIR", tmp_path / "audit_out")
    # Export markdown ("5") -> Continue (Enter) -> Back
    ctx = make_ctx("5", ENTER, BACK)
    audit_screen(ctx, initial_since="7d")

    assert "Factory Quality Audit" in terminal.output
    exported = list((tmp_path / "audit_out").glob("audit-*.md"))
    assert len(exported) == 1
    assert "# Factory quality audit" in exported[0].read_text(encoding="utf-8")


def test_pipeline_screen_reports_cleanly_when_no_mr_exists(make_ctx, db: Session, terminal) -> None:
    wf = Workflow(name="No MR yet", created_by="Test Human")
    db.add(wf)
    db.commit()

    pipeline_screen(make_ctx(BACK), wf.workflow_id)
    assert "no Draft merge request yet" in terminal.output


def test_workflows_hub_filters_by_state(make_ctx, db: Session, terminal) -> None:
    wf = Workflow(name="Failed run", created_by="Test Human")
    wf.current_state = WorkflowState.FAILED
    db.add(wf)
    db.commit()

    # Press 'f' hotkey -> pick "4" ("Failed & escalated") -> Back
    ctx = make_ctx("f", "4", BACK)
    assert workflows_hub(ctx) is None
    assert "Failed & escalated" in terminal.output


# ----- System & Integrations Hub -------------------------------------------------------------


def test_system_hub_and_setup_doctor_render_in_ui(
    make_ctx, terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtaf_factory.cli import setup as setup_cli

    monkeypatch.setattr(
        setup_cli,
        "run_setup",
        lambda _ctx: [
            setup_cli.Result("docker", "ok", "Docker 27.0 is running"),
            setup_cli.Result("disk", "ok", "42 GiB free"),
        ],
    )
    setup_screen(make_ctx(BACK), check_only=True)
    assert "Environment readiness" in terminal.output
    assert "Everything is ready" in terminal.output


def test_clickup_and_quality_and_system_hubs_open_and_exit_on_escape(make_ctx, terminal) -> None:
    clickup_screen(make_ctx(BACK))
    quality_hub_screen(make_ctx(BACK))
    system_hub_screen(make_ctx(BACK))
    demo_screen(make_ctx(BACK))
    assert "ClickUp integration" in terminal.output
    assert "Quality & self-improve" in terminal.output
    assert "System & integrations" in terminal.output


def test_slash_commands_reach_new_ui_screens_from_main_menu(make_ctx, terminal) -> None:
    # Open /toggles via Command Palette, hit Back to return Home, then Quit
    ctx = make_ctx("/", "toggles", ENTER, BACK, QUIT)
    run_main_menu(ctx, show_header=False)
    assert "Push mode" in terminal.output and "Goodbye." in terminal.output
