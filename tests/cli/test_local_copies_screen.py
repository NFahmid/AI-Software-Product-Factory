"""The Local copies screens: listing, copy and version actions, and every delete asking first."""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console
from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.cli.commands import COMMANDS, run_command
from gtaf_factory.cli.screens import local_copies as screen
from gtaf_factory.cli.screens.local_copies import local_copies_screen
from gtaf_factory.cli.screens.main_menu import main_options
from gtaf_factory.cli.ui.theme import make_console
from gtaf_factory.database.models import (
    LocalCopy,
    LocalCopyStatus,
    LocalCopyVersion,
    LocalVersionStatus,
)
from gtaf_factory.orchestrator.local_copies.layout import (
    CopyLayout,
    confined_rmtree,
    copy_folder_name,
)
from tests.cli.support import ENTER
from tests.cli.test_local_copy_end import make_version
from tests.local_copies.conftest import make_workflow
from tests.local_copies.support import BRANCH, Env

# Menu keys: number shortcuts select an entry at once.
OPEN_COPY = "1"
COPY_UPDATE, COPY_OPEN, COPY_VERSIONS, COPY_EDITS, COPY_DELETE, COPY_BACK = (
    "1",
    "2",
    "3",
    "4",
    "5",
    "6",
)
OPEN_VERSION = "1"
VER_CHECKOUT, VER_DELETE = "1", "2"
YES, NO = "y", "n"


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def layout_of(env: Env) -> CopyLayout:
    i = env.identity
    return CopyLayout(env.root, copy_folder_name(i.gitlab_url, i.project_path, i.base_branch))


def wide(terminal) -> Console:
    """A console wide enough that a table cell with a folder name does not wrap."""
    return make_console(file=terminal.buffer, width=220)


def flat(text: str) -> str:
    """The text without any whitespace: a path wrapped by the console still compares equal."""
    return "".join(text.split())


def record_confirms(ctx) -> list[str]:
    """Every question ``confirm`` is asked (the prompt itself is not in the console output)."""
    asked: list[str] = []
    real = ctx.prompter.confirm

    def confirm(message: str, *, default: bool = False) -> bool:
        asked.append(message)
        return real(message, default=default)

    ctx.prompter.confirm = confirm
    return asked


def saved(env: Env, db: Session):
    service, wf = make_version(env, db)
    service.decide_version(wf.workflow_id, save=True, actor="a@b.c")
    return service, wf


# ----- the list -------------------------------------------------------------------------------


