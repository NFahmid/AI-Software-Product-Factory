"""The two read-only calls the Draft MR gate uses: a branch compared to its target, and the open
MRs of a source branch (any target). Both use the read credential only."""

from __future__ import annotations

from gtaf_factory.integrations.gitlab.api_client import MrApiInfo
from gtaf_factory.integrations.gitlab.errors import FailureCategory

from .test_service_git_flow import expect

BRANCH = "ai-factory/US-001-reading-schedule"


def test_a_branch_ahead_of_its_target_is_reported_with_its_head(service, fake_gitlab):
    fake_gitlab.commits_ahead = 3

    ready = service.compare_branch_to_target("wf-1", BRANCH, "main")

    assert ready.source_exists and ready.commits_ahead == 3
    assert ready.head_sha == "a" * 40
    assert (ready.source_branch, ready.target_branch) == (BRANCH, "main")
    assert "compare_branches" in " ".join(fake_gitlab.calls)
    assert not [
        c
        for c in fake_gitlab.calls
        if c.startswith(("write.", "mr.")) and "get_current_user" not in c
    ]


def test_a_branch_with_no_commits_ahead_is_reported_as_such(service, fake_gitlab):
    fake_gitlab.commits_ahead = 0

    ready = service.compare_branch_to_target("wf-1", BRANCH, "main")

    assert ready.source_exists and ready.commits_ahead == 0


def test_a_missing_source_branch_is_a_result_not_an_error(service, fake_gitlab):
    # The fake's 404 hits the read credential's branch lookup. (Verification of the repository
    # is cached by then, so only the source lookup fails.)
    service.verify_repository("wf-1")
    fake_gitlab.missing_base = True

    ready = service.compare_branch_to_target("wf-1", BRANCH, "main")

    assert not ready.source_exists and ready.commits_ahead == 0 and ready.head_sha is None


def test_a_malformed_branch_is_refused_before_any_call(service):
    expect(
        FailureCategory.INVALID_INPUT,
        service.compare_branch_to_target,
        "wf-1",
        "bad branch",
        "main",
    )
    expect(FailureCategory.INVALID_INPUT, service.find_open_mrs_for_branch, "wf-1", "-x")


def test_open_mrs_of_a_branch_are_found_whatever_they_target(service, fake_gitlab):
    fake_gitlab.existing_mrs.append(
        MrApiInfo(
            iid=3,
            web_url="https://gitlab.example.com/group/proj/-/merge_requests/3",
            state="opened",
            draft=True,
            source_branch=BRANCH,
            target_branch="develop",
            title="Draft: x",
            description_length=4,
        )
    )

    found = service.find_open_mrs_for_branch("wf-1", BRANCH)

    assert [(m.iid, m.target_branch) for m in found] == [(3, "develop")]
    assert service.find_open_mrs_for_branch("wf-1", "ai-factory/US-002-other") == []
