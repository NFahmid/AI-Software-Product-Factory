from __future__ import annotations

import json

import pytest
import requests
import responses
from pydantic import SecretStr

from gtaf_factory.integrations.gitlab.api_client import (
    GitLabApiClient,
    parse_retry_after,
)
from gtaf_factory.integrations.gitlab.errors import FailureCategory, GitLabIntegrationError
from gtaf_factory.policy_engine import RetrySpec
from tests.integrations.gitlab.unit.conftest import READ_TOKEN

BASE = "https://gitlab.example.com/api/v4"
USER = {"id": 5, "username": "bot", "name": "Bot"}


BACKOFF_CAP_SECONDS = 30.0


def retry_policy(retries: int):
    """A retry policy (as the PolicyEngine supplies it) allowing ``retries`` retries."""
    spec = RetrySpec(
        max_attempts=retries + 1,
        backoff_base_seconds=1.0,
        backoff_factor=2.0,
        backoff_max_seconds=BACKOFF_CAP_SECONDS,
        jitter=True,
        honor_retry_after=True,
    )
    return lambda category: spec


def make_client(retries: int = 3, **kw):
    sleeps: list[float] = []
    client = GitLabApiClient(
        url="https://gitlab.example.com",
        token=SecretStr(READ_TOKEN),
        role="read",
        timeout_seconds=7,
        retry_for=retry_policy(retries),
        sleep=sleeps.append,
        rng=lambda: 1.0,  # deterministic: full delay, no jitter reduction
        **kw,
    )
    return client, sleeps


@responses.activate
def test_success_and_timeout_and_token_header():
    responses.get(f"{BASE}/user", json=USER)
    client, _ = make_client()
    user = client.get_current_user()
    assert (user.id, user.username) == (5, "bot")
    request = responses.calls[0].request
    assert request.headers["PRIVATE-TOKEN"] == READ_TOKEN
    assert request.req_kwargs["timeout"] == 7


@pytest.mark.parametrize(
    ("status", "category"),
    [
        (401, FailureCategory.GITLAB_AUTH_FAILURE),
        (403, FailureCategory.PERMISSION_DENIED),
        (404, FailureCategory.REPOSITORY_NOT_FOUND),
        (409, FailureCategory.GIT_CONFLICT),
        (422, FailureCategory.INVALID_INPUT),
        (418, FailureCategory.GIT_COMMAND_FAILED),
    ],
)
@responses.activate
def test_non_retryable_statuses_are_translated_and_not_retried(status, category):
    responses.get(f"{BASE}/projects/g%2Fp", json={"message": "nope"}, status=status)
    client, sleeps = make_client()
    with pytest.raises(GitLabIntegrationError) as exc:
        client.get_project("g/p")
    assert exc.value.category is category and not exc.value.retryable
    assert len(responses.calls) == 1 and sleeps == []


@pytest.mark.parametrize("status", [500, 502, 503, 504])
@responses.activate
def test_5xx_retried_then_network_error(status):
    responses.get(f"{BASE}/user", status=status, json={"message": "x"})
    client, sleeps = make_client(retries=3)
    with pytest.raises(GitLabIntegrationError) as exc:
        client.get_current_user()
    assert exc.value.category is FailureCategory.NETWORK_ERROR and exc.value.retryable
    assert len(responses.calls) == 4  # 1 attempt + 3 retries
    assert sleeps == [1.0, 2.0, 4.0]  # exponential


@responses.activate
def test_recovers_after_transient_failure():
    responses.get(f"{BASE}/user", status=503)
    responses.get(f"{BASE}/user", json=USER)
    client, sleeps = make_client()
    assert client.get_current_user().id == 5
    assert len(sleeps) == 1


@responses.activate
def test_timeout_is_retried_and_mapped():
    responses.get(f"{BASE}/user", body=requests.exceptions.ReadTimeout("slow"))
    client, sleeps = make_client(retries=2)
    with pytest.raises(GitLabIntegrationError) as exc:
        client.get_current_user()
    assert exc.value.category is FailureCategory.TIMEOUT and exc.value.retryable
    assert len(responses.calls) == 3 and len(sleeps) == 2


@responses.activate
def test_connection_error_is_retried_and_mapped():
    responses.get(f"{BASE}/user", body=requests.exceptions.ConnectionError("dns"))
    client, sleeps = make_client(retries=1)
    with pytest.raises(GitLabIntegrationError) as exc:
        client.get_current_user()
    assert exc.value.category is FailureCategory.NETWORK_ERROR
    assert len(responses.calls) == 2


