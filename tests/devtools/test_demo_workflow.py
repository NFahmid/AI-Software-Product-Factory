"""The demo workflow (development only): saved versions, single-agent re-runs, and that a re-run
changes nothing in the database.

Real services, policy engine, database and CLI driver; the models are fakes. Delete this directory
with ``devtools/`` before production.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import func, select
from typer.testing import CliRunner

from devtools.demo_workflow.render import diff_lines, render_body, render_header
from devtools.demo_workflow.rewind import savepoint_session
from devtools.demo_workflow.runner import DemoEnv, DemoError, capture_full_run, rerun, run_full
from devtools.demo_workflow.statement import DEMO_STATEMENT
from devtools.demo_workflow.store import DemoStore, DemoStoreError
from gtaf_factory.cli.app import app
from gtaf_factory.database.config import Settings
from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.artefact import Artefact, ArtefactType
from gtaf_factory.database.models.workflow import WorkflowState
from tests.cli.support import ENTER
from tests.review.support import ReviewWorld, changes_required_findings, dumps, findings
from tests.test_graph_api_integration import valid_design_response, valid_pm_response
from tests.validation_engine.support import set_state

APPROVE = "1"
FINGERPRINT = {"source_sha": "abc123", "git_head": "deadbee", "files": 1}


def fingerprint(prompt_version: str | None) -> dict:
    return {**FINGERPRINT, "prompt_version": prompt_version or ""}


@pytest.fixture()
def store(tmp_path: Path) -> DemoStore:
    return DemoStore(tmp_path / "demo")


def make_env(make_ctx, db, store, *keys: str, **overrides) -> DemoEnv:  # type: ignore[no-untyped-def]
    return DemoEnv(
        ctx=make_ctx(*keys),
        store=store,
        scope=lambda: savepoint_session(db.get_bind()),
        fingerprint=fingerprint,
        **overrides,
    )


def artefact_count(db, workflow_id, kind) -> int:  # type: ignore[no-untyped-def]
    db.expire_all()
    return db.scalar(
        select(func.count())
        .select_from(Artefact)
        .where(Artefact.workflow_id == workflow_id, Artefact.type == kind)
    )


def revised_design() -> str:
    content = json.loads(valid_design_response())
    content["feature_overview"] = "REVISED overview of the design."
    return json.dumps(content)


def pm_with_title(title: str) -> str:
    content = json.loads(valid_pm_response())
    content["user_story"]["title"] = title
    return json.dumps(content)


@pytest.fixture()
def demo(make_ctx, llm, db, store):  # type: ignore[no-untyped-def]
    """The full run done once: PM and Design saved as version 1 (delivery has no GitLab here)."""
    llm.responses.extend([valid_pm_response(), valid_design_response()])
    env = make_env(make_ctx, db, store, APPROVE, ENTER)
    result = run_full(env)
    return env, result


# ----- the store ---------------------------------------------------------------------------------


def test_versions_are_numbered_per_agent_and_remember_what_they_were_made_from(store) -> None:
    store.write_manifest({"workflow_id": "w"})
    pm1 = store.save("pm", {"opportunity": {}, "user_story": {}}, kind="full-run")
    design1 = store.save("design", {"a": 1}, kind="full-run")
    pm2 = store.save("pm", {"opportunity": {}, "user_story": {"t": 2}}, kind="rerun", note="n")
    design2 = store.save("design", {"a": 2}, kind="rerun")

    assert (pm1.version, pm2.version, design1.version, design2.version) == (1, 2, 1, 2)
    assert design1.inputs == {"pm": 1} and design2.inputs == {"pm": 2}
    assert store.latest("pm").note == "n"
    assert store.get("design", 1).content == {"a": 1}
    # design v1 was made from PM v1, and PM has moved on.
    assert store.stale_inputs(design1) == [("pm", 1, 2)]
    assert store.stale_inputs(design2) == []


def test_missing_output_and_unknown_agent_are_explained(store) -> None:
    with pytest.raises(DemoStoreError, match="no demo workflow"):
        store.manifest()
    store.write_manifest({"workflow_id": "w"})
    with pytest.raises(DemoStoreError, match="no saved output yet"):
        store.require_latest("pm")
    with pytest.raises(DemoStoreError, match="Unknown agent"):
        store.numbers("nope")


def test_reset_forgets_everything(store) -> None:
    store.write_manifest({"workflow_id": "w"})
    store.save("pm", {"opportunity": {}, "user_story": {}}, kind="full-run")
    assert store.reset() is True
    assert not store.exists() and store.reset() is False


def test_the_diff_names_what_changed() -> None:
    lines = diff_lines(
        {"a": [1, 2], "b": {"x": 1, "y": 2}, "gone": 1},
        {"a": [1, 2, 3], "b": {"x": 1, "y": 3}, "new": 1},
    )
    assert "~ a: 2 items -> 3 items" in lines
    assert "~ b.y: changed" in lines
    assert "- gone: removed" in lines and "+ new: added" in lines


# ----- the full run ------------------------------------------------------------------------------


def test_the_full_run_saves_version_one_of_every_agent_that_ran(demo, db) -> None:
    env, result = demo

    assert result.state == WorkflowState.READY_FOR_IMPLEMENTATION.value
    assert [v.agent for v in result.saved] == ["pm", "design"]
    assert result.missing == ["engineering", "review"]  # delivery needs GitLab; not here
    assert env.store.latest("pm").version == 1 and env.store.latest("design").inputs == {"pm": 1}
    manifest = env.store.manifest()
    assert manifest["statement"] == DEMO_STATEMENT
    assert set(manifest["lineages"]) == {"opportunity", "user_story", "design"}
    assert env.store.latest("design").code["prompt_version"].startswith("design-")


def test_continuing_saves_only_what_is_new(demo) -> None:
    env, _ = demo
    saved, missing, _state = capture_full_run(env, uuid_of(env))
    assert saved == [] and missing == ["engineering", "review"]  # nothing changed: no new versions


def uuid_of(env: DemoEnv):  # type: ignore[no-untyped-def]
    import uuid

    return uuid.UUID(env.store.manifest()["workflow_id"])


def test_a_second_full_run_is_refused_until_reset(demo, make_ctx, db, store) -> None:
    env, _ = demo
    with pytest.raises(DemoError, match="already exists"):
        run_full(make_env(make_ctx, db, store))


# ----- one agent at a time -----------------------------------------------------------------------


def test_rerunning_design_runs_only_design_and_changes_nothing_in_the_database(
    demo, llm, db
) -> None:
    env, _ = demo
    workflow_id = uuid_of(env)
    calls_before = len(llm.calls)
    llm.responses.append(revised_design())

    result = rerun(env, "design", note="tightened the overview")

    assert len(llm.calls) == calls_before + 1  # one model call: design only
    assert result.version.version == 2 and result.version.kind == "rerun"
    assert result.version.note == "tightened the overview"
    assert result.version.content["feature_overview"] == "REVISED overview of the design."
    assert result.previous.version == 1
    assert env.store.latest("pm").version == 1  # the agent before it was not run

    # The workflow is exactly what the full run left.
    db.expire_all()
    assert db.get(Workflow, workflow_id).current_state == WorkflowState.READY_FOR_IMPLEMENTATION
    assert artefact_count(db, workflow_id, ArtefactType.DESIGN) == 1
    assert (
        db.scalar(
            select(func.max(Artefact.version)).where(
                Artefact.workflow_id == workflow_id, Artefact.type == ArtefactType.DESIGN
            )
        )
        == 1
    )
    # ... and the saved output can be shown with what it came from and what changed.
    header = render_header(result.version, env.store, env.ctx.glyphs)
    assert header is not None
    assert render_body(result.version, env.store, env.ctx.glyphs) is not None


def test_a_later_agent_runs_on_the_earlier_agents_saved_newer_output(demo, llm, db) -> None:
    env, _ = demo
    workflow_id = uuid_of(env)
    llm.responses.append(pm_with_title("A brand new story title"))

    pm = rerun(env, "pm", note="new wording")
    assert pm.version.version == 2
    assert pm.version.content["user_story"]["title"] == "A brand new story title"
    assert artefact_count(db, workflow_id, ArtefactType.USER_STORY) == 1  # rolled back
    # Design v1 was made from the old story: it is reported as behind.
    assert env.store.stale_inputs(env.store.latest("design")) == [("pm", 1, 2)]

    llm.responses.append(valid_design_response())
    design = rerun(env, "design")

    prompt = "\n".join(m.content for m in llm.calls[-1])
    assert "A brand new story title" in prompt  # it was given PM v2, not the original story
    assert any("user story" in laid for laid in design.laid)
    assert design.version.inputs == {"pm": 2}
    assert env.store.stale_inputs(design.version) == []
    assert artefact_count(db, workflow_id, ArtefactType.USER_STORY) == 1


def test_a_failed_rerun_saves_nothing_and_does_not_fail_the_workflow(demo, llm, db) -> None:
    env, _ = demo
    workflow_id = uuid_of(env)
    llm.responses.extend(["not json"] * (Settings().design_max_validation_retries + 2))

    with pytest.raises(Exception, match="valid"):
        rerun(env, "design")

    assert env.store.latest("design").version == 1
    db.expire_all()  # the service moved the (rewound) workflow to FAILED; that was rolled back
    assert db.get(Workflow, workflow_id).current_state == WorkflowState.READY_FOR_IMPLEMENTATION


def test_an_agent_needs_the_agents_before_it_to_have_run(make_ctx, db, store) -> None:
    store.write_manifest({"workflow_id": "00000000-0000-0000-0000-000000000001"})
    env = make_env(make_ctx, db, store)
    with pytest.raises(DemoStoreError, match="PM has no saved output"):
        rerun(env, "design")


def test_engineering_is_not_rerunnable_on_its_own(demo) -> None:
    env, _ = demo
    with pytest.raises(DemoError, match="cannot be re-run on its own"):
        rerun(env, "engineering")


def test_the_reviewer_runs_again_instead_of_returning_the_stored_review(
    make_ctx, db, store
) -> None:
    world = ReviewWorld(db)
    first_service, _fake, _source = world.service([dumps(findings("passed"))])
    first = first_service.run(world.workflow_id)  # the review the full run stored
    set_state(db, world.workflow, WorkflowState.AWAITING_HUMAN_REVIEW)
    db.flush()

    store.write_manifest({"workflow_id": str(world.workflow_id), "title": "t"})
    store.save("pm", {"opportunity": {}, "user_story": world.story.content}, kind="full-run")
    store.save("design", world.design.content, kind="full-run")
    store.save(
        "engineering", {"engineering_run": world.run.content, "ci_result": {}}, kind="full-run"
    )
    store.save("review", first.content, kind="full-run")

    asked: list[object] = []

    def reviewer(ctx, scoped_db, view, workflow_id):  # type: ignore[no-untyped-def]
        world.db = scoped_db  # the service must work on the re-run's session
        service, fake, _ = world.service([dumps(changes_required_findings())])
        asked.append(fake)
        return service

    env = make_env(make_ctx, db, store, review_service=reviewer)
    result = rerun(env, "review", note="stricter prompt")

    assert result.version.version == 2
    assert result.version.content["decision"] == "changes_required"  # a fresh review, not v1
    assert result.version.inputs == {"pm": 1, "design": 1, "engineering": 1}
    assert len(asked[0].calls) == 1  # the model really was asked
    world.db = db
    db.expire_all()
    assert artefact_count(db, world.workflow_id, ArtefactType.REVIEW_REPORT) == 1  # v1 untouched
    assert db.get(Workflow, world.workflow_id).current_state == WorkflowState.AWAITING_HUMAN_REVIEW


# ----- the commands that only read ---------------------------------------------------------------


def test_status_show_and_versions_read_the_saved_outputs(store, monkeypatch) -> None:
    store.write_manifest(
        {"workflow_id": "00000000-0000-0000-0000-000000000001", "title": "Demo", "state": "X"}
    )
    store.save(
        "pm",
        {
            "opportunity": json.loads(valid_pm_response())["opportunity"],
            "user_story": json.loads(valid_pm_response())["user_story"],
        },
        kind="full-run",
        meta={"model": "fake/m", "cost_usd": 0.01},
        code={"prompt_version": "pm-v4", "source_sha": "abc"},
    )
    monkeypatch.setenv("DEMO_WORKFLOW_DIR", str(store.root))
    runner = CliRunner()

    status = runner.invoke(app, ["demo", "status", "--plain"])
    assert status.exit_code == 0 and "pm-v4" in status.output and "Demo" in status.output

    shown = runner.invoke(app, ["demo", "show", "pm", "--plain"])
    assert shown.exit_code == 0 and "PM v1" in shown.output

    listed = runner.invoke(app, ["demo", "versions", "pm", "--plain"])
    assert listed.exit_code == 0 and "v1" in listed.output

    missing = runner.invoke(app, ["demo", "show", "design", "--plain"])
    assert missing.exit_code == 2 and "no saved output yet" in missing.output


def test_without_a_demo_workflow_the_commands_say_how_to_start(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DEMO_WORKFLOW_DIR", str(tmp_path / "none"))
    result = CliRunner().invoke(app, ["demo", "status", "--plain"])
    assert result.exit_code == 2 and "factory demo init" in result.output
