"""The review viewer from the CLI: lazy start, opened once per workflow, never without a terminal,
reachable from the workflow screen, the Local copies menu and ``/viewer`` (P2-WU-6)."""

from __future__ import annotations

import io
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.cli.commands import COMMANDS, run_command
from gtaf_factory.cli.driver import WorkflowDriver
from gtaf_factory.cli.screens.local_copies import local_copies_screen
from gtaf_factory.cli.settings import CliOptions
from gtaf_factory.cli.ui.prompts import PlainPrompter
from gtaf_factory.cli.viewer import StoredDiffs, open_workflow_viewer, stop_viewer, viewer_server
from gtaf_factory.orchestrator.local_copies.diffs import DiffUnavailable
from tests.cli.support import ENTER
from tests.cli.test_local_copies_screen import (
    COPY_VERSIONS,
    OPEN_COPY,
    OPEN_VERSION,
    saved,
)
from tests.cli.test_local_copy_delivery import LIVE, make_service, stack_factory
from tests.local_copies.conftest import make_workflow
from tests.local_copies.support import Env
from tests.review_loop.support import make_loop_env, review_changes_required, review_passed


class FakeViewer:
    """The shape of ``ViewerServer`` the CLI uses."""

    def __init__(self, fail_on_start: Exception | None = None) -> None:
        self.started = 0
        self.stopped = 0
        self.fail_on_start = fail_on_start

    def start(self) -> str:
        if self.fail_on_start is not None:
            raise self.fail_on_start
        self.started += 1
        return "http://127.0.0.1:1"

    def stop(self) -> None:
        self.stopped += 1

    def url_for(self, workflow_id: uuid.UUID) -> str:
        return f"http://127.0.0.1:1/w/{workflow_id}?token=T"

    def compare_url(self, older: uuid.UUID, newer: uuid.UUID) -> str:
        return f"http://127.0.0.1:1/compare/{older}/{newer}?token=T"


class Opener:
    def __init__(self, works: bool = True) -> None:
        self.urls: list[str] = []
        self.works = works

    def __call__(self, url: str) -> bool:
        self.urls.append(url)
        return self.works


def viewer_kwargs(viewer: FakeViewer | None = None, opener: Opener | None = None) -> dict[str, Any]:
    fake = viewer or FakeViewer()
    return {"viewer_factory": lambda: fake, "open_url": opener or Opener()}


# ----- lazy start and stop --------------------------------------------------------------------


def test_the_viewer_starts_on_first_use_only_and_stops_on_exit(make_ctx) -> None:
    fake = FakeViewer()
    ctx = make_ctx(**viewer_kwargs(fake))
    assert fake.started == 0 and ctx.viewer is None
    assert viewer_server(ctx) is fake and viewer_server(ctx) is fake
    assert fake.started == 1
    stop_viewer(ctx)
    stop_viewer(ctx)
    assert fake.stopped == 1 and ctx.viewer is None


def test_a_viewer_that_cannot_start_is_one_line_not_a_crash(make_ctx, terminal) -> None:
    ctx = make_ctx(**viewer_kwargs(FakeViewer(fail_on_start=OSError("port in use"))))
    assert open_workflow_viewer(ctx, uuid.uuid4()) is None
    assert terminal.output.count("could not start") == 1 and "port in use" in terminal.output
    assert ctx.viewer is None


def test_a_session_without_a_viewer_says_so(make_ctx, terminal) -> None:
    ctx = make_ctx()
    assert open_workflow_viewer(ctx, uuid.uuid4()) is None
    assert "not available in this session" in terminal.output


def test_the_link_is_printed_and_the_browser_asked_to_open_it(make_ctx, terminal) -> None:
    opener = Opener()
    ctx = make_ctx(**viewer_kwargs(opener=opener))
    wf = uuid.uuid4()
    url = open_workflow_viewer(ctx, wf)
    assert url == f"http://127.0.0.1:1/w/{wf}?token=T" and opener.urls == [url]
    flat = "".join(terminal.output.split())
    assert "Reviewviewer" in flat and "token=T" in flat


