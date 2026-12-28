"""The baseline test run is skipped when its answer is already known.

It asks one question: did the repository's own tests pass before the agent changed anything? A
correction round starts from code that was sent back, so failing tests are expected and the run is
not worth its minutes; and an earlier run that passed the same tests at the same base commit of
the same repository has already answered. Everything else still runs the baseline.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditEvent
from gtaf_factory.orchestrator.engineer.run import _baseline_not_needed, run_engineering
from gtaf_factory.orchestrator.engineer.run_models import EngineeringRunOptions
from tests.engineering.run_support import RunEnv, ScriptedHarness, make_run_env
from tests.review_loop.support import fixed_files


@pytest.fixture()
def env(tmp_path: Path, db: Session) -> RunEnv:
    return make_run_env(tmp_path, db, harness=ScriptedHarness(fixed_files))


def ctx_for(env: RunEnv, *, iteration: int, base_sha: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        iteration=iteration, result=SimpleNamespace(base_sha_before=base_sha), deps=env.deps
    )


def first_run(env: RunEnv) -> str:
    result = run_engineering(env.workflow_id, 1, deps=env.deps, options=EngineeringRunOptions())
    assert result.succeeded, result.error_message
    assert result.baseline is not None and result.baseline.passed  # the first run does run it
    assert result.base_sha_before
    return result.base_sha_before


def test_a_correction_round_never_needs_the_baseline(env: RunEnv) -> None:
    reason = _baseline_not_needed(ctx_for(env, iteration=2, base_sha="abc123"))  # type: ignore[arg-type]

    assert reason is not None and "correction round" in reason


def test_a_first_run_with_nothing_known_runs_the_baseline(env: RunEnv) -> None:
    assert _baseline_not_needed(ctx_for(env, iteration=1, base_sha="abc123")) is None  # type: ignore[arg-type]
    assert _baseline_not_needed(ctx_for(env, iteration=1, base_sha=None)) is None  # type: ignore[arg-type]


def test_tests_that_already_passed_at_this_base_commit_are_not_run_again(env: RunEnv) -> None:
    sha = first_run(env)

    reason = _baseline_not_needed(ctx_for(env, iteration=1, base_sha=sha))  # type: ignore[arg-type]

    assert reason is not None and sha[:8] in reason and "already passed" in reason


def test_another_base_commit_or_another_test_command_still_runs_the_baseline(env: RunEnv) -> None:
    sha = first_run(env)

    assert _baseline_not_needed(ctx_for(env, iteration=1, base_sha="f" * 40)) is None  # type: ignore[arg-type]
    other = ctx_for(env, iteration=1, base_sha=sha)
    other.deps = SimpleNamespace(
        db=env.deps.db,
        repository=SimpleNamespace(name=env.deps.repository.name, test_command=["pytest", "-x"]),
    )
    assert _baseline_not_needed(other) is None  # type: ignore[arg-type]


def test_a_skipped_baseline_is_recorded_with_its_reason(env: RunEnv) -> None:
    from gtaf_factory.orchestrator.engineer import run as run_module

    first_run(env)
    ctx = SimpleNamespace(
        iteration=2,
        phase="",
        result=SimpleNamespace(baseline=None, base_sha_before="abc123"),
        deps=env.deps,
        audited=[],
        repo=Path("."),
    )
    ctx.audit = lambda event_type, name, **meta: ctx.audited.append((name, meta))  # type: ignore[attr-defined]
    ctx.commit_db = lambda: None  # type: ignore[attr-defined]

    run_module._baseline(ctx)  # type: ignore[arg-type]

    assert ctx.audited[0][0] == "baseline_skipped"
    assert "correction round" in ctx.audited[0][1]["reason"]
    assert ctx.result.baseline is None
    assert env.db.query(AuditEvent).count() > 0
