"""Two pipelines at once against the same demo repository do not interfere."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from gtaf_factory.engineering.composition import build_components
from tests.e2e.conftest import make_request, unique_story_id
from tests.e2e.helpers.gitlab_probe import Probe

pytestmark = pytest.mark.e2e


def test_two_parallel_pipelines_both_pass_without_cross_contamination(
    prerequisites, probe: Probe, cleanup
):
    base_before = probe.branch_sha("main")
    stories = [unique_story_id(), unique_story_id()]

    def run(story: str):
        components = build_components(settings=prerequisites.settings)
        return components, components.pipeline.run(make_request(story))

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run, stories))
    results = [r for _, r in outcomes]
    for result in results:
        cleanup.track_result(result)

    a, b = results
    for result in results:
        assert result.verdict == "PASS", (result.failed_step, result.error_message)
        assert probe.branch_sha(result.branch) == result.commit_sha
        assert [f.path for f in result.diff.files] == ["test_app.py"]
        assert result.base_sha_before == result.base_sha_after == base_before
        assert result.criteria["containers_removed"] and result.criteria["workspace_removed"]

    assert a.branch != b.branch and a.commit_sha != b.commit_sha
    assert a.merge_request.iid != b.merge_request.iid
    # separate workspaces and containers
    workspaces = {
        next(s.key_ids["workspace"] for s in r.steps if s.name == "create_workspace")
        for r in results
    }
    assert len(workspaces) == 2
    containers = {run.container_name for r in results for run in r.sandbox_runs}
    assert len(containers) == 4
    # each pipeline's audit trail mentions only its own workflow
    for components, result in outcomes:
        other = b if result is a else a
        mine = [e for e in components.sink.snapshot() if e.workflow_id == result.workflow_id]
        assert mine and not [e for e in mine if e.metadata.get("run_id") == other.run_id]
    assert probe.branch_sha("main") == base_before