def test_when_no_browser_opens_the_link_is_still_shown(make_ctx, terminal) -> None:
    ctx = make_ctx(**viewer_kwargs(opener=Opener(works=False)))
    open_workflow_viewer(ctx, uuid.uuid4())
    assert "Could not open a browser" in terminal.output


# ----- after the first iteration --------------------------------------------------------------


def delivery_ctx(make_ctx, loop, policy, db, tmp_path, *keys, plain: bool = False, **extra):  # type: ignore[no-untyped-def]
    service = make_service(db, loop, tmp_path / "copies")
    values: dict[str, Any] = {
        "options": LIVE,
        "delivery_factory": stack_factory(loop, policy),
        "local_copies": lambda: service,
        **extra,
    }
    if plain:
        values["prompter"] = PlainPrompter(io.StringIO("y\n" + "\n" * 5), io.StringIO())
        values["options"] = CliOptions(allow_push=True, plain=True)
    return make_ctx(*keys, **values)


def test_it_opens_once_per_workflow_even_after_two_iterations(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_changes_required(), review_passed()])
    fake, opener = FakeViewer(), Opener()
    ctx = delivery_ctx(
        make_ctx, loop, policy, db, tmp_path, "y", ENTER, **viewer_kwargs(fake, opener)
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert opener.urls == [f"http://127.0.0.1:1/w/{loop.workflow_id}?token=T"]
    assert "Local copy: iteration 2" in terminal.output  # the second iteration synced, no 2nd open
    assert fake.started == 1


def test_it_never_opens_a_browser_without_a_terminal(
    tmp_path: Path, db: Session, make_ctx, policy
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    fake, opener = FakeViewer(), Opener()
    ctx = delivery_ctx(
        make_ctx, loop, policy, db, tmp_path, plain=True, **viewer_kwargs(fake, opener)
    )
    assert not ctx.prompter.interactive

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert opener.urls == [] and fake.started == 0


def test_a_viewer_that_fails_to_start_does_not_stop_the_delivery(
    tmp_path: Path, db: Session, make_ctx, policy, terminal
) -> None:
    from gtaf_factory.database.models.workflow import WorkflowState
    from tests.cli.test_delivery import state_of

    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    ctx = delivery_ctx(
        make_ctx,
        loop,
        policy,
        db,
        tmp_path,
        "y",
        ENTER,
        **viewer_kwargs(FakeViewer(fail_on_start=RuntimeError("nope"))),
    )

    WorkflowDriver(ctx).drive(loop.workflow_id)

    assert "could not start" in terminal.output
    assert state_of(db, loop.workflow_id) is WorkflowState.REVIEW_PASSED


def test_without_local_copies_the_delivery_does_not_start_the_viewer(
    tmp_path: Path, db: Session, make_ctx, policy
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    fake = FakeViewer()
    ctx = make_ctx(
        "y",
        ENTER,
        options=LIVE,
        delivery_factory=stack_factory(loop, policy),
        **viewer_kwargs(fake),
    )
    WorkflowDriver(ctx).drive(loop.workflow_id)
    assert fake.started == 0


# ----- /viewer --------------------------------------------------------------------------------


def test_viewer_is_a_listed_command(make_ctx) -> None:
    assert "/viewer" in [name for name, _ in COMMANDS]


def test_viewer_without_an_argument_uses_the_current_workflow(
    make_ctx, terminal, db: Session
) -> None:
    wf = make_workflow(db)
    opener = Opener()
    ctx = make_ctx(**viewer_kwargs(opener=opener))
    run_command(ctx, "/viewer")
    assert opener.urls == [] and "Usage: /viewer" in terminal.output
    ctx.current_workflow = wf.workflow_id
    run_command(ctx, "/viewer")
    assert opener.urls == [f"http://127.0.0.1:1/w/{wf.workflow_id}?token=T"]


def test_viewer_with_an_id_prefix_opens_that_workflow(make_ctx, db: Session) -> None:
    wf = make_workflow(db)
    opener = Opener()
    ctx = make_ctx(**viewer_kwargs(opener=opener))
    run_command(ctx, f"/viewer {str(wf.workflow_id)[:8]}")
    assert opener.urls == [f"http://127.0.0.1:1/w/{wf.workflow_id}?token=T"]


def test_viewer_with_an_unknown_id_opens_nothing(make_ctx, terminal) -> None:
    opener = Opener()
    ctx = make_ctx(**viewer_kwargs(opener=opener))
    run_command(ctx, "/viewer zzzzzzzz")
    assert opener.urls == [] and "No single workflow matches" in terminal.output


# ----- the menus ------------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_a_version_can_open_the_viewer_from_the_local_copies_menu(
    env: Env, db: Session, make_ctx
) -> None:
    service, wf = saved(env, db)
    opener = Opener()
    # copy -> versions -> the version -> "Open the review viewer" (3rd entry) -> back out
    ctx = make_ctx(
        OPEN_COPY,
        COPY_VERSIONS,
        OPEN_VERSION,
        "2",
        "5",
        "2",
        "6",
        "3",
        local_copies=lambda: service,
        **viewer_kwargs(opener=opener),
    )
    local_copies_screen(ctx)
    assert opener.urls == [f"http://127.0.0.1:1/w/{wf.workflow_id}?token=T"]


def test_two_versions_of_a_copy_can_be_compared_from_the_menu(
    env: Env, db: Session, make_ctx
) -> None:
    service, first = saved(env, db)
    second = make_workflow(db)
    service.prepare(second.workflow_id, env.identity, env.gitlab)
    sha = env.push_commit("ai-factory/US-002-b", "b.txt")
    service.sync_iteration(
        second.workflow_id,
        env.run(1, sha, env.remote_sha("main"), branch="ai-factory/US-002-b", story_id="US-002"),
        env.gitlab,
    )
    service.close()
    service.decide_version(second.workflow_id, save=True, actor="a@b.c")
    versions = {v.workflow_id: v for v in service.list_versions(service.list_copies()[0].copy_id)}
    older = versions[first.workflow_id]
    newer = versions[second.workflow_id]
    opener = Opener()
    # list order is newest first: choose the version of `first` (the 2nd row), then Compare, then
    # the other version
    ctx = make_ctx(
        OPEN_COPY,
        COPY_VERSIONS,
        "2",
        "3",
        "1",
        "5",
        "3",
        "6",
        "3",
        local_copies=lambda: service,
        **viewer_kwargs(opener=opener),
    )
    local_copies_screen(ctx)
    # (both versions were made in one transaction, so which row is "newest" is a tie)
    (url,) = opener.urls
    assert url.startswith("http://127.0.0.1:1/compare/") and url.endswith("?token=T")
    ids = url.removeprefix("http://127.0.0.1:1/compare/").removesuffix("?token=T").split("/")
    assert sorted(ids) == sorted([str(older.version_id), str(newer.version_id)])


# ----- stored diffs for workflows without a copy ----------------------------------------------


def test_stored_diffs_answer_from_the_runs_file_list_and_say_when_text_is_missing(
    tmp_path: Path, db: Session, make_ctx
) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    loop.run_graph()
    ctx = make_ctx()  # no delivery stack: the diff text cannot be read from GitLab
    stored = StoredDiffs(ctx)
    result = stored.files(loop.workflow_id, 1)
    assert result is not None and result.source == "stored" and result.files
    assert stored.files(loop.workflow_id, 9) is None
    first = result.files[0].path
    with pytest.raises(DiffUnavailable):
        stored.patch(loop.workflow_id, 1, first)
    assert stored.patch(loop.workflow_id, 1, "not-a-changed-file.py") is None
