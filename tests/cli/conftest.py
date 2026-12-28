"""Fixtures for driving the real CLI screens against a scripted terminal.

Real: the prompt_toolkit prompter (on piped keystrokes), the Rich console (into a buffer), the
screens, the driver, the services, the policy engine and the database (one rolled-back transaction
per test). Fake: only the language model (``FakeLLMProvider``). No live LLM, GitLab or Docker.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from sqlalchemy.orm import Session

from gtaf_factory.cli.commands import COMMANDS
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.format import UNICODE_GLYPHS
from gtaf_factory.cli.identity import ActorResolution
from gtaf_factory.cli.settings import CliOptions
from gtaf_factory.cli.ui.prompts import PromptToolkitPrompter
from gtaf_factory.cli.ui.theme import make_console
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.policy_engine import PolicyEngine
from tests.failure_paths.conftest import db, sleeps  # noqa: F401
from tests.fakes.llm_provider import FakeLLMProvider

ACTOR = "Test Human"


class Terminal:
    """A scripted terminal: send keys, read what was printed."""

    def __init__(self) -> None:
        self.buffer = io.StringIO()

    @property
    def output(self) -> str:
        return self.buffer.getvalue()


@pytest.fixture(scope="session")
def policy() -> PolicyEngine:
    return PolicyEngine.from_directory()


@pytest.fixture()
def llm() -> FakeLLMProvider:
    # Streams in small pieces, like a real provider, so the live view is exercised.
    return FakeLLMProvider(responses=[], stream_chunk_size=40)


@pytest.fixture()
def terminal() -> Terminal:
    return Terminal()


@pytest.fixture(autouse=True)
def _no_background_mr_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """The menu's GitLab sync runs in a thread. The real app gives it a session of its own; here
    it would share the test's one, and SQLAlchemy sessions are not safe across threads."""
    monkeypatch.setattr(
        "gtaf_factory.cli.screens.mr_review.start_background_sync", lambda _ctx: None
    )


@pytest.fixture()
def make_ctx(
    db: Session,  # noqa: F811
    llm: FakeLLMProvider,
    policy: PolicyEngine,
    terminal: Terminal,
    tmp_path: Path,
) -> Iterator[Callable[..., CliContext]]:
    """Build a context whose keyboard is ``keys``; the pipe stays open until the test ends."""
    pipes = []

    @contextmanager
    def session() -> Iterator[Session]:
        # What closing a real session does: whatever a stage did not commit is dropped.
        try:
            yield db
        finally:
            db.rollback()

    def build(*keys: str, eof: bool = True, **overrides: object) -> CliContext:
        manager = create_pipe_input()
        pipe = manager.__enter__()
        pipes.append(manager)
        for key in keys:
            pipe.send_text(key)
        if eof:
            pipe.close()
        prompter = PromptToolkitPrompter(COMMANDS, input=pipe, output=DummyOutput())
        values: dict[str, object] = dict(
            options=CliOptions(),
            console=make_console(file=terminal.buffer, width=110),
            prompter=prompter,
            actor=ActorResolution(ACTOR, "test"),
            session=session,
            llm_factory=lambda: llm,
            reviewer_llm_factory=lambda: llm,
            policy_factory=lambda: policy,
            checkpointer=InMemorySaver(),
            db_check=lambda: True,
            config_check=lambda: [],
            glyphs=UNICODE_GLYPHS,
            config_dir=tmp_path,
            # The tests of the gates drive a person's decisions; the automatic environment setup
            # (ENVIRONMENT_AUTO_SETUP) has tests of its own that turn it on.
            settings=app_settings.model_copy(update={"environment_auto_setup": False}),
        )
        values.update(overrides)
        return CliContext(**values)  # type: ignore[arg-type]

    yield build
    for manager in pipes:
        manager.__exit__(None, None, None)
