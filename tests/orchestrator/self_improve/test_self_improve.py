"""Unit and integration tests for the post-workflow self-improving agent."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from gtaf_factory.agents.evaluator import EvaluatorAgent
from gtaf_factory.agents.meta_diagnostician import MetaDiagnosticianAgent
from gtaf_factory.engineering.local_remote import LocalGitLabApi, create_fixture_remote
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMUsage
from gtaf_factory.orchestrator.self_improve.config import FactoryRepoSettings
from gtaf_factory.orchestrator.self_improve.evaluate import _ground_and_sanitize_evaluation
from gtaf_factory.orchestrator.self_improve.generalization_guard import check_generalizability
from gtaf_factory.orchestrator.self_improve.local_repo_sync import (
    LocalRepoEvaluationSession,
    snapshot_working_tree_hashes,
)
from gtaf_factory.orchestrator.self_improve.path_guard import (
    ProtectedFactoryPathError,
    assert_allowed_factory_paths,
)
from gtaf_factory.orchestrator.self_improve.publisher import (
    FactoryPublishError,
    FactoryRepoPublisher,
    PreparedPatch,
    assert_no_ai_attribution,
    sanitize_attribution,
)


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Tester",
        "GIT_AUTHOR_EMAIL": "tester@example.invalid",
        "GIT_COMMITTER_NAME": "Tester",
        "GIT_COMMITTER_EMAIL": "tester@example.invalid",
    }
    res = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return res.stdout.strip()


class _CannedLLM(LLMProvider):
    def supports_structured_output(self) -> bool:
        return False

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[list[LLMMessage]] = []

    def complete(
        self,
        messages: list[LLMMessage],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self.calls.append(messages)
        text = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        return LLMResponse(
            content=text,
            model=model or "test-model",
            provider="openrouter",
            usage=LLMUsage(input_tokens=100, output_tokens=50),
            estimated_cost_usd=0.01,
        )

    def stream(self, messages: list[LLMMessage], **kwargs: Any) -> Any:
        raise NotImplementedError


def test_local_repo_sync_applies_and_restores_dirty_tree_byte_for_byte(tmp_path: Path) -> None:
    local_repo = tmp_path / "bookreader_local"
    local_repo.mkdir()
    (local_repo / "pages").mkdir()
    (local_repo / "pages" / "index.jsx").write_text("export default () => <h1>Original</h1>;\n")
    (local_repo / "pages" / "old.jsx").write_text("export const old = true;\n")
    # Dirty untracked file + local secret file that must survive untouched
    (local_repo / "pages" / "untracked_wip.jsx").write_text("// wip local edit\n")
    (local_repo / ".env.local").write_text("API_SECRET=keep-me\n")

    remote_root = tmp_path / "remote"
    bare = create_fixture_remote(local_repo, remote_root, base_branch="dev")
    base_sha = _git(bare, "rev-parse", "refs/heads/dev")

    # Simulate a workflow branch commit on the bare remote: modify index.jsx, add new_card.jsx, delete old.jsx
    work = tmp_path / "work"
    _git(tmp_path, "clone", "--branch", "dev", str(bare), str(work))
    _git(work, "checkout", "-b", "ai-factory/US-001-sample")
    (work / "pages" / "index.jsx").write_text("export default () => <h1>Updated by WF</h1>;\n")
    (work / "components").mkdir()
    (work / "components" / "new_card.jsx").write_text("export const Card = () => <div />;\n")
    (work / "pages" / "old.jsx").unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "workflow changes")
    _git(work, "push", "origin", "ai-factory/US-001-sample")
    head_sha = _git(bare, "rev-parse", "refs/heads/ai-factory/US-001-sample")

    # Also mutate local_repo AFTER seeding (simulating dirty working tree) to verify exact restore!
    (local_repo / "pages" / "index.jsx").write_text("export default () => <h1>Dirty Local</h1>;\n")
    before_hashes = snapshot_working_tree_hashes(local_repo)

    backup_root = tmp_path / "backups"
    session = LocalRepoEvaluationSession(
        local_repo=local_repo,
        git_source=bare,
        base_sha=base_sha,
        head_sha=head_sha,
        backup_root=backup_root,
        workflow_id="wf-123",
    )
    with session as applied:
        assert "components/new_card.jsx" in applied.added_files
        assert "pages/index.jsx" in applied.modified_files
        assert "pages/old.jsx" in applied.deleted_files
        assert (local_repo / "components" / "new_card.jsx").is_file()
        assert not (local_repo / "pages" / "old.jsx").exists()
        assert "Updated by WF" in (local_repo / "pages" / "index.jsx").read_text()
        assert (local_repo / ".env.local").read_text() == "API_SECRET=keep-me\n"

    after_hashes = snapshot_working_tree_hashes(local_repo)
    assert after_hashes == before_hashes
    assert not (local_repo / "components").exists()
    assert "Dirty Local" in (local_repo / "pages" / "index.jsx").read_text()
    assert (local_repo / "pages" / "old.jsx").is_file()
    assert session.restore_result is not None and session.restore_result.restored_cleanly


def test_local_repo_sync_restores_even_when_evaluation_raises(tmp_path: Path) -> None:
    local_repo = tmp_path / "repo"
    local_repo.mkdir()
    (local_repo / "app.js").write_text("const v = 1;\n")
    bare = create_fixture_remote(local_repo, tmp_path / "rem", base_branch="dev")
    base_sha = _git(bare, "rev-parse", "refs/heads/dev")

    work = tmp_path / "work"
    _git(tmp_path, "clone", "--branch", "dev", str(bare), str(work))
    (work / "app.js").write_text("const v = 2;\n")
    _git(work, "add", "app.js")
    _git(work, "commit", "-m", "v2")
    _git(work, "push", "origin", "dev")
    head_sha = _git(bare, "rev-parse", "refs/heads/dev")

    before = snapshot_working_tree_hashes(local_repo)
    with pytest.raises(RuntimeError, match="judge boom"):
        with LocalRepoEvaluationSession(
            local_repo=local_repo,
            git_source=bare,
            base_sha=base_sha,
            head_sha=head_sha,
            backup_root=tmp_path / "bkp",
            workflow_id="wf-err",
        ):
            assert (local_repo / "app.js").read_text() == "const v = 2;\n"
            raise RuntimeError("judge boom")

    assert snapshot_working_tree_hashes(local_repo) == before
    assert (local_repo / "app.js").read_text() == "const v = 1;\n"


def test_local_gitlab_api_persists_draft_mrs_when_enabled(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "index.js").write_text("console.log(1);\n")
    bare = create_fixture_remote(src, tmp_path / "bare", base_branch="dev")

    api_disabled = LocalGitLabApi("mr", bare, "acme/bookreader/bookreader-web", base_branch="dev")
    with pytest.raises(NotImplementedError):
        api_disabled.create_mr(4242, source_branch="dev", target_branch="dev", title="Draft: x")

    api = LocalGitLabApi(
        "mr", bare, "acme/bookreader/bookreader-web", base_branch="dev", allow_mrs=True
    )
    mr = api.create_mr(
        4242,
        source_branch="dev",
        target_branch="dev",
        title="Draft: US-001 sample",
        description="body",
    )
    assert mr.iid == 1
    assert mr.draft is True
    assert len(api.find_open_mrs(4242, "dev", "dev")) == 1
    assert api.get_mr(4242, 1).title == "Draft: US-001 sample"


def test_path_guard_and_generalization_guard() -> None:
    ok = assert_allowed_factory_paths(
        [
            "gtaf_factory/prompts/design/v3.py",
            "gtaf_factory/prompts/design/__init__.py",
            "gtaf_factory/orchestrator/validation/design_validator.py",
            "tests/orchestrator/validation/test_design_parity.py",
        ]
    )
    assert len(ok) == 4

    for forbidden in (
        "gtaf_factory/policy_engine/invariants.py",
        "gtaf_factory/policies/security_policy.yaml",
        "gtaf_factory/sandbox/docker_runner.py",
        "gtaf_factory/integrations/gitlab/service.py",
        "gtaf_factory/orchestrator/self_improve/publisher.py",
        ".env",
        "../outside.py",
        # Security-sensitive files inside otherwise-allowlisted directories.
        "gtaf_factory/agents/engineer/factory.py",
        "gtaf_factory/agents/repo_profile/code_map.py",
        "gtaf_factory/agents/common/fence.py",
        "gtaf_factory/agents/engineer/context/render.py",
        "gtaf_factory/engineering/secret_scan.py",
        "gtaf_factory/agents/engineer/../engineer/factory.py",
        # Tests that guard the security boundary.
        "tests/security/test_secret_scan.py",
        "tests/security/redteam/test_anything.py",
        "tests/policy/test_invariants.py",
        "tests/sandbox/test_docker_runner.py",
        "tests/orchestrator/self_improve/test_self_improve.py",
    ):
        with pytest.raises(ProtectedFactoryPathError):
            assert_allowed_factory_paths([forbidden])

    # A blocked file anywhere in a patch rejects the whole patch.
    with pytest.raises(ProtectedFactoryPathError):
        assert_allowed_factory_paths(
            ["gtaf_factory/prompts/design/v3.py", "gtaf_factory/agents/engineer/factory.py"]
        )

    # Neighbouring agent code and ordinary tests stay writable.
    assert assert_allowed_factory_paths(
        [
            "gtaf_factory/agents/engineer/agent.py",
            "gtaf_factory/agents/common/project_context.py",
            "tests/agents/engineer/test_agent.py",
            "tests/orchestrator/validation/test_design_parity.py",
        ]
    )

    leaks = check_generalizability(
        ["Ensure bookreader-web prophet pages match book eventSlug routes"],
        repository_name="acme/bookreader/bookreader-web",
        local_repo_path="/home/dev/projects/bookreader-web",
    )
    assert "bookreader" in leaks

    clean = check_generalizability(
        ["Ensure sibling dynamic route templates sharing a data entity stay consistent"],
        repository_name="acme/bookreader/bookreader-web",
        local_repo_path="/home/dev/projects/bookreader-web",
    )
    assert clean == []


def test_grounding_strips_hallucinated_paths_and_enforces_bar(tmp_path: Path) -> None:
    (tmp_path / "real.jsx").write_text("line1\nline2\nline3\n")
    raw = {
        "score": 95,
        "requirements": [
            {
                "requirement_id": "REQ-1",
                "requirement": "Show clear empty state",
                "status": "fail",
                "evidence": "Missing empty message in real.jsx:2",
                "cited_files": ["real.jsx", "nonexistent.jsx"],
            }
        ],
        "findings": [
            {
                "summary": "Hallucinated file bug",
                "severity": "critical",
                "details": "ghost.jsx crashes",
                "path": "ghost.jsx",
                "line": 10,
            },
            {
                "summary": "Empty state not rendered",
                "severity": "important",
                "details": "real.jsx returns null on empty array",
                "path": "real.jsx",
                "line": 999,  # out-of-range line stripped to None
            },
        ],
    }
    reqs, findings, stripped, score, meets_bar = _ground_and_sanitize_evaluation(
        raw,
        local_repo=tmp_path,
        line_counts={"real.jsx": 3},
        partial_files=set(),
        deleted_files=set(),
        pass_threshold=85,
    )
    assert stripped == 2  # nonexistent.jsx + ghost.jsx finding
    assert len(findings) == 1
    assert findings[0]["path"] == "real.jsx"
    assert findings[0]["line"] is None
    assert meets_bar is False
    assert score <= 75


def test_publisher_clones_verifies_and_opens_draft_mr_on_development(tmp_path: Path) -> None:
    # Seed a miniature bare factory repo on branch `development`
    seed = tmp_path / "factory_seed"
    (seed / "gtaf_factory" / "orchestrator" / "validation").mkdir(parents=True)
    (seed / "gtaf_factory" / "__init__.py").write_text("")
    (seed / "gtaf_factory" / "orchestrator" / "__init__.py").write_text("")
    (seed / "gtaf_factory" / "orchestrator" / "validation" / "__init__.py").write_text("")
    (seed / "tests").mkdir()

    bare = tmp_path / "factory_remote.git"
    _git(tmp_path, "init", "--bare", "-b", "development", str(bare))
    _git(seed, "init", "-b", "development")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "chore(init): seed")
    _git(seed, "push", str(bare), "development")

    recorded_posts: list[tuple[str, dict[str, Any]]] = []

    class FakeFactoryGitLabApi:
        def get(self, path: str, **params: Any) -> Any:
            if path.startswith("/projects/"):
                return {
                    "id": 777,
                    "path_with_namespace": "example-group/ai-software-product-factory",
                }
            return []

        def post(self, path: str, body: dict[str, Any]) -> Any:
            recorded_posts.append((path, body))
            return {
                "iid": 42,
                "web_url": "https://gitlab.com/example-group/ai-software-product-factory/-/merge_requests/42",
            }

    settings = FactoryRepoSettings(
        _env_file=None,  # type: ignore[call-arg]
        factory_repo_gitlab_token=SecretStr("glpat" + "-test-personal-owner-token"),
        factory_repo_project="example-group/ai-software-product-factory",
        factory_repo_target_branch="development",
        factory_repo_git_author_name="Alex Reviewer",
        factory_repo_git_author_email="alex.reviewer@example.com",
    )

    from gtaf_factory.integrations.gitlab.git_runner import GitRunner

    pub = FactoryRepoPublisher(
        settings,
        api=FakeFactoryGitLabApi(),
        git=GitRunner(timeout_seconds=60, allow_local_transport=True),
        scratch_root=tmp_path,
        clone_url=bare.as_uri(),
    )

    helper_code = (
        '"""Helper check."""\n\n\ndef is_non_empty_text(value: str) -> bool:\n'
        "    return bool(value and value.strip())\n"
    )
    test_code = (
        "from gtaf_factory.orchestrator.validation.non_empty_check import is_non_empty_text\n\n\n"
        "def test_is_non_empty_text() -> None:\n"
        '    assert is_non_empty_text("ok") is True\n'
        '    assert is_non_empty_text("   ") is False\n'
    )

    def _build_patch(clone_dir: Path) -> PreparedPatch:
        return PreparedPatch(
            branch_slug="tighten-empty-text-check",
            commit_title="feat(validation): add non-empty text helper check",
            commit_message=(
                "feat(validation): add non-empty text helper check\n\n"
                "Why:\nBlank strings bypassed structural validation.\n\n"
                "What:\n- Add `is_non_empty_text` helper and unit tests.\n\n"
                "Impact:\nCatches whitespace-only fields deterministically."
            ),
            mr_title="feat(validation): add non-empty text helper check",
            mr_description="## Why\n\nBlank strings bypassed checks.\n",
            files={
                "gtaf_factory/orchestrator/validation/non_empty_check.py": helper_code,
                "tests/validation/test_non_empty_check.py": test_code,
            },
            verification_summary="passed",
        )

    published = pub.clone_and_publish(_build_patch)
    assert published.mr_iid == 42
    assert published.source_branch == "improve/tighten-empty-text-check"
    assert published.target_branch == "development"
    assert len(recorded_posts) == 1
    post_path, post_body = recorded_posts[0]
    assert post_path == "/projects/777/merge_requests"
    assert post_body["title"].startswith("Draft: ")
    assert post_body["target_branch"] == "development"
    assert post_body["remove_source_branch"] is False

    # Attribution sanitizer & blocker checks
    cleaned = sanitize_attribution("Generated with Claude\nLLM output from coding agent")
    assert_no_ai_attribution(cleaned)
    with pytest.raises(FactoryPublishError):
        assert_no_ai_attribution("Co-Authored-By: Someone <x@y>")


def test_evaluator_and_diagnostician_agents_parse_prompts() -> None:
    eval_llm = _CannedLLM(
        [json.dumps({"score": 92, "summary": "Good", "requirements": [], "findings": []})]
    )
    ev = EvaluatorAgent(eval_llm)
    res = ev.evaluate(
        request_text="Add button",
        ci_summary="passed",
        diff_text="+button",
        file_excerpts="1: <button/>",
        changed_files=("a.jsx",),
    )
    assert "92" in res.raw_content

    diag_llm = _CannedLLM([json.dumps({"headline": "fix check"})])
    dg = MetaDiagnosticianAgent(diag_llm)
    dres = dg.diagnose(workflow_traces="trace", factory_inventory="inv")
    assert "fix check" in dres.raw_content

    from gtaf_factory.factory_common.json_repair import parse_model_json

    parsed_eval, _ = parse_model_json("```json\n" + res.raw_content + "\n```")
    assert isinstance(parsed_eval, dict) and parsed_eval["score"] == 92
