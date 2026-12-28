"""Browser walk (plan, executor output checks, evidence) and one whole evaluation job with fakes.

The browser container and the model are faked; the demo copy, git, the app (a tiny HTTP server)
and the database (throwaway) are real.
"""

from __future__ import annotations

import json
import os
import struct
import uuid
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.self_improve import pipeline
from gtaf_factory.orchestrator.self_improve.config import SelfImproveSettings
from gtaf_factory.orchestrator.self_improve.live.walk import executor as executor_module
from gtaf_factory.orchestrator.self_improve.live.walk.executor import (
    CriterionOutcome,
    StepOutcome,
    WalkExecutor,
    WalkOutcome,
    browser_base_url,
)
from gtaf_factory.orchestrator.self_improve.live.walk.plan import WalkPlan, parse_plan
from gtaf_factory.orchestrator.self_improve.live.walk.service import (
    WalkWriter,
    run_walk,
    walk_evidence,
)
from gtaf_factory.orchestrator.self_improve.worker import JobContext
from tests.orchestrator.self_improve.fakes import CannedLLM, db, seed_workflow
from tests.orchestrator.self_improve.test_live_demo_copy import (  # noqa: F401 - fixture
    _config,
    _free_port,
    _hashes,
    repo,
)

__all__ = ["db", "repo"]


def _png(path: Path) -> Path:
    """A real 1x1 PNG."""
    raw = b"\x00\xff\x00\x00"

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)
    return path


# ----- plan and executor ---------------------------------------------------------------------


def test_a_plan_cannot_leave_the_site() -> None:
    for bad in ("https://evil.example/x", "//evil.example/x", "javascript:alert(1)"):
        with pytest.raises(ValueError):
            parse_plan(
                json.dumps({"criteria": [{"index": 1, "steps": [{"op": "goto", "path": bad}]}]})
            )
    ok = parse_plan(
        '```json\n{"criteria": [{"index": 1, "steps": [{"op": "goto", "path": "/a"}]}]}\n```'
    )
    assert ok.criteria[0].steps[0].path == "/a"  # type: ignore[union-attr]


