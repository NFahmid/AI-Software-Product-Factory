"""Attaching files when a workflow is started: ``factory run --attach`` and the menu's questions.

Real prompter on scripted keys, real screens and a real database (one rolled-back transaction per
test).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from gtaf_factory.cli import app as app_module
from gtaf_factory.cli.screens.attachments import (
    ATTACHMENT_NOTICE,
    load_attachments,
    parse_attachment_spec,
)
from gtaf_factory.cli.screens.new_workflow import new_workflow, quick_workflow
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.workflow import Workflow
from gtaf_factory.database.models.workflow_attachment import AttachmentPurpose
from gtaf_factory.integrations.llm.exceptions import LLMProviderError
from gtaf_factory.orchestrator.attachments.intake import AttachmentError
from gtaf_factory.orchestrator.attachments.service import AttachmentService
from tests.cli.support import CTRL_C, DOWN, ENTER, ESC_ENTER
from tests.fakes.llm_provider import FakeLLMProvider
from tests.orchestrator.attachments.images import png

PROBLEM = "Readers need a search box above the list of books."
MOCKUP = "2"  # the purpose menu: 1 reference, 2 mockup, 3 bug


ACCEPT = ENTER  # the description menu: 1 accept (preselected), 2 edit, 3 cancel
EDIT, CANCEL_DESCRIPTION = "2", "3"
RETRY, WITHOUT, GIVE_UP = "1", "2", "3"  # the menu after a failed description


def said(summary: str) -> str:
    return json.dumps({"summary": summary})


@pytest.fixture
def vision() -> FakeLLMProvider:
    return FakeLLMProvider(
        responses=[said(f"Picture {n}.") for n in range(1, 10)], estimated_cost_usd=0.01
    )


@pytest.fixture
def seeing(make_ctx, vision) -> Callable[..., object]:
    """``make_ctx`` with a model that can read images."""

    def build(*keys: str, **overrides: object):
        return make_ctx(*keys, vision_llm_for=lambda app: vision, **overrides)

    return build


def notes_of(db: Session, workflow_id) -> list[tuple[str | None, bool]]:
    db.expire_all()
    rows = AttachmentService(db).list_for_workflow(workflow_id)
    return [(row.notes, row.notes_edited) for row in rows]


def runs_of(db: Session, workflow_id) -> list[AgentExecution]:
    db.expire_all()
    return list(
        db.scalars(
            select(AgentExecution)
            .where(AgentExecution.workflow_id == workflow_id)
            .order_by(AgentExecution.started_at)
        )
    )


def flat(text: str) -> str:
    return " ".join(text.replace("│", " ").split())


def image(folder: Path, name: str, body: bytes = b"body") -> Path:
    path = folder / name
    path.write_bytes(png(label=body))
    return path


def workflows(db: Session) -> int:
    db.expire_all()
    return len(db.scalars(select(Workflow)).all())


def files_of(db: Session, workflow_id) -> list[tuple[str, str]]:
    db.expire_all()
    rows = AttachmentService(db).list_for_workflow(workflow_id)
    return [(row.filename, row.purpose) for row in rows]


# ----- how a file is named ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "purpose", "path"),
    [
        ("shot.png", None, "shot.png"),
        ("mockup:shot.png", AttachmentPurpose.MOCKUP, "shot.png"),
        ("BUG: /tmp/a b.png", AttachmentPurpose.BUG, "/tmp/a b.png"),
        ("reference:notes.md", AttachmentPurpose.REFERENCE, "notes.md"),
        ("  '/tmp/a b.png' ", None, "/tmp/a b.png"),  # dragged into a Linux terminal
        ('"mockup:x.png"', AttachmentPurpose.MOCKUP, "x.png"),
        ("mockup:'/tmp/a b.png'", AttachmentPurpose.MOCKUP, "/tmp/a b.png"),
        ("C:\\shots\\a.png", None, "C:\\shots\\a.png"),  # a drive letter is not a purpose
        ("draft:a.png", None, "draft:a.png"),
    ],
)
def test_a_file_can_be_given_with_its_purpose(
    given: str, purpose: AttachmentPurpose | None, path: str
) -> None:
    assert parse_attachment_spec(given) == (purpose, Path(path))


def test_a_dragged_path_with_escaped_spaces_is_understood(tmp_path: Path) -> None:
    path = image(tmp_path, "Screen Shot.png")
    escaped = str(path).replace(" ", "\\ ")

    assert parse_attachment_spec(escaped)[1] == path


@pytest.mark.parametrize("given", ["", "   ", "mockup:", "''"])
def test_a_purpose_without_a_path_is_refused(given: str) -> None:
    with pytest.raises(AttachmentError, match="path"):
        parse_attachment_spec(given)


def test_files_without_a_purpose_are_reference_files(tmp_path: Path) -> None:
    loaded = load_attachments([str(image(tmp_path, "a.png"))])

    assert [a.purpose for a in loaded] == [AttachmentPurpose.REFERENCE]


# ----- factory run -----------------------------------------------------------------------


def test_run_stores_the_attached_files_with_the_workflow(seeing, db, terminal, tmp_path) -> None:
    shot, notes = image(tmp_path, "home.png"), tmp_path / "notes.md"
    notes.write_text("Match the title.", encoding="utf-8")

    workflow_id = quick_workflow(seeing(), PROBLEM, [f"mockup:{shot}", str(notes)])

    assert files_of(db, workflow_id) == [("home.png", "mockup"), ("notes.md", "reference")]
    out = flat(terminal.output)
    assert "home.png" in out and "mockup" in out and "with 2 files" in out
    assert flat(ATTACHMENT_NOTICE) in out


def test_run_without_files_says_nothing_about_them(make_ctx, db, terminal) -> None:
    workflow_id = quick_workflow(make_ctx(), PROBLEM)

    assert files_of(db, workflow_id) == []
    assert "ttach" not in terminal.output


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        (["missing.png"], "No such file"),
        (["{shot}"], "same content"),
        (["report.pdf"], "cannot be attached"),
    ],
)
def test_run_with_a_bad_file_creates_nothing(
    make_ctx, db, terminal, tmp_path, extra: list[str], reason: str
) -> None:
    shot = image(tmp_path, "home.png")
    (tmp_path / "report.pdf").write_bytes(b"%PDF")
    specs = [str(shot), *(str(tmp_path / e) if e != "{shot}" else str(shot) for e in extra)]
    before = workflows(db)

    assert quick_workflow(make_ctx(), PROBLEM, specs) is None

    assert reason in flat(terminal.output)
    assert workflows(db) == before


def test_run_says_when_secrets_were_masked(make_ctx, db, terminal, tmp_path) -> None:
    notes = tmp_path / "notes.txt"
    notes.write_text("token glpat-" + "a1B2c3D4e5F6g7H8", encoding="utf-8")

    assert quick_workflow(make_ctx(), PROBLEM, [str(notes)]) is not None

    assert "masked in notes.txt" in flat(terminal.output)


def test_the_attach_option_can_be_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    def start(options, problem, attach=()) -> int:
        seen.append((problem, list(attach)))
        return 0

    monkeypatch.setattr(app_module, "_start", start)
    runner = CliRunner()

    both = runner.invoke(app_module.app, ["run", "x", "--attach", "a.png", "--attach", "bug:b.png"])
    none = runner.invoke(app_module.app, ["run", "y"])

    assert (both.exit_code, none.exit_code) == (0, 0), both.output + none.output
    assert seen == [("x", ["a.png", "bug:b.png"]), ("y", [])]


# ----- the menu --------------------------------------------------------------------------


def typed(statement: str = PROBLEM) -> tuple[str, ...]:
    """Enter the statement and accept the proposed title."""
    return statement, ESC_ENTER, ENTER


def test_the_screen_asks_for_files_and_their_purpose(seeing, db, terminal, tmp_path) -> None:
    home, broken = image(tmp_path, "home.png"), image(tmp_path, "broken.png", b"other")
    ctx = seeing(
        *typed(),
        str(home),
        ENTER,
        MOCKUP,  # asked, because the path names no purpose
        f"bug:{broken}",
        ENTER,
        ENTER,  # no more files
        ENTER,  # create
        ACCEPT,
        ACCEPT,
    )

    workflow_id = new_workflow(ctx)

    assert files_of(db, workflow_id) == [("home.png", "mockup"), ("broken.png", "bug")]
    out = flat(terminal.output)
    assert "broken.png" in out and flat(ATTACHMENT_NOTICE) in out


def test_no_file_is_one_empty_answer(make_ctx, db) -> None:
    workflow_id = new_workflow(make_ctx(*typed(), ENTER, ENTER))

    assert files_of(db, workflow_id) == []


def test_a_bad_path_is_explained_and_asked_again(seeing, db, terminal, tmp_path) -> None:
    good = image(tmp_path, "a.png")
    ctx = seeing(
        *typed(),
        "/no/such/file.png",
        ENTER,
        f"mockup:{good}",
        ENTER,
        f"bug:{good}",  # the same content again
        ENTER,
        ENTER,
        ENTER,
        ACCEPT,
    )

    workflow_id = new_workflow(ctx)

    assert files_of(db, workflow_id) == [("a.png", "mockup")]
    out = flat(terminal.output)
    assert "No such file" in out and "same content" in out


def test_a_declined_workflow_keeps_the_files_until_they_are_cleared(
    seeing, vision, db, tmp_path
) -> None:
    shot = image(tmp_path, "a.png")
    # 6 on the launch menu edits instead of starting; resubmit the statement, accept the title
    again = ("6", ESC_ENTER, ENTER)
    kept = new_workflow(seeing(*typed(), f"bug:{shot}", ENTER, ENTER, *again, ENTER, ENTER, ACCEPT))
    cleared = new_workflow(
        seeing(*typed(), f"bug:{shot}", ENTER, ENTER, *again, "clear", ENTER, ENTER, ENTER)
    )

    assert len(vision.calls) == 1  # nothing is sent for a declined workflow
    assert files_of(db, kept) == [("a.png", "bug")]
    assert files_of(db, cleared) == []


def test_ctrl_c_at_the_file_question_creates_nothing(make_ctx, db) -> None:
    before = workflows(db)

    assert new_workflow(make_ctx(*typed(), CTRL_C)) is None
    assert workflows(db) == before


def test_the_screen_stops_asking_at_the_file_limit(
    seeing, db, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtaf_factory.database.config import settings

    monkeypatch.setattr(settings, "attachment_max_files", 1)
    shot = image(tmp_path, "a.png")

    # No empty answer is needed after the only file that fits: the next question is "create?".
    workflow_id = new_workflow(seeing(*typed(), f"mockup:{shot}", ENTER, ENTER, ACCEPT))

    assert files_of(db, workflow_id) == [("a.png", "mockup")]


# ----- descriptions: factory run ---------------------------------------------------------


def test_run_describes_each_image_and_records_the_cost(
    seeing, vision, db, terminal, tmp_path
) -> None:
    home, other = image(tmp_path, "home.png"), image(tmp_path, "b.png", b"2")
    notes = tmp_path / "notes.md"
    notes.write_text("Match the title.", encoding="utf-8")

    workflow_id = quick_workflow(seeing(), PROBLEM, [str(home), str(notes), str(other)])

    assert notes_of(db, workflow_id) == [
        ("Picture 1.", False),
        (None, False),  # text is read as it is
        ("Picture 2.", False),
    ]
    rows = AttachmentService(db).list_for_workflow(workflow_id)
    assert rows[0].notes_model == app_settings.visual_review_model
    runs = runs_of(db, workflow_id)
    assert [r.agent_type for r in runs] == ["attachment_describe"] * 2
    assert sum(r.estimated_cost for r in runs) == Decimal("0.02")
    out = flat(terminal.output)
    assert "Picture 1." in out and "Description cost: $0.0100" in out
    assert len(vision.calls) == 2


def test_run_creates_nothing_when_an_image_cannot_be_described(
    seeing, vision, db, terminal, tmp_path
) -> None:
    vision.responses[:] = [said("First."), LLMProviderError("the provider is down")]
    specs = [str(image(tmp_path, "a.png")), str(image(tmp_path, "b.png", b"2"))]
    before = workflows(db)

    assert quick_workflow(seeing(), PROBLEM, specs) is None

    assert workflows(db) == before
    out = flat(terminal.output)
    assert "Could not describe b.png" in out and "the provider is down" in out
    assert "Describing cost $0.0100, which is not in the cost report" in out


def test_run_without_a_model_for_images_says_so(make_ctx, db, terminal, tmp_path) -> None:
    before = workflows(db)

    assert quick_workflow(make_ctx(), PROBLEM, [str(image(tmp_path, "a.png"))]) is None

    assert "no model that can read images" in flat(terminal.output)
    assert workflows(db) == before


def test_run_with_only_text_files_needs_no_model(make_ctx, db, tmp_path) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("Match the title.", encoding="utf-8")

    workflow_id = quick_workflow(make_ctx(), PROBLEM, [str(notes)])

    assert notes_of(db, workflow_id) == [(None, False)] and runs_of(db, workflow_id) == []


# ----- descriptions: the menu ------------------------------------------------------------


def one_image(path: Path) -> tuple[str, ...]:
    """The keys up to the first description: statement, title, one mockup, create."""
    return (*typed(), f"mockup:{path}", ENTER, ENTER, ENTER)


def test_an_edited_description_is_what_gets_stored(seeing, db, tmp_path) -> None:
    keys = (*one_image(image(tmp_path, "a.png")), EDIT, " Corrected.", ESC_ENTER)

    workflow_id = new_workflow(seeing(*keys))

    assert notes_of(db, workflow_id) == [("Picture 1. Corrected.", True)]


def test_leaving_the_editor_unchanged_is_not_an_edit(seeing, db, tmp_path) -> None:
    workflow_id = new_workflow(seeing(*one_image(image(tmp_path, "a.png")), EDIT, ESC_ENTER))

    assert notes_of(db, workflow_id) == [("Picture 1.", False)]


def test_an_edit_over_the_limit_is_refused_and_can_be_shortened(
    seeing, db, terminal, tmp_path
) -> None:
    short = app_settings.model_copy(update={"attachment_max_notes_chars": 600})
    keys = (
        *one_image(image(tmp_path, "a.png")),
        EDIT,
        "y" * 700,
        ESC_ENTER,
        "\x7f" * 700,  # backspace
        ESC_ENTER,
    )

    workflow_id = new_workflow(seeing(*keys, settings=short))

    assert "the limit is 600" in flat(terminal.output)
    assert notes_of(db, workflow_id) == [("Picture 1.", False)]


@pytest.mark.parametrize("given_up", [CANCEL_DESCRIPTION, CTRL_C])
def test_giving_up_at_a_description_creates_nothing(
    seeing, db, terminal, tmp_path, given_up: str
) -> None:
    before = workflows(db)

    ctx = seeing(*one_image(image(tmp_path, "a.png")), given_up, ENTER)  # then "Back"

    assert new_workflow(ctx) is None

    assert workflows(db) == before
    assert "Nothing was created. Describing cost $0.0100" in flat(terminal.output)


def test_a_command_typed_at_the_description_decides_nothing(seeing, db, tmp_path) -> None:
    # "/help" at the menu; the menu returns and "down, Enter" chooses edit, left unchanged.
    keys = (*one_image(image(tmp_path, "a.png")), "/", "help", ENTER, DOWN, ENTER, ESC_ENTER)

    workflow_id = new_workflow(seeing(*keys))

    assert notes_of(db, workflow_id) == [("Picture 1.", False)]


def test_a_failed_description_can_be_tried_again(seeing, vision, db, tmp_path) -> None:
    vision.responses[:] = [LLMProviderError("busy"), said("Second time.")]
    keys = (*one_image(image(tmp_path, "a.png")), RETRY, ACCEPT)

    workflow_id = new_workflow(seeing(*keys))

    assert notes_of(db, workflow_id) == [("Second time.", False)]
    assert [str(r.status.value) for r in runs_of(db, workflow_id)] == ["FAILED", "SUCCEEDED"]


def test_the_workflow_can_go_on_without_a_description(seeing, vision, db, tmp_path) -> None:
    vision.responses[:] = [LLMProviderError("busy")]

    workflow_id = new_workflow(seeing(*one_image(image(tmp_path, "a.png")), WITHOUT))

    assert files_of(db, workflow_id) == [("a.png", "mockup")]
    assert notes_of(db, workflow_id) == [(None, False)]


def test_giving_up_after_a_failure_creates_nothing(seeing, vision, db, tmp_path) -> None:
    vision.responses[:] = [LLMProviderError("busy")]
    before = workflows(db)

    ctx = seeing(*one_image(image(tmp_path, "a.png")), GIVE_UP, ENTER)

    assert new_workflow(ctx) is None
    assert workflows(db) == before