def test_the_list_shows_every_copy_with_its_size_versions_and_state(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, _ = saved(env, db)
    ctx = make_ctx(ENTER, console=wide(terminal), local_copies=lambda: service)  # back

    local_copies_screen(ctx)

    shown = terminal.output
    assert "Home › Local copies" in shown
    assert env.identity.project_path in shown and "main" in shown
    assert layout_of(env).folder in shown
    assert "ready" in shown and "total" in shown


def test_without_copies_it_says_how_one_is_made(env: Env, db: Session, make_ctx, terminal) -> None:
    service = env.service(db)
    ctx = make_ctx(ENTER, local_copies=lambda: service)
    local_copies_screen(ctx)
    assert "No local copies yet" in terminal.output


def test_when_the_feature_is_off_the_reason_is_shown(make_ctx, terminal) -> None:
    ctx = make_ctx(ENTER, local_copy_off_reason="the folder is not in .gitignore")
    local_copies_screen(ctx)
    assert "Local copies are off: the folder is not in .gitignore" in terminal.output


def test_a_folder_removed_by_hand_is_shown_as_missing(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, _ = saved(env, db)
    confined_rmtree(layout_of(env).path, env.root)
    ctx = make_ctx(ENTER, local_copies=lambda: service)
    local_copies_screen(ctx)
    assert "missing" in terminal.output


def test_a_copy_in_use_shows_who_holds_it(env: Env, db: Session, make_ctx, terminal) -> None:
    service, _ = saved(env, db)
    holder = env.service(db)
    other = make_workflow(db)
    holder.prepare(other.workflow_id, env.identity, env.gitlab)
    ctx = make_ctx(ENTER, console=wide(terminal), local_copies=lambda: service)
    local_copies_screen(ctx)
    assert f"in use by workflow {str(other.workflow_id)[:8]}" in terminal.output
    holder.close()


# ----- the menu entry and the command ---------------------------------------------------------


def test_the_workspace_hub_surfaces_local_copies(make_ctx, terminal) -> None:
    from gtaf_factory.cli.screens.workspace_hub import workspace_hub_screen

    keys = [o.key for o in main_options(make_ctx())]
    assert "workspace" in keys
    ctx = make_ctx("\r", local_copies=lambda: None)  # type: ignore[arg-type,return-value]
    workspace_hub_screen(ctx)
    assert "Local copies" in terminal.output and "enabled" in terminal.output


def test_the_workspace_hub_shows_off_without_the_feature(make_ctx, terminal) -> None:
    from gtaf_factory.cli.screens.workspace_hub import workspace_hub_screen

    ctx = make_ctx("\r")
    workspace_hub_screen(ctx)
    assert "Local copies" in terminal.output and "off" in terminal.output


def test_the_entry_explains_why_when_the_folder_was_refused(make_ctx, terminal) -> None:
    from gtaf_factory.cli.screens.workspace_hub import workspace_hub_screen

    ctx = make_ctx("\r", local_copy_off_reason="unsafe")
    workspace_hub_screen(ctx)
    assert "unsafe" in terminal.output


def test_the_slash_command_lists_the_copies(env: Env, db: Session, make_ctx, terminal) -> None:
    service, _ = saved(env, db)
    ctx = make_ctx(console=wide(terminal), local_copies=lambda: service)
    run_command(ctx, "/copies")
    assert layout_of(env).folder in terminal.output
    assert "/copies" in [name for name, _ in COMMANDS]


# ----- copy actions ---------------------------------------------------------------------------


def test_update_moves_the_copy_to_the_base_head(env: Env, db: Session, make_ctx, terminal) -> None:
    service, _ = saved(env, db)
    moved = env.push_commit("main", "moved.txt")
    ctx = make_ctx(OPEN_COPY, COPY_UPDATE, COPY_BACK, "3", local_copies=lambda: service)
    local_copies_screen(ctx)
    assert f"Updated to {moved[:7]}" in terminal.output
    assert (layout_of(env).repo / "moved.txt").exists()


def test_update_is_refused_while_a_workflow_holds_the_copy(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, _ = saved(env, db)
    holder = env.service(db)
    holder.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    ctx = make_ctx(OPEN_COPY, COPY_UPDATE, COPY_BACK, "3", local_copies=lambda: service)
    local_copies_screen(ctx)
    assert "in use by workflow" in terminal.output and "Updated to" not in terminal.output
    holder.close()


def test_update_with_edits_changes_nothing_and_says_so(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, _ = saved(env, db)
    (layout_of(env).repo / "README.md").write_text("edited\n", encoding="utf-8")
    ctx = make_ctx(OPEN_COPY, COPY_UPDATE, COPY_BACK, "3", local_copies=lambda: service)
    local_copies_screen(ctx)
    assert "edited file" in terminal.output and "Nothing was changed" in terminal.output
    assert (layout_of(env).repo / "README.md").read_text(encoding="utf-8") == "edited\n"


def test_open_folder_uses_the_file_manager_or_prints_the_path(
    env: Env, db: Session, make_ctx, terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = saved(env, db)
    opened: list[Path] = []
    monkeypatch.setattr(screen, "open_folder", lambda path: opened.append(path) or True)
    ctx = make_ctx(OPEN_COPY, COPY_OPEN, COPY_BACK, "3", local_copies=lambda: service)
    local_copies_screen(ctx)
    assert opened == [layout_of(env).path]

    monkeypatch.setattr(screen, "open_folder", lambda path: False)
    ctx = make_ctx(
        OPEN_COPY, COPY_OPEN, COPY_BACK, "3", console=wide(terminal), local_copies=lambda: service
    )
    local_copies_screen(ctx)
    assert flat(f"The folder is {layout_of(env).path}") in flat(terminal.output)


def test_discard_my_edits_asks_first(env: Env, db: Session, make_ctx, terminal) -> None:
    service, _ = saved(env, db)
    readme = layout_of(env).repo / "README.md"
    readme.write_text("edited\n", encoding="utf-8")
    declined = make_ctx(
        OPEN_COPY, COPY_EDITS, NO, ENTER, COPY_BACK, "3", local_copies=lambda: service
    )
    local_copies_screen(declined)
    assert readme.read_text(encoding="utf-8") == "edited\n"
    accepted = make_ctx(
        OPEN_COPY, COPY_EDITS, YES, ENTER, COPY_BACK, "3", local_copies=lambda: service
    )
    local_copies_screen(accepted)
    assert readme.read_text(encoding="utf-8") == "hello\n"


# ----- delete asks first ----------------------------------------------------------------------


def test_deleting_a_copy_names_what_goes_and_a_no_changes_nothing(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, _ = saved(env, db)
    ctx = make_ctx(OPEN_COPY, COPY_DELETE, NO, ENTER, COPY_BACK, "3", local_copies=lambda: service)
    asked = record_confirms(ctx)
    local_copies_screen(ctx)
    (question,) = asked
    assert flat(layout_of(env).folder) in flat(question)
    assert "1 version(s) in it" in question and "not affected" in question
    assert layout_of(env).repo.exists()
    assert db.scalars(select(LocalCopy)).one().status is LocalCopyStatus.ACTIVE


def test_confirming_deletes_the_copy_and_goes_back_to_the_list(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, _ = saved(env, db)
    ctx = make_ctx(OPEN_COPY, COPY_DELETE, YES, ENTER, ENTER, local_copies=lambda: service)
    local_copies_screen(ctx)
    assert not layout_of(env).path.exists()
    assert db.scalars(select(LocalCopy)).one().status is LocalCopyStatus.DELETED
    assert "Deleted" in terminal.output and env.remote_has(BRANCH)


def test_deleting_a_busy_copy_is_refused(env: Env, db: Session, make_ctx, terminal) -> None:
    service, _ = saved(env, db)
    holder = env.service(db)
    holder.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)
    ctx = make_ctx(OPEN_COPY, COPY_DELETE, COPY_BACK, "3", local_copies=lambda: service)
    local_copies_screen(ctx)
    assert "cannot be deleted now" in terminal.output
    assert layout_of(env).repo.exists()
    holder.close()


# ----- versions -------------------------------------------------------------------------------


def go_to_version(*then: str) -> tuple[str, ...]:
    return (OPEN_COPY, COPY_VERSIONS, OPEN_VERSION, *then)


def test_a_version_shows_its_details(env: Env, db: Session, make_ctx, terminal) -> None:
    service, wf = saved(env, db)
    ctx = make_ctx(*go_to_version("4", "2", COPY_BACK, "3"), local_copies=lambda: service)
    local_copies_screen(ctx)
    shown = terminal.output
    assert "US-001" in shown and BRANCH in shown and str(wf.workflow_id) in shown
    assert "Iterations" in shown and "saved" in shown


def test_checking_out_a_version_switches_the_working_tree(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, wf = saved(env, db)
    env.push_commit("main", "moved.txt")
    service.prepare(make_workflow(db).workflow_id, env.identity, env.gitlab)  # base head
    service.close()
    repo = layout_of(env).repo
    assert not (repo / "one.txt").exists()
    ctx = make_ctx(
        *go_to_version(VER_CHECKOUT, "3", "2", COPY_BACK, "3"), local_copies=lambda: service
    )
    local_copies_screen(ctx)
    assert "Checked out US-001" in terminal.output
    assert (repo / "one.txt").exists()


def test_checking_out_with_edits_is_refused(env: Env, db: Session, make_ctx, terminal) -> None:
    service, _ = saved(env, db)
    (layout_of(env).repo / "README.md").write_text("edited\n", encoding="utf-8")
    ctx = make_ctx(
        *go_to_version(VER_CHECKOUT, "3", "2", COPY_BACK, "3"), local_copies=lambda: service
    )
    local_copies_screen(ctx)
    assert "Checked out" not in terminal.output and "Nothing was changed" in terminal.output


def test_deleting_a_version_asks_first(env: Env, db: Session, make_ctx, terminal) -> None:
    service, wf = saved(env, db)
    declined = make_ctx(
        *go_to_version(VER_DELETE, NO, ENTER, "3", "2", COPY_BACK, "3"),
        local_copies=lambda: service,
    )
    local_copies_screen(declined)
    assert db.scalars(select(LocalCopyVersion)).one().status is LocalVersionStatus.SAVED
    accepted = make_ctx(
        *go_to_version(VER_DELETE, YES, ENTER, ENTER, COPY_BACK, "3"),
        local_copies=lambda: service,
    )
    local_copies_screen(accepted)
    db.expire_all()
    assert db.scalars(select(LocalCopyVersion)).one().status is LocalVersionStatus.DELETED
    assert env.remote_has(BRANCH)


def test_the_draft_mr_link_opens_in_the_browser(
    env: Env, db: Session, make_ctx, terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, wf = saved(env, db)
    row = db.scalars(select(LocalCopyVersion)).one()
    row.mr_url = "https://gitlab.example.com/group/proj/-/merge_requests/7"
    db.flush()
    opened: list[str] = []
    monkeypatch.setattr(screen, "open_link", lambda url: opened.append(url) or True)
    ctx = make_ctx(*go_to_version("2", "3", "2", COPY_BACK, "3"), local_copies=lambda: service)
    local_copies_screen(ctx)
    assert opened == ["https://gitlab.example.com/group/proj/-/merge_requests/7"]


# ----- clean up -------------------------------------------------------------------------------


def test_clean_up_forgets_missing_copies_after_a_confirmation(
    env: Env, db: Session, make_ctx, terminal
) -> None:
    service, _ = saved(env, db)
    confined_rmtree(layout_of(env).path, env.root)
    ctx = make_ctx("2", YES, ENTER, ENTER, local_copies=lambda: service)  # Clean up
    local_copies_screen(ctx)
    assert "Forgot 1 missing copy" in terminal.output
    assert db.scalars(select(LocalCopy)).one().status is LocalCopyStatus.DELETED