def test_executor_only_copies_real_pngs_and_checks_results(tmp_path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    _png(out / "c1-after.png")
    (out / "c1-fake.png").write_text("not a png")
    os.symlink("/etc/passwd", out / "c1-link.png")
    (out / "results.json").write_text(
        json.dumps(
            {
                "criteria": [
                    {
                        "index": 1,
                        "status": "failed",
                        "steps": [{"op": "goto", "ok": True}, {"op": "click", "ok": False,
                                  "error": "timeout waiting for text=Dark"}],
                        "console_errors": ["TypeError: x is undefined"],
                        "failed_requests": ["404 http://127.0.0.1:3000/api/theme"],
                        "screenshots": ["c1-after.png", "c1-fake.png", "c1-link.png", "../x.png"],
                    },
                    {"index": "bad"},
                ]
            }
        )
    )  # fmt: skip
    walker = WalkExecutor(image="img", network="host", work_root=tmp_path / "w")
    (tmp_path / "evidence").mkdir()
    outcome = walker._collect(out, tmp_path / "evidence", "a1")
    assert len(outcome.criteria) == 1
    c = outcome.criteria[0]
    assert c.status == "failed" and c.first_error == "timeout waiting for text=Dark"
    assert [p.name for p in c.screenshots] == ["a1-c1-after.png"]
    (out / "results.json").write_text("x" * (executor_module.MAX_RESULTS_BYTES + 1))
    assert "too large" in walker._collect(out, tmp_path / "e2", "a1").error


def test_docker_args_for_both_network_modes(tmp_path) -> None:
    host = WalkExecutor(image="ai-factory-preview:0.2.0", network="host", work_root=tmp_path)
    args = host.docker_args("n", tmp_path, "http://127.0.0.1:3100")
    assert "--network" in args and args[args.index("--network") + 1] == "host"
    assert "--cap-drop" in args and "BASE_URL=http://127.0.0.1:3100" in args
    desktop = WalkExecutor(image="i", network="host-gateway", work_root=tmp_path)
    assert "host.docker.internal:host-gateway" in desktop.docker_args("n", tmp_path, "u")
    assert browser_base_url("http://127.0.0.1:3100", "host-gateway") == (
        "http://host.docker.internal:3100"
    )
    assert browser_base_url("http://127.0.0.1:3100", "host") == "http://127.0.0.1:3100"


class FakeExecutor:
    """Fails criterion 2 on the first walk, passes it on the second."""

    def __init__(self, shot_dir: Path) -> None:
        self.runs: list[WalkPlan] = []
        self.shot_dir = shot_dir

    def run(self, plan: WalkPlan, base_url: str, evidence_dir: Path, *, tag: str = "a1"):
        self.runs.append(plan)
        evidence_dir.mkdir(parents=True, exist_ok=True)
        criteria = []
        for c in plan.criteria:
            passed = c.index == 1 or len(self.runs) > 1
            shot = _png(evidence_dir / f"{tag}-c{c.index}-after.png")
            criteria.append(
                CriterionOutcome(
                    index=c.index,
                    status="passed" if passed else "failed",
                    steps=[StepOutcome("goto", True), StepOutcome("click", passed, "" if passed else "no toggle")],
                    console_errors=[] if passed else ["ReferenceError: theme"],
                    screenshots=[shot],
                )
            )  # fmt: skip
        return WalkOutcome(criteria=criteria)


PLAN = json.dumps(
    {"criteria": [
        {"index": 1, "steps": [{"op": "goto", "path": "/"}, {"op": "click", "selector": "text=Dark"}]},
        {"index": 2, "steps": [{"op": "goto", "path": "/"}, {"op": "click", "selector": "text=Dark"}]},
    ]}
)  # fmt: skip


def test_run_walk_retries_only_failed_criteria_and_labels_evidence(tmp_path) -> None:
    llm = CannedLLM([PLAN])
    fake = FakeExecutor(tmp_path)
    result = run_walk(
        WalkWriter(lambda _m: llm),
        fake,  # type: ignore[arg-type]
        criteria=["Toggle switches theme", "Toggle shows current theme"],
        labels=["S1.AC1", "S1.AC2"],
        routes=["/ (HTTP 200)"],
        changed_files=["src/ThemeToggle.jsx"],
        diff_excerpt="+toggle",
        base_url="http://127.0.0.1:3000",
        evidence_dir=tmp_path / "evidence",
        model="cheap",
        retry_model="strong",
    )
    assert result.attempts == 2
    assert [c.index for c in fake.runs[1].criteria] == [2]  # only the failed one again
    assert all(c.status == "passed" for c in result.criteria.values())
    evidence = walk_evidence(result, ["S1.AC1", "S1.AC2"])
    assert "S1.AC2/step2" in evidence.refs
    assert any(r.startswith("shot:a2-c2") for r in evidence.refs)
    assert "S1.AC1 [passed]" in evidence.text


# ----- one whole job -------------------------------------------------------------------------


JUDGE = json.dumps(
    {
        "score": 70,
        "summary": "Page changed, but the second criterion only passed on retry.",
        "requirements": [
            {"requirement_id": "REQ-1", "requirement": "Header toggle switches theme",
             "status": "partial", "evidence": "S1.AC2/step2 failed on the first walk",
             "cited_files": ["src/page.html"], "stage_blame": "engineer",
             "evidence_refs": ["S1.AC2/step2", "route:/src/page.html"]},
        ],
        "findings": [],
        "stage_scores": [{"stage": "engineer", "score": 5, "rationale": "Flaky toggle."}],
    }
)  # fmt: skip


def test_a_whole_job_runs_live_judges_and_restores(
    db: Session, repo, tmp_path, monkeypatch
) -> None:
    root, base, head = repo
    before = _hashes(root)
    port = _free_port()
    wf = seed_workflow(db)
    db.commit()  # savepoint inside the test transaction

    cfg = _config(root, port)
    settings = SelfImproveSettings(
        self_improve_enabled=True,
        self_improve_data_dir=str(tmp_path / "data"),
        self_improve_max_cost_usd_per_workflow=5.0,
    )
    real_build = pipeline.build_dossier

    def dossier_with_real_commits(session, workflow_id, **kw):
        d = real_build(session, workflow_id, **kw)
        d.project_path, d.base_sha, d.head_sha, d.branch = "group/demo", base, head, None
        return d

    walk_llm = CannedLLM([PLAN])
    judge_llm = CannedLLM([JUDGE])
    monkeypatch.setattr(pipeline, "build_dossier", dossier_with_real_commits)
    monkeypatch.setattr(pipeline, "demo_config_for", lambda project: cfg)
    import gtaf_factory.orchestrator.self_improve.judge as judge_module
    import gtaf_factory.orchestrator.self_improve.live.walk.service as walk_module

    monkeypatch.setattr(judge_module, "build_sonnet_provider", lambda *a, **k: judge_llm)
    monkeypatch.setattr(walk_module, "docker_network_mode", lambda *a, **k: "host")
    monkeypatch.setattr(walk_module, "WalkExecutor", lambda **kw: FakeExecutor(tmp_path))
    import gtaf_factory.orchestrator.self_improve.evaluate as evaluate_module

    monkeypatch.setattr(evaluate_module, "build_sonnet_provider", lambda *a, **k: walk_llm)
    monkeypatch.setattr(pipeline, "_diagnose", lambda *a, **k: None)

    seen_during_walk: list[bytes] = []
    real_run_walk = walk_module.run_walk

    def spying_run_walk(*a, **k):
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/src/page.html", timeout=5) as r:
            seen_during_walk.append(r.read())
        return real_run_walk(*a, **k)

    monkeypatch.setattr(walk_module, "run_walk", spying_run_walk)
    messages: list[str] = []
    ctx = JobContext(
        job_id=uuid.uuid4(),
        workflow_id=wf.workflow_id,
        payload={},
        deadline=datetime.now(UTC) + timedelta(minutes=10),
        heartbeat=lambda: None,
        progress=messages.append,
    )

    def same_session() -> Session:
        return Session(bind=db.get_bind(), join_transaction_mode="create_savepoint")

    artefact_id = pipeline.run_evaluation_job(
        ctx, si_settings=settings, session_factory=same_session
    )

    assert seen_during_walk == [b"<h1>new</h1>\n"]  # the app served the workflow's change
    assert _hashes(root) == before  # and the copy is back as it was
    report = ArtefactService(db).get_latest_version(artefact_id)
    assert report.type is ArtefactType.EVALUATION_REPORT
    c = report.content
    assert c["live_status"] == "run_live"
    assert c["requirements"][0]["evidence_refs"] == ["S1.AC2/step2", "route:/src/page.html"]
    assert c["requirements"][0]["stage_blame"] == "engineer"
    assert c["screenshots"] and c["restored_cleanly"] is True
    assert Path(c["evidence_dir"], "evaluation.json").is_file()
    judge_message = judge_llm.calls[0][1]
    assert judge_message.images and judge_message.images[0].startswith("data:image/png;base64,")
    assert "route:/src/page.html -> HTTP 200" in judge_message.content
    assert any("Score 70/100" in m for m in messages)


def test_a_failed_workflow_job_skips_the_demo_copy(db: Session, tmp_path, monkeypatch) -> None:
    from gtaf_factory.database.models.workflow import WorkflowState

    wf = seed_workflow(db, final_state=WorkflowState.FAILED)
    db.commit()
    judge_llm = CannedLLM([JUDGE])
    import gtaf_factory.orchestrator.self_improve.judge as judge_module

    monkeypatch.setattr(judge_module, "build_sonnet_provider", lambda *a, **k: judge_llm)
    monkeypatch.setattr(pipeline, "demo_config_for", lambda project: pytest.fail("not needed"))
    monkeypatch.setattr(pipeline, "_diagnose", lambda *a, **k: None)
    ctx = JobContext(
        job_id=uuid.uuid4(), workflow_id=wf.workflow_id, payload={},
        deadline=datetime.now(UTC), heartbeat=lambda: None,
    )  # fmt: skip

    def same_session() -> Session:
        return Session(bind=db.get_bind(), join_transaction_mode="create_savepoint")

    settings = SelfImproveSettings(self_improve_data_dir=str(tmp_path / "data"))
    artefact_id = pipeline.run_evaluation_job(
        ctx, si_settings=settings, session_factory=same_session
    )
    content = ArtefactService(db).get_latest_version(artefact_id).content
    assert content["live_status"] == "not_run_live"
    assert "did not reach a merge request" in judge_llm.calls[0][1].content