@responses.activate
def test_429_honours_retry_after_then_succeeds():
    responses.get(f"{BASE}/user", status=429, headers={"Retry-After": "7"}, json={})
    responses.get(f"{BASE}/user", json=USER)
    client, sleeps = make_client()
    assert client.get_current_user().id == 5
    assert sleeps == [7.0]
    # python-gitlab's own sleep/retry is disabled: exactly one request per attempt.
    assert len(responses.calls) == 2


@responses.activate
def test_429_without_retry_after_uses_backoff():
    responses.get(f"{BASE}/user", status=429, json={})
    client, sleeps = make_client(retries=2)
    with pytest.raises(GitLabIntegrationError) as exc:
        client.get_current_user()
    assert exc.value.category is FailureCategory.RATE_LIMITED and exc.value.retryable
    assert sleeps == [1.0, 2.0]


@responses.activate
def test_429_with_huge_retry_after_fails_fast():
    responses.get(f"{BASE}/user", status=429, headers={"Retry-After": "3600"}, json={})
    client, sleeps = make_client()
    with pytest.raises(GitLabIntegrationError) as exc:
        client.get_current_user()
    assert exc.value.category is FailureCategory.RATE_LIMITED
    assert exc.value.details["retry_after_seconds"] == 3600
    assert sleeps == [] and len(responses.calls) == 1
    assert 3600 > BACKOFF_CAP_SECONDS  # Retry-After beyond the policy's max backoff


@responses.activate
def test_backoff_is_bounded():
    responses.get(f"{BASE}/user", status=500, json={})
    client, sleeps = make_client(retries=9)  # the policy caps max_attempts at 10
    with pytest.raises(GitLabIntegrationError):
        client.get_current_user()
    assert max(sleeps) <= BACKOFF_CAP_SECONDS
    assert sleeps[:6] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]


def test_jitter_is_within_bounds():
    for r in (0.0, 0.5, 1.0):
        sleeps: list[float] = []
        client = GitLabApiClient(
            url="https://gitlab.example.com",
            token=SecretStr(READ_TOKEN),
            role="read",
            timeout_seconds=30,
            retry_for=retry_policy(1),
            sleep=sleeps.append,
            rng=lambda r=r: r,
        )
        with responses.RequestsMock() as rsps:
            rsps.get(f"{BASE}/user", status=500, json={})
            with pytest.raises(GitLabIntegrationError):
                client.get_current_user()
        assert 0.5 <= sleeps[0] <= 1.0


def test_parse_retry_after():
    assert parse_retry_after("5") == 5.0
    assert parse_retry_after("0") == 0.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("garbage") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0  # past date


@responses.activate
def test_errors_never_contain_the_token():
    responses.get(f"{BASE}/user", status=401, json={"message": f"bad token {READ_TOKEN}"})
    client, _ = make_client()
    with pytest.raises(GitLabIntegrationError) as exc:
        client.get_current_user()
    assert READ_TOKEN not in str(exc.value) + json.dumps(exc.value.details)


@responses.activate
def test_get_project_parses_payload():
    responses.get(
        f"{BASE}/projects/g%2Fp",
        json={
            "id": 42,
            "path_with_namespace": "g/p",
            "name": "p",
            "description": None,
            "default_branch": "main",
            "http_url_to_repo": "https://gitlab.example.com/g/p.git",
            "web_url": "https://gitlab.example.com/g/p",
            "visibility": "private",
            "last_activity_at": "2026-01-02T03:04:05.000Z",
            "permissions": {"project_access": {"access_level": 30}, "group_access": None},
        },
    )
    client, _ = make_client()
    project = client.get_project("g/p")
    assert project.id == 42 and project.permission_level == 30
    assert project.last_activity_at is not None


@responses.activate
def test_access_level_from_members_api():
    responses.get(f"{BASE}/projects/42/members/all/5", json={"id": 5, "access_level": 40})
    client, _ = make_client()
    level = client.get_access_level(42, 5)
    assert (level.level, level.source) == (40, "members_api")


@responses.activate
def test_access_level_falls_back_to_project_permissions():
    responses.get(f"{BASE}/projects/42/members/all/5", status=404, json={})
    responses.get(
        f"{BASE}/projects/42",
        json={
            "id": 42,
            "permissions": {"project_access": None, "group_access": {"access_level": 30}},
        },
    )
    client, _ = make_client()
    level = client.get_access_level(42, 5)
    assert (level.level, level.source) == (30, "project_permissions")


@responses.activate
def test_access_level_unknown_is_zero():
    responses.get(f"{BASE}/projects/42/members/all/5", status=403, json={})
    responses.get(f"{BASE}/projects/42", json={"id": 42})
    client, _ = make_client()
    assert client.get_access_level(42, 5).level == 0


