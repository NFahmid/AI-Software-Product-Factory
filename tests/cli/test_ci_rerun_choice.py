"""The choice offered when CI could not run: re-run only CI, resume engineering, or wait."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

import gtaf_factory.cli.delivery as delivery
from gtaf_factory.cli.delivery import DeliveryRunner
from gtaf_factory.orchestrator.ci.rerun import CiRerunPlan, CiRerunRefusedError

WF = uuid.uuid4()
PLAN = CiRerunPlan(
    WF, 1, "ai-factory/US-1-x", "a4025ebe90d8e134712eae2f5fa5038fe9449d9a", "boom", 0
)


class Tracker:
    def sync(self, *args: Any, **kwargs: Any) -> None: ...
    def render(self) -> str:
        return ""


@pytest.fixture()
def eligible(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(delivery, "check_ci_rerun", lambda db, wf: PLAN)
    monkeypatch.setattr(DeliveryRunner, "_explain_failure", lambda self, db, wf, tracker: None)


def _offer(make_ctx, *keys: str):  # type: ignore[no-untyped-def]
    runner = DeliveryRunner(make_ctx(*keys), driver=None)
    return runner._offer_ci_rerun(SimpleNamespace(), WF, Tracker())  # noqa: SLF001


def test_nothing_is_offered_when_ci_cannot_be_re_run(make_ctx, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def refuse(db: Any, wf: Any) -> None:
        raise CiRerunRefusedError("has_verdict", "judged")

    monkeypatch.setattr(delivery, "check_ci_rerun", refuse)

    assert _offer(make_ctx) is None  # no keys scripted: a question would fail the test


def test_choosing_ci_only_runs_only_ci(make_ctx, terminal, eligible) -> None:  # type: ignore[no-untyped-def]
    choice = _offer(make_ctx, "1")

    assert choice is not None and choice.ci_only is True
    assert "a4025eb" in terminal.output and "never checked" in terminal.output


def test_choosing_engineering_falls_through_to_the_normal_resume(make_ctx, eligible) -> None:  # type: ignore[no-untyped-def]
    assert _offer(make_ctx, "2") is None


def test_not_now_changes_nothing(make_ctx, terminal, eligible) -> None:  # type: ignore[no-untyped-def]
    choice = _offer(make_ctx, "3")

    assert choice is not None and choice.ci_only is False
    assert "The workflow is unchanged" in terminal.output
