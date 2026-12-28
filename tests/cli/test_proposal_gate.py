"""The factory-improvement approval menu: only an explicit approval may start the patch."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from gtaf_factory.cli import self_improve_ui
from gtaf_factory.cli.control import QuitApp


class Scripted:
    """Answers menus from a list; records every menu shown."""

    interactive = True

    def __init__(self, picks: list[str], note: str = "") -> None:
        self.picks = list(picks)
        self.note = note
        self.menus: list[str] = []

    def select(self, title, options, *, default=0, footer=True):  # type: ignore[no-untyped-def]
        self.menus.append(title)
        return self.picks.pop(0)

    def text(self, message, *, default="", commands=True):  # type: ignore[no-untyped-def]
        assert commands is False
        return self.note


@pytest.fixture()
def patches(monkeypatch) -> list[dict]:
    """Every start of the patch-and-merge-request step; nothing real is called."""
    started: list[dict] = []

    def execute(_db, **kwargs):  # type: ignore[no-untyped-def]
        started.append(kwargs)
        published = SimpleNamespace(
            mr_url="https://example.test/mr/1", source_branch="b", target_branch="development"
        )
        return SimpleNamespace(published=published)

    monkeypatch.setattr(self_improve_ui, "execute_approved_improvement", execute)
    monkeypatch.setattr(self_improve_ui, "render_proposal_card", lambda *_a: None)
    monkeypatch.setattr(self_improve_ui, "findings_settled_by", lambda *_a: [])
    return started


def _gate(ctx, *, recommended: bool) -> str | None:  # type: ignore[no-untyped-def]
    diag = SimpleNamespace(
        proposal_artefact_id=uuid.uuid4(),
        finding_id=uuid.uuid4(),
        trigger=SimpleNamespace(should_propose_now=recommended, reason="batch not full"),
    )
    return self_improve_ui.interactive_proposal_gate(
        ctx, diag, workflow_id=uuid.uuid4(), repository_name="acme/zzzzq"
    )


@pytest.mark.parametrize("recommended", [True, False])
def test_a_typed_command_runs_and_the_menu_comes_back(
    make_ctx, terminal, patches, recommended
) -> None:
    prompter = Scripted(["/nope", "/help", "queue"])

    assert _gate(make_ctx(prompter=prompter), recommended=recommended) is None

    assert patches == []
    assert len(prompter.menus) == 3
    assert "Unknown command /nope" in terminal.output
    assert "Finding kept in queue" in terminal.output


def test_quit_at_the_menu_leaves_without_patching(make_ctx, patches) -> None:
    with pytest.raises(QuitApp):
        _gate(make_ctx(prompter=Scripted(["/quit"])), recommended=True)

    assert patches == []


@pytest.mark.parametrize("answer", ["queue", "", "back", "yes"])
def test_anything_but_an_approval_keeps_the_finding(make_ctx, patches, answer) -> None:
    assert _gate(make_ctx(prompter=Scripted([answer])), recommended=True) is None
    assert patches == []


@pytest.mark.parametrize(("answer", "note"), [("approve", ""), ("edit", "keep it small")])
def test_an_approval_starts_the_patch_once(make_ctx, patches, answer, note) -> None:
    url = _gate(make_ctx(prompter=Scripted(["/help", answer], note=note)), recommended=False)

    assert url == "https://example.test/mr/1"
    assert [p["extra_user_note"] for p in patches] == [note]