@responses.activate
def test_protected_branches_403_surfaces_as_permission_denied():
    responses.get(f"{BASE}/projects/42/protected_branches", status=403, json={})
    client, _ = make_client()
    with pytest.raises(GitLabIntegrationError) as exc:
        client.list_protected_branches(42)
    assert exc.value.category is FailureCategory.PERMISSION_DENIED


@responses.activate
def test_get_branch_reads_protected_flag():
    responses.get(
        f"{BASE}/projects/42/repository/branches/release%2F1",
        json={"name": "release/1", "protected": True, "commit": {"id": "a" * 40}},
    )
    client, _ = make_client()
    branch = client.get_branch(42, "release/1")
    assert branch.protected and branch.commit_sha == "a" * 40


MR_JSON = {
    "iid": 3,
    "web_url": "https://gitlab.example.com/g/p/-/merge_requests/3",
    "state": "opened",
    "draft": True,
    "source_branch": "ai-factory/US-001-x",
    "target_branch": "main",
    "title": "Draft: t",
    "description": "abc",
}


@responses.activate
def test_create_mr_payload_has_no_auto_merge_and_removes_source_branch():
    responses.post(f"{BASE}/projects/42/merge_requests", json=MR_JSON, status=201)
    client, _ = make_client()
    mr = client.create_mr(
        42,
        source_branch="ai-factory/US-001-x",
        target_branch="main",
        title="Draft: t",
        description="abc",
    )
    body = json.loads(responses.calls[0].request.body)
    assert body["remove_source_branch"] is True
    assert not any("merge_when" in k or "auto" in k or "squash" in k for k in body)
    assert mr.iid == 3 and mr.draft and mr.description_length == 3


@responses.activate
def test_create_mr_reconciles_instead_of_duplicating_after_timeout():
    responses.post(f"{BASE}/projects/42/merge_requests", body=requests.exceptions.ReadTimeout("x"))
    responses.get(f"{BASE}/projects/42/merge_requests", json=[MR_JSON])
    client, _ = make_client()
    mr = client.create_mr(
        42,
        source_branch="ai-factory/US-001-x",
        target_branch="main",
        title="Draft: t",
        description="abc",
    )
    assert mr.iid == 3
    posts = [c for c in responses.calls if c.request.method == "POST"]
    assert len(posts) == 1  # the timed-out POST was not blindly repeated


@responses.activate
def test_create_mr_409_is_conflict_and_not_retried():
    responses.post(f"{BASE}/projects/42/merge_requests", status=409, json={"message": "exists"})
    client, sleeps = make_client()
    with pytest.raises(GitLabIntegrationError) as exc:
        client.create_mr(42, source_branch="a", target_branch="b", title="t", description="")
    assert exc.value.category is FailureCategory.GIT_CONFLICT and sleeps == []


@responses.activate
def test_find_open_mrs_and_get_mr():
    responses.get(f"{BASE}/projects/42/merge_requests", json=[MR_JSON])
    responses.get(
        f"{BASE}/projects/42/merge_requests/3",
        json={**MR_JSON, "draft": False, "work_in_progress": True},
    )
    client, _ = make_client()
    assert client.find_open_mrs(42, "ai-factory/US-001-x", "main")[0].iid == 3
    assert client.get_mr(42, 3).draft is True  # legacy work_in_progress flag honoured


@responses.activate
def test_compare_diff_reads_from_the_merge_base_without_a_clone():
    base_sha, head_sha = "b" * 40, "c" * 40
    responses.get(
        f"{BASE}/projects/42/repository/merge_base",
        json={"id": base_sha},
    )
    responses.get(
        f"{BASE}/projects/42/repository/compare",
        json={
            "commit": {"id": head_sha},
            "diffs": [
                {
                    "old_path": "a.py",
                    "new_path": "a.py",
                    "diff": "@@ -1 +1 @@\n-x = 1\n+x = 2\n",
                },
                {"old_path": "big.json", "new_path": "big.json", "diff": "", "too_large": True},
            ],
        },
    )
    client, _ = make_client()

    result = client.compare_diff(42, "main", head_sha)

    assert (result.base_sha, result.head_sha) == (base_sha, head_sha)
    assert [d.new_path for d in result.diffs] == ["a.py", "big.json"]
    assert result.diffs[1].too_large is True
    compare_call = responses.calls[-1].request
    assert f"from={base_sha}" in compare_call.url and f"to={head_sha}" in compare_call.url


@responses.activate
def test_read_file_returns_the_raw_bytes_at_a_commit():
    responses.get(
        f"{BASE}/projects/42/repository/files/src%2Fa.py/raw",
        body=b"x = 2\n",
    )
    client, _ = make_client()

    assert client.read_file(42, "src/a.py", "c" * 40) == b"x = 2\n"
    assert "ref=" + "c" * 40 in responses.calls[-1].request.url
