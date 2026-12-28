"""Offline tests for the read-only protection audit helper (no network: httpx MockTransport)."""

from __future__ import annotations

import ast
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from tests.e2e.helpers import protection_audit as pa
from tests.e2e.helpers.protection_audit import AuditError, ReadOnlyGitLab, audit_branch, gate

TOKEN = "canary-t-protection-audit-token"
BOT = 777
PROJECT = "group%2Fproj"
MAINTAINERS = {"access_level": 40, "access_level_description": "Maintainers"}
NO_ONE = {"access_level": 0, "access_level_description": "No one"}
DEVELOPERS = {"access_level": 30, "access_level_description": "Developers + Maintainers"}

Routes = dict[str, tuple[int, Any]]


def make_api(routes: Routes, methods: list[str] | None = None) -> ReadOnlyGitLab:
    def handler(request: httpx.Request) -> httpx.Response:
        if methods is not None:
            methods.append(request.method)
        assert request.headers.get("PRIVATE-TOKEN") == TOKEN
        path = request.url.raw_path.decode().split("?", 1)[0].removeprefix("/api/v4")
        status, body = routes.get(path, (404, {"message": "404 Not Found"}))
        return httpx.Response(status, json=body)

    return ReadOnlyGitLab(
        "https://gitlab.example.com",
        SecretStr(TOKEN),
        "group/proj",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def branch_route(name: str, **overrides: Any) -> tuple[str, tuple[int, Any]]:
    body = {
        "name": name,
        "protected": True,
        "can_push": False,
        "developers_can_push": False,
        "developers_can_merge": False,
        "commit": {"id": "a" * 40},
        **overrides,
    }
    encoded = name.replace("/", "%2F")
    return f"/projects/{PROJECT}/repository/branches/{encoded}", (200, body)


def rules_route(*rules: dict[str, Any]) -> tuple[str, tuple[int, Any]]:
    return f"/projects/{PROJECT}/protected_branches", (200, list(rules))


def rule(name: str, push: list[Any], merge: list[Any], force: bool = False) -> dict[str, Any]:
    return {
        "name": name,
        "push_access_levels": push,
        "merge_access_levels": merge,
        "allow_force_push": force,
    }


def routes(*items: tuple[str, tuple[int, Any]]) -> Routes:
    return dict(items)


# ----- GET only ----------------------------------------------------------------------------


def test_module_source_only_ever_calls_get() -> None:
    source = Path(pa.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"post", "put", "patch", "delete", "request", "send", "stream", "head", "options"}
    calls = [
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    assert not forbidden & set(calls)
    http_calls = [
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "_http"
    ]
    assert http_calls == ["get"]
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert f'"{method}"' not in source and f"'{method}'" not in source


def test_every_public_read_issues_get_only() -> None:
    methods: list[str] = []
    api = make_api({}, methods)
    calls: list[Callable[[], Any]] = [
        api.project,
        lambda: api.branch("main"),
        api.branch_names,
        lambda: api.protected_branch("main"),
        api.protected_branches,
        lambda: api.group_member(1, BOT),
        api.approval_rules,
        lambda: api.open_merge_requests("ai-factory/US-900001-x"),
        lambda: api.merge_request(1),
        lambda: api.pipelines_for_ref("main"),
        lambda: api.merge_request_pipelines(1),
        lambda: api.pipeline_jobs(1),
    ]
    for call in calls:
        call()
    assert methods and set(methods) == {"GET"}


def test_names_with_slashes_are_url_encoded() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        return httpx.Response(404, json={})

    api = ReadOnlyGitLab(
        "https://gitlab.example.com",
        SecretStr(TOKEN),
        "group/proj",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    api.branch("hotfix/seo-page-loader")
    assert seen == [f"/api/v4/projects/{PROJECT}/repository/branches/hotfix%2Fseo-page-loader"]


@pytest.mark.parametrize("status", [401, 500])
def test_errors_never_carry_the_token(status: int) -> None:
    api = make_api({f"/projects/{PROJECT}": (status, {"token": TOKEN})})
    with pytest.raises(AuditError) as error:
        api.project()
    assert TOKEN not in str(error.value)


# ----- the gate ----------------------------------------------------------------------------


def test_protected_branch_with_bot_excluded_passes() -> None:
    api = make_api(
        routes(branch_route("main"), rules_route(rule("main", [MAINTAINERS], [MAINTAINERS])))
    )
    audit = audit_branch(api, "main", BOT)
    assert audit.verdict == "PASSED", audit.to_dict()
    assert audit.to_dict()["who_may_push"] == ["Maintainers"]
    assert gate([audit]) == "PASSED"


def test_unprotected_branch_fails() -> None:
    api = make_api(routes(branch_route("dev", protected=False)))
    audit = audit_branch(api, "dev", BOT)
    assert audit.verdict == "FAILED"
    assert "branch is not protected" in audit.failures


def test_missing_branch_fails() -> None:
    audit = audit_branch(make_api({}), "dev", BOT)
    assert audit.verdict == "FAILED"
    assert audit.failures == ["branch not found"]


@pytest.mark.parametrize("where", ["push", "merge"])
def test_developer_role_allowed_fails(where: str) -> None:
    push = [DEVELOPERS] if where == "push" else [MAINTAINERS]
    merge = [DEVELOPERS] if where == "merge" else [MAINTAINERS]
    api = make_api(routes(branch_route("main"), rules_route(rule("main", push, merge))))
    audit = audit_branch(api, "main", BOT)
    assert audit.verdict == "FAILED"
    assert any("includes Developers" in f and where in f for f in audit.failures)


@pytest.mark.parametrize("where", ["push", "merge"])
def test_bot_user_allowed_fails(where: str) -> None:
    entry = {"access_level": 40, "user_id": BOT, "access_level_description": "the bot"}
    push = [MAINTAINERS, entry] if where == "push" else [MAINTAINERS]
    merge = [MAINTAINERS, entry] if where == "merge" else [MAINTAINERS]
    api = make_api(routes(branch_route("main"), rules_route(rule("main", push, merge))))
    audit = audit_branch(api, "main", BOT)
    assert audit.verdict == "FAILED"
    assert f"the bot user is allowed to {where}" in audit.failures


def test_branch_api_can_push_true_fails_even_if_rules_look_fine() -> None:
    api = make_api(
        routes(
            branch_route("main", can_push=True),
            rules_route(rule("main", [MAINTAINERS], [MAINTAINERS])),
        )
    )
    assert audit_branch(api, "main", BOT).verdict == "FAILED"


def test_wildcard_rule_is_found_and_most_permissive_rule_counts() -> None:
    api = make_api(
        routes(
            branch_route("hotfix/seo-page-loader"),
            rules_route(
                rule("hotfix/seo-page-loader", [MAINTAINERS], [MAINTAINERS]),
                rule("hotfix/*", [DEVELOPERS], [MAINTAINERS]),
                rule("release/*", [DEVELOPERS], [DEVELOPERS]),
            ),
        )
    )
    audit = audit_branch(api, "hotfix/seo-page-loader", BOT)
    assert audit.rule_names == ["hotfix/seo-page-loader", "hotfix/*"]
    assert audit.verdict == "FAILED"


def test_no_one_and_maintainer_entries_pass_and_force_push_is_reported() -> None:
    api = make_api(
        routes(branch_route("main"), rules_route(rule("main", [NO_ONE], [MAINTAINERS], True)))
    )
    audit = audit_branch(api, "main", BOT)
    assert audit.verdict == "PASSED"
    assert audit.allow_force_push is True


def test_uninterpretable_entries_are_inconclusive():
    for push in [
        [{"access_level_description": "?"}],  # no level, no ids
        [{"access_level": 35, "access_level_description": "custom"}],  # unknown level
        "not-a-list",
        [],  # hidden by tier
    ]:
        merge = [] if push == [] else [MAINTAINERS]
        api = make_api(routes(branch_route("main"), rules_route(rule("main", push, merge))))
        assert audit_branch(api, "main", BOT).verdict == "INCONCLUSIVE"


def test_rules_not_readable_by_the_bot_is_inconclusive() -> None:
    api = make_api(
        routes(
            branch_route("main"),
            (f"/projects/{PROJECT}/protected_branches", (403, {})),
            (f"/projects/{PROJECT}/protected_branches/main", (403, {})),
        )
    )
    audit = audit_branch(api, "main", BOT)
    assert audit.verdict == "INCONCLUSIVE"
    assert "not readable" in audit.unclear[0]


def test_protected_but_no_visible_rule_is_inconclusive() -> None:
    api = make_api(routes(branch_route("main"), rules_route(rule("other", [NO_ONE], [NO_ONE]))))
    assert audit_branch(api, "main", BOT).verdict == "INCONCLUSIVE"


@pytest.mark.parametrize(
    ("status", "verdict"), [(404, "PASSED"), (200, "FAILED"), (403, "INCONCLUSIVE")]
)
def test_group_entries_check_bot_membership(status: int, verdict: str) -> None:
    group = {"access_level": 40, "group_id": 5, "access_level_description": "a group"}
    api = make_api(
        routes(
            branch_route("main"),
            rules_route(rule("main", [MAINTAINERS, group], [MAINTAINERS])),
            (f"/groups/5/members/all/{BOT}", (status, {"id": BOT})),
        )
    )
    assert audit_branch(api, "main", BOT).verdict == verdict


def test_gate_combines_verdicts() -> None:
    ok = pa.BranchProtection("a")
    unclear = pa.BranchProtection("b", unclear=["?"])
    failed = pa.BranchProtection("c", failures=["x"])
    assert gate([ok]) == "PASSED"
    assert gate([ok, unclear]) == "INCONCLUSIVE"
    assert gate([ok, unclear, failed]) == "FAILED"
    assert gate([]) == "FAILED"


def test_merge_request_flags_detects_automatic_merge() -> None:
    flags = pa.merge_request_flags(
        {"iid": 3, "state": "opened", "draft": True, "merge_when_pipeline_succeeds": True}
    )
    assert flags == {
        "iid": 3,
        "state": "opened",
        "draft": True,
        "auto_merge": True,
        "web_url": None,
    }


def test_audit_report_is_json_and_token_free() -> None:
    api = make_api(
        routes(branch_route("main"), rules_route(rule("main", [MAINTAINERS], [MAINTAINERS])))
    )
    text = json.dumps(audit_branch(api, "main", BOT).to_dict())
    assert TOKEN not in text
