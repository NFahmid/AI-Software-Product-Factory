"""The preflight and the end-to-end driver: gating logic and the human-approval boundary."""

from __future__ import annotations

import re
from pathlib import Path

from gtaf_factory.scripts import run_e2e
from gtaf_factory.scripts.preflight import FAIL, PASS, SKIP, Preflight


def _preflight() -> Preflight:
    return Preflight(repo=None, branch_prefix_expected="ai-factory/", budget_usd=1.0, image=None)


def test_a_check_is_skipped_when_its_prerequisite_failed():
    pf = _preflight()
    pf.run("docker daemon", lambda: (FAIL, "not reachable"))
    pf.run("sandbox image", lambda: (PASS, "exists"), needs=("docker daemon",))
    assert [(r.name, r.status) for r in pf.results] == [
        ("docker daemon", FAIL),
        ("sandbox image", SKIP),
    ]


def test_a_raising_check_is_a_fail_line_not_a_traceback():
    pf = _preflight()

    fake_token = "glpat-" + "abcdefghijklmnopqrst"  # built here so the secret scanner stays quiet

    def boom() -> tuple[str, str]:
        raise RuntimeError(f"{fake_token} is wrong")

    pf.run("gitlab tokens", boom)
    assert pf.results[0].status == FAIL
    assert fake_token not in pf.results[0].detail


def test_budget_is_required_by_the_limits_check():
    pf = Preflight(repo=None, branch_prefix_expected="ai-factory/", budget_usd=None, image=None)
    status, detail = pf.check_limits()
    assert status == FAIL
    assert "budget" in detail


def test_models_outside_the_required_family_are_reported():
    snapshot = {
        "executions": [
            {"agent": "pm", "model": "deepseek/deepseek-v4-pro"},
            {"agent": "reviewer", "model": "openai/gpt-5"},
            {"agent": "design", "model": None},
        ]
    }
    assert run_e2e.models_ok(snapshot, "deepseek") == ["reviewer: openai/gpt-5"]
    assert run_e2e.models_ok(snapshot, None) == []


def test_the_driver_only_prints_the_approval_request_and_never_sends_it():
    text = run_e2e.approval_help("http://localhost:8000", "wf-1")
    assert "X-Actor-Id" in text and "approve-product" in text
    source = Path(run_e2e.__file__).read_text(encoding="utf-8")
    decisions = re.findall(
        r"\.post\([^)]*(approve-product|reject-product|request-product-revision|"
        r"resolve-intervention|cancel)",
        source,
    )
    assert decisions == []
    assert "--auto-approve" not in source and "auto_approve" not in source
