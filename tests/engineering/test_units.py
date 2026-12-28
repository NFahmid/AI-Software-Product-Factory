"""Pure unit tests: models, modifier builder, guard, secret scanner, report, verdict, CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from gtaf_factory.engineering.composition import Components
from gtaf_factory.engineering.guard import (
    assert_disposable_project,
    configured_allowlist,
    parse_allowed,
)
from gtaf_factory.engineering.models import (
    OPTIONAL_CRITERIA,
    REQUIRED_CRITERIA,
    ChangeSpec,
    ControlledChangeRequest,
    PipelineResult,
    compute_verdict,
)
from gtaf_factory.engineering.modifiers import (
    APPENDED_TEST,
    build_modify_command,
    builtin_modifier,
)
from gtaf_factory.engineering.report import (
    CollectingAuditSink,
    SecretInReportError,
    build_evidence,
    scan_evidence,
    write_evidence,
)
from gtaf_factory.engineering.secret_scan import scan_object, scan_text
from gtaf_factory.engineering.smoke_check import (
    EXIT_CONFIG,
    EXIT_FAIL,
    EXIT_PASS,
    EXIT_SECRET,
    main,
    parse_args,
)
from gtaf_factory.engineering.smoke_check import build_request as smoke_request
from gtaf_factory.engineering.workspace_digest import (
    changed_paths,
    digest_workspace,
    is_junk,
    write_local_excludes,
)
from gtaf_factory.factory_common.audit import AuditEvent
from gtaf_factory.integrations.gitlab.errors import ConfigurationError, PolicyViolationError
from tests.engineering.conftest import Env, scripted
from tests.integrations.gitlab.unit.conftest import make_settings
from tests.policy_support import make_engine

ENGINE = make_engine()


# ----- request / change models --------------------------------------------------------------


def request(**overrides):
    values = {"workflow_id": "wf-1", "story_id": "US-912345", "title": "smoke-check"}
    values.update(overrides)
    return ControlledChangeRequest(**values)


def test_request_defaults_match_the_spec():
    req = request()
    assert req.validation_command == ["pytest", "-q", "-p", "no:cacheprovider"]
    assert req.change == ChangeSpec(mode="append_test", target_file="test_app.py")
    assert req.if_branch_exists == "fail"
    assert req.create_draft_mr is True
    assert req.require_validation_pass is True
    assert req.keep_workspace is False
    assert req.expected_paths is None
    assert req.run_id.startswith("run-")
    assert request().run_id != request().run_id


def test_request_is_frozen_and_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        request(surprise=1)
    with pytest.raises(ValidationError):
        request().__setattr__("title", "x")


def test_story_id_must_be_us_and_three_to_six_digits():
    for story in ["US-12", "US-1234567", "us-123456", "US-12a456", "x", "US-１２３"]:
        with pytest.raises(ValidationError):
            request(story_id=story)


def test_run_id_shape():
    for run_id in ["", "-bad", "a" * 41, "has space", "x/y"]:
        with pytest.raises(ValidationError):
            request(run_id=run_id)


def test_workflow_id_shape():
    for workflow in ["", "../x", "a b", "a" * 65]:
        with pytest.raises(ValidationError):
            request(workflow_id=workflow)


@pytest.mark.parametrize("command", [[], [1], ["ok", 2]])
def test_validation_command_must_be_a_non_empty_string_list(command):
    with pytest.raises(ValidationError):
        request(validation_command=command)


def test_validation_command_may_be_none():
    assert request(validation_command=None).validation_command is None


def test_target_file_must_be_a_plain_relative_path():
    for path in [
        "",
        "/etc/passwd",
        "../x",
        "a/../b",
        "a//b",
        ".git/config",
        "sub/.GIT/x",
        "-x",
        "a\\b",
        "a\nb",
        "./x",
    ]:
        with pytest.raises(ValidationError):
            ChangeSpec(target_file=path)


# ----- the modify command builder -----------------------------------------------------------


def test_modify_command_is_a_single_line_and_passes_the_policy():
    for mode in ["append_test", "append_line"]:
        for target in ["test_app.py", "dir/it's a file.txt", 'q"uote.txt', "ünï.txt"]:
            req = request(change=ChangeSpec(mode=mode, target_file=target))
            plan = builtin_modifier(req, Path("."))
            assert plan.argv[:2] == ["python3", "-c"] and len(plan.argv) == 3
            for arg in plan.argv:
                assert not any(ch in arg for ch in "\n\r\x00")
            ENGINE.check_command(plan.argv, context="validation")  # raises on denial


def test_builder_refuses_to_emit_a_real_newline():
    class Evil(str):
        def __repr__(self) -> str:  # a pathological repr that contains a raw newline
            return "'a\nb'"

    with pytest.raises(ValueError, match="single line"):
        build_modify_command("x", Evil("f.txt"))


def run_modify(tmp_path: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *argv[1:]], cwd=tmp_path, capture_output=True, text=True, check=False
    )


def test_append_test_appends_exactly_the_specified_test(tmp_path):
    (tmp_path / "test_app.py").write_bytes(b"import x\n")
    plan = builtin_modifier(request(), tmp_path)
    assert run_modify(tmp_path, plan.argv).returncode == 0
    text = (tmp_path / "test_app.py").read_bytes().decode()
    assert text == "import x\n" + APPENDED_TEST
    assert text.endswith(
        "def test_missed_sessions_empty_schedule():\n"
        "    assert ReadingSchedule().missed_sessions(today=date(2026, 10, 10)) == []\n"
    )
    assert plan.additions == 4 and plan.deletions == 0
    assert plan.paths == frozenset({"test_app.py"})
    assert plan.new_test_name == "test_missed_sessions_empty_schedule"


def test_append_line_writes_the_run_id_comment(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"a\n")
    req = request(run_id="run-abc", change=ChangeSpec(mode="append_line", target_file="f.txt"))
    plan = builtin_modifier(req, tmp_path)
    run_modify(tmp_path, plan.argv)
    assert (tmp_path / "f.txt").read_bytes() == b"a\n# ai-factory smoke run-abc\n"
    assert plan.additions == 1 and plan.new_test_name is None


def test_existing_crlf_content_is_preserved_and_the_new_line_matches(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"a\r\nb\r\n")
    req = request(run_id="r1", change=ChangeSpec(mode="append_line", target_file="f.txt"))
    run_modify(tmp_path, builtin_modifier(req, tmp_path).argv)
    assert (tmp_path / "f.txt").read_bytes() == b"a\r\nb\r\n# ai-factory smoke r1\r\n"


def test_a_missing_final_newline_is_added_and_counted(tmp_path):
    (tmp_path / "f.txt").write_bytes(b"a")
    req = request(run_id="r1", change=ChangeSpec(mode="append_line", target_file="f.txt"))
    plan = builtin_modifier(req, tmp_path)
    run_modify(tmp_path, plan.argv)
    assert (tmp_path / "f.txt").read_bytes() == b"a\n# ai-factory smoke r1\n"
    assert (plan.additions, plan.deletions) == (2, 1)


def test_a_missing_target_file_is_created(tmp_path):
    req = request(run_id="r1", change=ChangeSpec(mode="append_line", target_file="new.txt"))
    plan = builtin_modifier(req, tmp_path)
    run_modify(tmp_path, plan.argv)
    assert (tmp_path / "new.txt").read_bytes() == b"# ai-factory smoke r1\n"
    assert (plan.additions, plan.deletions) == (1, 0)


def test_a_non_utf8_file_is_left_untouched_except_for_the_append(tmp_path):
    (tmp_path / "f.bin").write_bytes(b"\xff\xfe\x00bin\n")
    req = request(run_id="r1", change=ChangeSpec(mode="append_line", target_file="f.bin"))
    run_modify(tmp_path, builtin_modifier(req, tmp_path).argv)
    assert (tmp_path / "f.bin").read_bytes().startswith(b"\xff\xfe\x00bin\n# ai-factory")


# ----- disposable-repository guard ----------------------------------------------------------


def test_parse_allowed_normalises_and_ignores_blanks():
    assert parse_allowed(" Group/Proj , ,other/x ") == {"group/proj", "other/x"}
    assert parse_allowed("") == frozenset() == parse_allowed(None)


def test_guard_allows_a_listed_project_case_insensitively():
    assert_disposable_project("Group/Proj", ["group/proj"])


def test_guard_refuses_unlisted_or_empty():
    for allowed in [[], [""], ["other/proj"], ["group/proj-2"], ["group"]]:
        with pytest.raises(PolicyViolationError) as exc:
            assert_disposable_project("group/proj", allowed)
        assert exc.value.details["rule_id"] in {
            "e2e.allowlist_empty",
            "e2e.project_not_allowlisted",
        }


def test_guard_checks_what_gitlab_resolved_the_target_to():
    assert_disposable_project("group/proj", ["group/proj"], resolved=["group/proj", "42"])
    with pytest.raises(PolicyViolationError):
        assert_disposable_project("123", ["123"], resolved=["real/prod-repo", "42"])
    assert_disposable_project("123", ["123", "42"], resolved=["real/prod-repo", "42"])


def test_guard_reads_the_environment_then_dotenv(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("E2E_ALLOWED_PROJECTS", raising=False)
    assert configured_allowlist() == frozenset()  # empty means refuse
    (tmp_path / ".env").write_text("E2E_ALLOWED_PROJECTS=from/dotenv\n")
    assert configured_allowlist() == {"from/dotenv"}
    monkeypatch.setenv("E2E_ALLOWED_PROJECTS", "from/env")
    assert configured_allowlist() == {"from/env"}
    assert configured_allowlist({"E2E_ALLOWED_PROJECTS": "explicit/one"}) == {"explicit/one"}
    assert configured_allowlist({}) == frozenset()


# ----- PipelineResult.verdict ---------------------------------------------------------------


def all_ok() -> dict[str, bool | None]:
    return {name: True for name in (*REQUIRED_CRITERIA, *OPTIONAL_CRITERIA)}


def result_with(failed_step=None, criteria=None) -> PipelineResult:
    return PipelineResult(
        workflow_id="wf",
        run_id="r",
        story_id="US-123456",
        change_mode="append_test",
        failed_step=failed_step,
        criteria=all_ok() if criteria is None else criteria,
    )


def test_verdict_is_pass_only_when_every_criterion_holds():
    assert result_with().verdict == "PASS"
    assert result_with().model_dump()["verdict"] == "PASS"


def test_each_required_criterion_blocks_a_pass():
    for name in REQUIRED_CRITERIA:
        for bad in (False, None):
            criteria = all_ok()
            criteria[name] = bad
            assert result_with(criteria=criteria).verdict == "FAIL"
        criteria = all_ok()
        del criteria[name]
        assert result_with(criteria=criteria).verdict == "FAIL"


@pytest.mark.parametrize("name", OPTIONAL_CRITERIA)
def test_optional_criteria_may_be_not_applicable_but_never_false(name):
    criteria = all_ok()
    criteria[name] = None
    assert result_with(criteria=criteria).verdict == "PASS"
    criteria[name] = False
    assert result_with(criteria=criteria).verdict == "FAIL"
    del criteria[name]
    assert result_with(criteria=criteria).verdict == "FAIL"


def test_a_failed_step_is_always_a_fail_and_an_empty_result_is_a_fail():
    assert result_with(failed_step="push").verdict == "FAIL"
    assert result_with(criteria={}).verdict == "FAIL"
    assert compute_verdict(None, {}) == "FAIL"


# ----- secret scanner, report ---------------------------------------------------------------

CANARY = "canary-w-0123456789abcdef"
TOKEN = "glpat-" + "x" * 20


def test_scan_finds_known_values_and_token_shapes_without_echoing_them():
    hits = scan_text(f"prefix {CANARY} suffix", known=[CANARY], where="log")
    assert [h.kind for h in hits] == ["known-secret-value", "canary"]
    assert all(CANARY not in str(h) for h in hits)
    assert scan_text(f"token {TOKEN}", where="x")[0].kind == "gitlab-token"
    assert scan_text("AKIA" + "ABCDEFGHIJKLMNOP", where="x")[0].kind == "aws-access-key"
    assert scan_text("-----BEGIN RSA " + "PRIVATE KEY-----", where="x")[0].kind == "private-key"
    assert scan_text("https://oauth2:abcd1234@gitlab.com/x", where="x")


def test_scan_ignores_clean_text_redaction_markers_and_short_values():
    assert scan_text("nothing here", known=["short"], where="x") == []
    assert scan_text("oauth2:[REDACTED]@gitlab.com", where="x") == []
    assert scan_text("PRIVATE-TOKEN: [REDACTED]", where="x") == []


def test_scan_object_walks_nested_structures_and_reports_locations():
    obj = {"a": [{"b": f"x {CANARY}"}], f"k-{CANARY}": 1, "n": None, "ok": 3}
    hits = scan_object(obj, known=[CANARY])
    assert any(h.where == "$.a[0].b" for h in hits)
    assert any(h.where.endswith("<key>") for h in hits)
    assert scan_object({"a": 1, "b": ["x"]}, known=[CANARY]) == []


def test_scan_object_handles_pydantic_models():
    result = result_with()
    assert scan_object(result, known=[CANARY]) == []
    leaky = result.model_copy(update={"error_message": f"oops {CANARY}"})
    assert scan_object(leaky, known=[CANARY])


def test_evidence_is_serialisable_and_labelled():
    sink = CollectingAuditSink()
    sink.emit(AuditEvent(workflow_id="wf", event_type="pipeline.step_completed", metadata={"a": 1}))
    sink.emit(AuditEvent(workflow_id="other", event_type="x"))
    evidence = build_evidence(
        result_with(), target_project="group/proj", events=sink.snapshot(), extra={"docker": "x"}
    )
    text = json.dumps(evidence)
    assert json.loads(text)["verdict"] == "PASS"
    assert evidence["schema"] == "smoke-evidence/1"
    assert [e["event_type"] for e in evidence["audit_events"]] == ["pipeline.step_completed"]
    assert evidence["environment"]["docker"] == "x"
    assert scan_evidence(evidence, [TOKEN, CANARY]) == []


def test_write_evidence_names_the_file_by_utc_timestamp(tmp_path):
    evidence = build_evidence(result_with(), target_project="group/proj")
    when = datetime(2026, 10, 3, 12, 34, 56, 123456, tzinfo=UTC)
    path = write_evidence(evidence, known_secrets=[TOKEN], directory=tmp_path / "r", now=when)
    assert path.name == "evidence-20261003T123456123456Z.json"
    assert json.loads(path.read_text())["target_project"] == "group/proj"


def test_write_evidence_refuses_when_the_scan_finds_a_secret(tmp_path):
    result = result_with().model_copy(update={"error_message": f"leaked {TOKEN}"})
    evidence = build_evidence(result, target_project="group/proj")
    with pytest.raises(SecretInReportError) as exc:
        write_evidence(evidence, known_secrets=[TOKEN], directory=tmp_path / "r")
    assert TOKEN not in str(exc.value)
    assert not (tmp_path / "r").exists() or list((tmp_path / "r").iterdir()) == []


def test_write_evidence_refuses_a_canary_in_an_audit_event(tmp_path):
    sink = CollectingAuditSink()
    sink.emit(AuditEvent(workflow_id="wf", event_type="x", metadata={"env": CANARY}))
    evidence = build_evidence(result_with(), target_project="g/p", events=sink.snapshot())
    with pytest.raises(SecretInReportError):
        write_evidence(evidence, known_secrets=[CANARY], directory=tmp_path)


# ----- workspace digest and local excludes --------------------------------------------------


def test_write_local_excludes_is_idempotent_and_keeps_existing_content(tmp_path):
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True)
    exclude.write_text("# existing\nsecret.txt")
    assert write_local_excludes(tmp_path) == [
        "__pycache__/",
        ".pytest_cache/",
        ".mypy_cache/",
        ".ruff_cache/",
        ".hypothesis/",
        "*.pyc",
    ]
    assert write_local_excludes(tmp_path) == []
    text = exclude.read_text()
    assert text.startswith("# existing\nsecret.txt\n")
    assert text.count("__pycache__/") == 1


def test_digest_ignores_git_and_junk_and_sees_content_changes(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("c")
    (tmp_path / "a.py").write_text("1")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "b.py").write_text("2")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "a.pyc").write_bytes(b"x")
    (tmp_path / "pkg" / "c.pyc").write_bytes(b"x")
    (tmp_path / ".pytest_cache").mkdir()
    (tmp_path / ".pytest_cache" / "v").write_text("x")
    before = digest_workspace(tmp_path)
    assert sorted(before) == ["a.py", "pkg/b.py"]
    (tmp_path / "a.py").write_text("changed")
    (tmp_path / "new.txt").write_text("n")
    (tmp_path / "pkg" / "b.py").unlink()
    after = digest_workspace(tmp_path)
    assert changed_paths(before, after) == {"a.py", "new.txt", "pkg/b.py"}


def test_nested_dot_git_files_are_part_of_the_digest(tmp_path):
    (tmp_path / "sub" / ".git").mkdir(parents=True)
    (tmp_path / "sub" / ".git" / "HEAD").write_text("x")
    assert "sub/.git/HEAD" in digest_workspace(tmp_path)


def test_is_junk():
    for rel, junk in [
        ("__pycache__/x.pyc", True),
        ("a/__pycache__/x", True),
        ("x.pyc", True),
        (".pytest_cache/README.md", True),
        (".mypy_cache/3.12/cache.0.db", True),
        (".ruff_cache/0.16.8/123", True),
        ("pkg/.hypothesis/examples/x", True),
        ("mypy_cache_notes.md", False),
        ("a.py", False),
        ("pycache/x.py", False),
    ]:
        assert is_junk(rel) is junk


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
def test_digest_records_symlink_targets_without_following_them(tmp_path):
    os.symlink("/etc/passwd", tmp_path / "link")
    assert digest_workspace(tmp_path)["link"] == "symlink:/etc/passwd"


# ----- the smoke CLI ------------------------------------------------------------------------


def test_cli_defaults_and_flags():
    args = parse_args([])
    assert args.mode == "append_test" and args.target_file == "test_app.py"
    assert not (args.no_mr or args.reuse_branch or args.keep_workspace or args.json)
    req = smoke_request(args)
    assert req.story_id.startswith("US-9") and len(req.story_id) == 9
    assert req.title == "smoke-check"
    assert req.workflow_id == "smoke-" + req.story_id[3:]
    assert req.if_branch_exists == "fail" and req.create_draft_mr is True
    args = parse_args(
        ["--story-id", "US-955555", "--mode", "append_line", "--target-file", "README.md",
         "--no-mr", "--reuse-branch", "--keep-workspace", "--online-selfcheck", "--json"]
    )  # fmt: skip
    req = smoke_request(args)
    assert (req.story_id, req.change.mode, req.change.target_file) == (
        "US-955555",
        "append_line",
        "README.md",
    )
    assert req.if_branch_exists == "reuse" and req.create_draft_mr is False
    assert req.keep_workspace is True and args.online_selfcheck and args.json


def test_cli_rejects_a_bad_story_id():
    with pytest.raises(ValidationError):
        smoke_request(parse_args(["--story-id", "nope"]))


def components_for(env: Env, tmp_path: Path, **modifier_kwargs) -> Components:
    settings = make_settings(tmp_path)
    return Components(
        pipeline=env.pipeline(**modifier_kwargs),
        settings=settings,
        engine=env.engine,
        gitlab=env.gitlab,
        runner=env.runner,  # type: ignore[arg-type]
        cli=env.cli,  # type: ignore[arg-type]
        workspaces=env.workspaces,
        sink=CollectingAuditSink(),
    )


def test_cli_pass_prints_the_table_writes_evidence_and_exits_zero(env: Env, tmp_path, capsys):
    reports = tmp_path / "reports"
    code = main(
        ["--story-id", "US-955001", "--report-dir", str(reports)],
        components=components_for(env, tmp_path),
    )
    out = capsys.readouterr().out
    assert code == EXIT_PASS
    assert "verdict         : PASS" in out and "sandbox_modify" in out and "ok" in out
    files = list(reports.glob("evidence-*.json"))
    assert len(files) == 1
    evidence = json.loads(files[0].read_text())
    assert evidence["verdict"] == "PASS"
    assert evidence["result"]["branch"] == "ai-factory/US-955001-smoke-check"


def test_cli_fail_exits_non_zero_but_still_writes_evidence(env: Env, tmp_path, capsys):
    reports = tmp_path / "reports"
    components = components_for(env, tmp_path, modifier=scripted("raise SystemExit(2)"))
    code = main(["--report-dir", str(reports), "--json"], components=components)
    out = json.loads(capsys.readouterr().out)
    assert code == EXIT_FAIL
    assert out["verdict"] == "FAIL" and out["result"]["failed_step"] == "sandbox_modify"
    assert len(list(reports.glob("evidence-*.json"))) == 1


def test_cli_refuses_to_write_a_report_containing_a_secret(env: Env, tmp_path, capsys):
    components = components_for(env, tmp_path)
    # a "token" whose value appears in the report (the run's own branch name)
    components.settings = make_settings(
        tmp_path, gitlab_write_token="ai-factory/US-955002-smoke-check"
    )
    code = main(
        ["--story-id", "US-955002", "--report-dir", str(tmp_path / "r")], components=components
    )
    assert code == EXIT_SECRET
    assert not (tmp_path / "r").exists() or not list((tmp_path / "r").iterdir())
    assert "not written" in capsys.readouterr().err


def test_cli_configuration_errors_exit_two(monkeypatch, capsys):
    import gtaf_factory.engineering.smoke_check as smoke

    def broken(**_):
        raise ConfigurationError("GITLAB_TARGET_PROJECT is not set")

    monkeypatch.setattr(smoke, "build_components", broken)
    assert main([]) == EXIT_CONFIG
    assert "GITLAB_TARGET_PROJECT" in capsys.readouterr().err
