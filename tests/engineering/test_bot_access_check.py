"""Offline tests for ``devtools.bot_access_check`` (no network, no Docker).

The real ``GitLabService`` runs real git against a local bare "remote"; GitLab's REST API
is replaced by fakes. Phase-2 refusal tests use factories that fail on any use, proving
every refusal happens before anything could touch the network.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from devtools import bot_access_check as bac
from devtools.bot_access_check import (
    EXIT_FAIL,
    EXIT_PASS,
    EXIT_REFUSED,
    EXIT_SECRET,
    BotCheckSettings,
    Deps,
    StepFailed,
    compare_shas,
    guarded_push,
)
from gtaf_factory.engineering.report import CollectingAuditSink
from gtaf_factory.integrations.gitlab.api_client import ApiUser, GitLabClients
from gtaf_factory.integrations.gitlab.git_runner import GitRunner
from gtaf_factory.integrations.gitlab.service import GitLabService
from tests.e2e.helpers.protection_audit import ApiResult
from tests.engineering.conftest import BareBackedApi, Env, heads
from tests.integrations.gitlab.unit.conftest import ALL_TOKENS, git, make_settings
from tests.policy_support import make_engine

BOT_ID = 777
NEVER_TOUCH = "main,dev,release/*"
MAINTAINERS = {"access_level": 40, "access_level_description": "Maintainers"}


class NetworkUsed(AssertionError):
    pass


def _forbidden() -> Any:
    raise NetworkUsed("a network-capable component was created")


# ----- phase-2 refusals (before any network call) ------------------------------------------


def make_plan(tmp_path: Path, **overrides: Any) -> Path:
    plan: dict[str, Any] = {
        "schema": bac.PLAN_SCHEMA,
        "created_at": datetime.now(UTC).isoformat(),
        "gate": "PASSED",
        "requires_explicit_decision": False,
        "decision_reasons": [],
        "run_id": "0123456789",
        "story_id": "US-912345",
        "workflow_id": "botcheck-0123456789",
        "gitlab_host": "gitlab.example.com",
        "target_project": "group/proj",
        "project_path": "group/proj",
        "project_id": 42,
        "base_branch": "dev",
        "base_sha": "b" * 40,
        "default_branch": "main",
        "never_touch": NEVER_TOUCH.split(","),
        "protected_branches": ["main", "master", "dev"],
        "baseline_shas": {name: "a" * 40 for name in NEVER_TOUCH.split(",")},
        "existing_branches": ["main", "dev"],
        "bot": {"user_id": BOT_ID, "username": "factory-bot"},
        "proposed_branch": "ai-factory/US-912345-bot-access-check",
        "proposed_file": "ai-factory-smoke/bot-access-check-0123456789.txt",
        "merge_request": {"title": bac.MR_TITLE, "target_branch": "dev"},
    }
    plan.update(overrides)
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan), encoding="utf-8")
    return path


def offline_deps(tmp_path: Path, *, never_touch: str = NEVER_TOUCH, **settings: Any) -> Deps:
    return Deps(
        settings=make_settings(tmp_path, **settings),
        check=BotCheckSettings(
            _env_file=None,  # type: ignore[call-arg]
            bot_check_never_touch=never_touch,
            bot_check_report_dir=str(tmp_path / "reports"),
        ),
        engine=make_engine(),
        service_factory=_forbidden,
        audit_api_factory=_forbidden,
        workspaces=_forbidden,  # type: ignore[arg-type]
        out=lambda _line: None,
    )


def test_write_refuses_before_any_network_call(tmp_path, capsys):
    for plan_overrides, settings, flags, message in [
        ({}, {}, {"confirm": False}, "--confirm"),
        ({"created_at": (datetime.now(UTC) - timedelta(minutes=61)).isoformat()}, {}, {}, "older"),
        ({"created_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}, {}, {}, "future"),
        ({"target_project": "other/proj"}, {}, {}, "GITLAB_TARGET_PROJECT"),
        ({}, {"gitlab_base_branch": "main"}, {}, "GITLAB_BASE_BRANCH"),
        ({"gitlab_host": "gitlab.com"}, {}, {}, "GITLAB_URL"),
        ({"proposed_branch": "feature/US-912345-bot-access-check"}, {}, {}, "proposed branch"),
        ({"proposed_branch": "main"}, {}, {}, "proposed branch"),
        ({"proposed_branch": "ai-factory/US-912345-other"}, {}, {}, "proposed branch"),
        ({"gate": "FAILED"}, {}, {}, "passed protection gate"),
        ({"gate": "INCONCLUSIVE"}, {}, {}, "passed protection gate"),
        ({"requires_explicit_decision": True}, {}, {}, "REQUIRES_EXPLICIT_DECISION"),
        ({"schema": "something-else"}, {}, {}, "not a bot-access-check plan"),
        ({"proposed_file": "../escape.txt"}, {}, {}, "proposed file"),
        ({"baseline_shas": {"main": "a" * 40}}, {}, {}, "baseline"),
    ]:
        lines: list[str] = []
        deps = offline_deps(tmp_path, **settings)
        deps.out = lines.append
        plan = make_plan(tmp_path, **plan_overrides)
        code = bac.run_write(
            deps,
            plan,
            confirm=flags.get("confirm", True),
            accept_ci_risk=flags.get("accept_ci_risk", False),
        )
        assert code == EXIT_REFUSED
        assert message in lines[0], lines
        assert lines[0].startswith("REFUSED (nothing was contacted)")
        assert not (tmp_path / "reports").exists()


def test_write_refuses_without_a_plan_file(tmp_path: Path) -> None:
    deps = offline_deps(tmp_path)
    assert bac.run_write(deps, tmp_path / "missing.json", confirm=True, accept_ci_risk=False) == (
        EXIT_REFUSED
    )
    assert bac.run_write(deps, None, confirm=True, accept_ci_risk=False) == EXIT_REFUSED


def test_write_refuses_a_branch_listed_in_never_touch(tmp_path: Path) -> None:
    branch = "ai-factory/US-912345-bot-access-check"
    deps = offline_deps(tmp_path, never_touch=f"{NEVER_TOUCH},{branch}")
    plan = make_plan(
        tmp_path, baseline_shas={n: "a" * 40 for n in [*NEVER_TOUCH.split(","), branch]}
    )
    lines: list[str] = []
    deps.out = lines.append
    assert bac.run_write(deps, plan, confirm=True, accept_ci_risk=False) == EXIT_REFUSED
    assert "NEVER_TOUCH" in lines[0]


def test_accept_ci_risk_flag_is_the_only_way_past_a_decision_plan(tmp_path: Path) -> None:
    deps = offline_deps(tmp_path)
    plan = make_plan(tmp_path, requires_explicit_decision=True)
    assert bac.run_write(deps, plan, confirm=True, accept_ci_risk=False) == EXIT_REFUSED
    # With the flag the refusal checks pass and the run proceeds to its first network use,
    # which the forbidden factory turns into a failed W0 step.
    assert bac.run_write(deps, plan, confirm=True, accept_ci_risk=True) == EXIT_FAIL


# ----- SHA comparison -------------------------------------------------------------------------


def test_compare_shas() -> None:
    base = {"main": "a" * 40, "dev": "b" * 40}
    assert compare_shas(base, dict(base)) == []
    moved = compare_shas(base, {"main": "a" * 40, "dev": "c" * 40})
    assert moved == [f"dev: {'b' * 40} -> {'c' * 40}"]
    assert compare_shas(base, {"main": "a" * 40}) == [f"dev: {'b' * 40} -> None"]
    assert compare_shas(base, {**base, "x": "d" * 40}) == ["x: not in the baseline"]


# ----- pre-push guard against a local bare repository -------------------------------------


@pytest.mark.parametrize("name", ["main", "dev", "hotfix/x", "feature/x", "US-912345-no-prefix"])
def test_push_from_a_wrong_branch_is_refused_by_our_code(env: Env, name: str) -> None:
    git(env.bare, "branch", "dev", "main")
    before = heads(env.bare)
    with env.workspaces.create("wf-guard", f"r{abs(hash(name)) % 10**8}") as workspace:
        env.gitlab.clone_repository(workspace)
        if name != "main":
            git(workspace.repo_path, "checkout", "-b", name)
        (workspace.repo_path / "x.txt").write_text("x\n", encoding="utf-8")
        git(workspace.repo_path, "add", "-A")
        git(workspace.repo_path, "commit", "-m", "x")
        for expected in (name, "ai-factory/US-912345-bot-access-check"):
            with pytest.raises(StepFailed):
                guarded_push(
                    env.gitlab,
                    workspace,
                    expected_branch=expected,
                    never_touch=NEVER_TOUCH.split(","),
                    engine=env.engine,
                    base_branch="main",
                )
    assert heads(env.bare) == before


def test_detached_head_is_refused(env: Env) -> None:
    with env.workspaces.create("wf-guard", "detached") as workspace:
        env.gitlab.clone_repository(workspace)
        git(workspace.repo_path, "checkout", "--detach")
        with pytest.raises(StepFailed, match="detached"):
            bac.assert_safe_to_push(
                workspace,
                expected_branch="ai-factory/US-912345-bot-access-check",
                never_touch=["main"],
                engine=env.engine,
                base_branch="main",
            )


# ----- full offline run: read phase, then write phase ------------------------------------------


class SameUserApi(BareBackedApi):
    def get_current_user(self) -> ApiUser:
        return ApiUser(id=BOT_ID, username="factory-bot", name="Factory Bot")


class FakeAudit:
    """GET-only helper stand-in backed by the bare repository and the fake GitLab state."""

    def __init__(self, env: Env, *, protected: bool = True, creator_id: int = 1) -> None:
        self.env = env
        self.protected = protected
        self.creator_id = creator_id
        self.approval_rules_result = ApiResult(403)

    def project(self) -> ApiResult:
        return ApiResult(
            200,
            {
                "id": 42,
                "creator_id": self.creator_id,
                "visibility": "private",
                "auto_devops_enabled": False,
                "ci_config_path": None,
            },
        )

    def branch(self, name: str) -> ApiResult:
        sha = heads(self.env.bare).get(name)
        if sha is None:
            return ApiResult(404)
        protected = self.protected and not name.startswith("ai-factory/")
        return ApiResult(
            200,
            {
                "name": name,
                "protected": protected,
                "can_push": not protected,
                "developers_can_push": False,
                "developers_can_merge": False,
                "commit": {"id": sha},
            },
        )

    def protected_branches(self) -> ApiResult:
        return ApiResult(
            200,
            [
                {
                    "name": "main",
                    "push_access_levels": [MAINTAINERS],
                    "merge_access_levels": [MAINTAINERS],
                }
            ],
        )

    def protected_branch(self, name: str) -> ApiResult:
        return ApiResult(404)

    def group_member(self, group_id: int, user_id: int) -> ApiResult:
        return ApiResult(404)

    def approval_rules(self) -> ApiResult:
        return self.approval_rules_result

    def branch_names(self) -> ApiResult:
        return ApiResult(200, sorted(heads(self.env.bare)))

    def _mrs(self) -> list[Any]:
        return list(self.env.state.created_mrs)

    def open_merge_requests(self, source_branch: str) -> ApiResult:
        return ApiResult(
            200, [{"web_url": m.web_url} for m in self._mrs() if m.source_branch == source_branch]
        )

    def merge_request(self, iid: int) -> ApiResult:
        mr = next(m for m in self._mrs() if m.iid == iid)
        return ApiResult(
            200,
            {
                "iid": mr.iid,
                "state": mr.state,
                "draft": mr.draft,
                "merge_when_pipeline_succeeds": False,
                "web_url": mr.web_url,
            },
        )

    def pipelines_for_ref(self, ref: str) -> ApiResult:
        return ApiResult(200, [])

    def merge_request_pipelines(self, iid: int) -> ApiResult:
        return ApiResult(200, [])

    def pipeline_jobs(self, pipeline_id: int) -> ApiResult:
        return ApiResult(200, [])


def full_deps(env: Env, audit: FakeAudit, lines: list[str], clients: Any = None) -> Deps:
    settings = make_settings(env.tmp_path)
    clients = clients or GitLabClients(
        read=SameUserApi("read", env.state, env.bare),
        write=SameUserApi("write", env.state, env.bare),
        mr=SameUserApi("mr", env.state, env.bare),
    )
    sink = CollectingAuditSink()
    return Deps(
        settings=settings,
        check=BotCheckSettings(
            _env_file=None,  # type: ignore[call-arg]
            bot_check_never_touch="main",
            bot_check_report_dir=str(env.tmp_path / "reports"),
        ),
        engine=env.engine,
        service_factory=lambda: GitLabService(
            settings,
            policy=env.engine,
            audit_sink=sink,
            clients=clients,
            git_runner=GitRunner(timeout_seconds=60, allow_local_transport=True),
        ),
        audit_api_factory=lambda: audit,
        workspaces=env.workspaces,
        sink=sink,
        out=lines.append,
    )


def reports(env: Env, prefix: str) -> list[Path]:
    return sorted((env.tmp_path / "reports").glob(f"{prefix}-2*.json"))


def assert_token_free(env: Env, lines: list[str]) -> None:
    texts = ["\n".join(lines)] + [
        p.read_text(encoding="utf-8") for p in (env.tmp_path / "reports").glob("*.json")
    ]
    for token in ALL_TOKENS:
        assert all(token not in text for text in texts)


def test_read_then_write_end_to_end(env: Env) -> None:
    lines: list[str] = []
    audit = FakeAudit(env)
    before = heads(env.bare)

    assert bac.run_read(full_deps(env, audit, lines)) == EXIT_PASS, "\n".join(lines)
    assert heads(env.bare) == before  # phase 1 changed nothing remotely
    [plan_path] = reports(env, "plan")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan["gate"] == "PASSED"
    assert plan["baseline_shas"] == {"main": before["main"]}
    assert plan["requires_explicit_decision"] is False
    assert env.workspace_dirs() == []

    lines2: list[str] = []
    code = bac.run_write(
        full_deps(env, audit, lines2), plan_path, confirm=True, accept_ci_risk=False
    )
    assert code == EXIT_PASS, "\n".join(lines2)

    after = heads(env.bare)
    branch = plan["proposed_branch"]
    assert after["main"] == before["main"]
    assert set(after) == {"main", branch}
    assert len(env.state.created_mrs) == 1  # created once; the second call reused it
    files = git(env.bare, "diff", "--name-status", f"{before['main']}..{after[branch]}")
    assert files == f"A\t{plan['proposed_file']}"
    subject = git(env.bare, "log", "-1", "--format=%an|%s", branch)
    assert subject == f"ai-factory-bot|{plan['story_id']}: {bac.COMMIT_SUMMARY}"
    assert env.workspace_dirs() == []

    [result_path] = reports(env, "result")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["verdict"] == "PASS"
    assert [s["result"] for s in result["steps"]] == ["PASS"] * len(bac.WRITE_STEPS)
    pushes = [a for a in result["remote_actions"] if a.startswith("git push")]
    assert pushes == [f"git push HEAD:refs/heads/{branch} (write credential)"]
    assert len(result["leftovers"]) == 2
    assert_token_free(env, lines + lines2)

    # The same plan cannot be used twice: the branch now exists (W2 if_exists="fail").
    lines3: list[str] = []
    code = bac.run_write(
        full_deps(env, audit, lines3), plan_path, confirm=True, accept_ci_risk=False
    )
    assert code == EXIT_FAIL
    assert heads(env.bare) == after


def test_gate_failure_produces_no_plan_but_finishes_the_read_steps(env: Env) -> None:
    lines: list[str] = []
    code = bac.run_read(full_deps(env, FakeAudit(env, protected=False), lines))
    assert code == EXIT_FAIL
    assert reports(env, "plan") == []
    [result_path] = reports(env, "result-read")
    steps = {s["id"]: s["result"] for s in json.loads(result_path.read_text())["steps"]}
    assert steps["R4"] == "FAILED"
    assert steps["R5"] == steps["R6"] == steps["R7"] == "PASS"
    assert any("branch is not protected" in line for line in lines)


def test_credentials_of_different_users_stop_the_read_phase(env: Env) -> None:
    lines: list[str] = []
    clients = GitLabClients(
        read=BareBackedApi("read", env.state, env.bare),
        write=BareBackedApi("write", env.state, env.bare),
        mr=BareBackedApi("mr", env.state, env.bare),
    )
    code = bac.run_read(full_deps(env, FakeAudit(env), lines, clients=clients))
    assert code == EXIT_FAIL
    assert reports(env, "plan") == []
    assert any("CREDENTIAL_MISMATCH" in line for line in lines)


def test_bot_that_created_the_project_is_rejected(env: Env) -> None:
    lines: list[str] = []
    code = bac.run_read(full_deps(env, FakeAudit(env, creator_id=BOT_ID), lines))
    assert code == EXIT_FAIL
    assert any("WRONG_ACCOUNT" in line for line in lines)


def test_a_token_in_any_output_is_withheld_and_blocks_the_report(env: Env) -> None:
    lines: list[str] = []
    audit = FakeAudit(env)
    audit.approval_rules_result = ApiResult(200, [{"name": ALL_TOKENS[0], "approvals_required": 1}])
    code = bac.run_read(full_deps(env, audit, lines))
    assert code == EXIT_SECRET
    assert reports(env, "plan") == []
    assert any("[REDACTED]" in line for line in lines)
    assert all(token not in "\n".join(lines) for token in ALL_TOKENS)


def test_an_unregistered_token_shape_is_withheld_from_output(env: Env) -> None:
    lines: list[str] = []
    deps = full_deps(env, FakeAudit(env), lines)
    run = bac.Run(deps, "read")
    run.emit("rule name canary-r-unregistered1234")
    assert lines == ["[line withheld: the secret scan matched it]"]
    assert run.secret_hits == 1


# ----- operator-accepted unprotected branches ------------------------------------------------


def _audit(branch: str, failures: list[str], unclear: list[str] | None = None) -> Any:
    from tests.e2e.helpers.protection_audit import BranchProtection

    return BranchProtection(branch, failures=failures, unclear=unclear or [])


def test_acceptance_covers_only_the_not_protected_finding() -> None:
    ok = _audit("main", [])
    unprotected = _audit("dev", ["branch is not protected"])
    assert bac.gate_with_acceptance([ok, unprotected], []) == ("FAILED", [])
    assert bac.gate_with_acceptance([ok, unprotected], ["dev"]) == ("PASSED", ["dev"])
    # Accepting one branch never excuses another.
    other = _audit("hotfix/x", ["branch is not protected"])
    assert bac.gate_with_acceptance([ok, unprotected, other], ["dev"]) == ("FAILED", ["dev"])
    # Any other finding on an accepted branch still fails or stays inconclusive.
    bot_allowed = _audit("dev", ["the bot user is allowed to push"])
    assert bac.gate_with_acceptance([ok, bot_allowed], ["dev"]) == ("FAILED", [])
    missing = _audit("dev", ["branch not found"])
    assert bac.gate_with_acceptance([ok, missing], ["dev"]) == ("FAILED", [])
    unclear = _audit("dev", ["branch is not protected"], ["?"])
    assert bac.gate_with_acceptance([ok, unclear], ["dev"])[0] == "FAILED"
    assert bac.gate_with_acceptance([], ["dev"]) == ("FAILED", [])


def test_read_refuses_acceptance_of_a_branch_outside_never_touch(tmp_path: Path) -> None:
    lines: list[str] = []
    deps = offline_deps(tmp_path)
    deps.out = lines.append
    assert bac.run_read(deps, accept_unprotected=["release/1.0"]) == EXIT_REFUSED
    assert lines[0].startswith("REFUSED (nothing was contacted)")
    assert not (tmp_path / "reports").exists()


def test_write_refuses_a_plan_accepting_branches_outside_never_touch(tmp_path: Path) -> None:
    lines: list[str] = []
    deps = offline_deps(tmp_path)
    deps.out = lines.append
    plan = make_plan(tmp_path, accepted_unprotected=["dev", "release/1.0"])
    assert bac.run_write(deps, plan, confirm=True, accept_ci_risk=False) == EXIT_REFUSED
    assert "outside BOT_CHECK_NEVER_TOUCH" in lines[0]


def test_accepted_unprotected_branch_end_to_end_stays_untouched(env: Env) -> None:
    lines: list[str] = []
    audit = FakeAudit(env, protected=False)
    before = heads(env.bare)
    assert bac.run_read(full_deps(env, audit, lines)) == EXIT_FAIL  # without acceptance
    assert reports(env, "plan") == []

    lines = []
    code = bac.run_read(full_deps(env, audit, lines), accept_unprotected=["main"])
    assert code == EXIT_PASS, "\n".join(lines)
    [plan_path] = reports(env, "plan")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan["accepted_unprotected"] == ["main"]
    assert any("ACCEPTED by the operator" in line for line in lines)

    lines2: list[str] = []
    code = bac.run_write(
        full_deps(env, audit, lines2), plan_path, confirm=True, accept_ci_risk=False
    )
    assert code == EXIT_PASS, "\n".join(lines2)
    after = heads(env.bare)
    assert after["main"] == before["main"]
    assert set(after) == {"main", plan["proposed_branch"]}
