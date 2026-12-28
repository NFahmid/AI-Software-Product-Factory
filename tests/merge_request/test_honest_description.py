"""The description says what was checked and by whom.

Three things the audit of six Flutter merge requests found misleading:

* the "Changes" row and file table counted only the last iteration's files;
* "CI ✅" meant the factory's own sandbox checks while the project's GitLab pipeline had failed;
* nothing said what was *not* verified (the app was never run).
"""

from __future__ import annotations

from gtaf_factory.integrations.gitlab import NetworkError
from gtaf_factory.integrations.gitlab.api_client import PipelineApiInfo, PipelineJobApiInfo
from gtaf_factory.orchestrator.merge_request.description import (
    CheckInfo,
    FileChange,
    MrDescriptionData,
    PipelineJobInfo,
    ProjectPipelineInfo,
    build_mr_description,
)
from gtaf_factory.orchestrator.merge_request.inputs import (
    _changed_files,
    build_status,
    not_verified,
)
from tests.merge_request.support import make_service, review_world
from tests.review_loop.conftest import database_problem, db  # noqa: F401


def _data(**overrides: object) -> MrDescriptionData:
    base: dict[str, object] = {
        "story_id": "US-014",
        "story_title": "Show reading time",
        "checks": [CheckInfo("test", "passed")],
    }
    base.update(overrides)
    return MrDescriptionData(**base)  # type: ignore[arg-type]


# -- the file list is the whole branch ----------------------------------------------------------


def test_files_come_from_the_whole_branch_and_mark_the_last_iteration() -> None:
    run = {
        "changed_files": ["lib/a.dart"],
        "diff_files": [
            {"path": "lib/a.dart", "status": "modified", "additions": 10, "deletions": 2},
            {"path": "lib/b.dart", "status": "added", "additions": 90, "deletions": 0},
            {"path": "test/b_test.dart", "status": "added", "additions": 100, "deletions": 0},
        ],
    }
    files = _changed_files(run)
    assert [(f.path, f.this_iteration) for f in files] == [
        ("lib/a.dart", True),
        ("lib/b.dart", False),
        ("test/b_test.dart", False),
    ]
    text = build_mr_description(_data(changed_files=files))
    assert "3 files, +200 / -2 (whole branch)" in text
    assert "Last iteration" in text


def test_an_old_run_without_diff_files_falls_back_to_its_changed_files() -> None:
    files = _changed_files({"changed_files": ["b.py", "a.py"]})
    assert [f.path for f in files] == ["a.py", "b.py"]


# -- factory checks vs the project's pipeline ---------------------------------------------------


def test_factory_checks_are_not_called_ci() -> None:
    text = build_mr_description(_data())
    assert "Factory checks (sandbox)" in text
    assert "**CI checks**" not in text
    assert "| **CI** |" not in text


def test_a_failed_pipeline_that_ran_no_job_is_said_plainly() -> None:
    pipeline = ProjectPipelineInfo(status="failed", pipeline_id=3031110817)
    text = build_mr_description(_data(project_pipeline=pipeline))
    assert "| **Project pipeline** | ❌ Failed (no job ran) |" in text
    assert "The pipeline ended before any job was created." in text


def test_pipeline_jobs_are_listed() -> None:
    pipeline = ProjectPipelineInfo(
        status="success",
        pipeline_id=7,
        jobs=(PipelineJobInfo("build-apk", "success"), PipelineJobInfo("lint", "failed")),
    )
    text = build_mr_description(_data(project_pipeline=pipeline))
    assert "| build-apk | ✅ Passed |" in text
    assert "| lint | ❌ Failed |" in text


# -- not verified -------------------------------------------------------------------------------


def test_not_verified_names_what_no_check_covered() -> None:
    ci = {
        "checks": [
            {"name": "analyze", "kind": "lint", "status": "passed"},
            {"name": "test", "kind": "test", "status": "passed"},
        ]
    }
    items = not_verified(ci, ProjectPipelineInfo(status="failed", pipeline_id=1))
    assert any("not started or exercised end to end" in i for i in items)
    assert any("No build" in i for i in items)
    assert any("has not passed (status: failed)" in i for i in items)
    assert not any("No automated test suite" in i for i in items)


def test_not_verified_is_short_when_everything_ran() -> None:
    ci = {
        "checks": [
            {"name": "test", "kind": "test", "status": "passed"},
            {"name": "build", "kind": "build", "status": "passed"},
            {"name": "e2e", "kind": "runtime", "status": "passed"},
        ]
    }
    assert not_verified(ci, ProjectPipelineInfo(status="success", pipeline_id=1)) == []


def _ci_with_build(status: str | None) -> dict[str, object]:
    checks = [{"name": "test", "kind": "test", "status": "passed"}]
    if status is not None:
        checks.append({"name": "build", "kind": "build", "status": status})
    return {"checks": checks}


def test_a_failed_optional_build_is_said_as_such() -> None:
    items = not_verified(_ci_with_build("failed"), None)
    assert any("The build check failed" in i for i in items)
    assert not any("No build of the deliverable" in i for i in items)

    for status, expected in (
        ("failed", "failed"),
        ("timed_out", "failed"),
        ("passed", "passed"),
        ("skipped", "not_run"),
        (None, "not_run"),
    ):
        assert build_status(_ci_with_build(status)) == expected


def test_the_summary_names_a_build_that_was_not_shown_to_work() -> None:
    assert "Not verified: the build check failed" in build_mr_description(_data(build="failed"))
    assert "Not verified: no build check ran" in build_mr_description(_data(build="not_run"))
    assert "**Build**" not in build_mr_description(_data(build="passed"))


def test_not_verified_appears_in_the_description() -> None:
    text = build_mr_description(_data(not_verified=["The application was not run."]))
    assert "**Not verified**" in text
    assert "- The application was not run." in text


def test_file_change_without_marking_keeps_the_old_table() -> None:
    text = build_mr_description(_data(changed_files=[FileChange("a.py", "added", 1, 0)]))
    assert "Last iteration" not in text


# -- the service reads the pipeline -------------------------------------------------------------


def test_the_service_shows_the_project_pipeline(db) -> None:  # noqa: F811
    world = review_world(db)
    service, gitlab = make_service(db)
    gitlab.pipeline = PipelineApiInfo(
        pipeline_id=42,
        status="failed",
        sha=None,
        source="push",
        web_url=None,
        jobs=(PipelineJobApiInfo("build-apk", "build", "failed"),),
    )
    service.create(world.workflow_id)
    (call,) = gitlab.create_calls
    assert "| **Project pipeline** | ❌ Failed |" in call["description"]
    assert "| build-apk | ❌ Failed |" in call["description"]


def test_no_pipeline_and_an_unreadable_pipeline_do_not_block_the_mr(db) -> None:  # noqa: F811
    world = review_world(db)
    service, gitlab = make_service(db)
    gitlab.fail["pipeline"] = [NetworkError("no route to host")]
    service.create(world.workflow_id)
    (call,) = gitlab.create_calls
    assert "Project pipeline** | ➖ Not read" in call["description"]
    assert "GitLab said:" in call["description"]
