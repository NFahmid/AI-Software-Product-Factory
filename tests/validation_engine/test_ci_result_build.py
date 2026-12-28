"""Building the CI_RESULT content from a run, and validating it against the schema (no database)."""

from __future__ import annotations

import copy
import json
import uuid
from pathlib import Path
from typing import Any

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.factory_common.redaction import default_redactor
from gtaf_factory.orchestrator.validation import ArtefactValidator
from gtaf_factory.sandbox.errors import docker_failure, policy_violation
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.schemas import ARTEFACT_SCHEMAS, REFERENCE_FIELDS
from gtaf_factory.schemas.ci_result import CiLogsArtefact, CiResultArtefact
from gtaf_factory.validation_engine import ValidationRunResult, run_validation
from gtaf_factory.validation_engine.ci_result import (
    HEAD_CHARS,
    MAX_EXCERPT_CHARS,
    TAIL_CHARS,
    WITHHELD,
    build_ci_result_content,
    build_logs_content,
    cap_text,
    clean_text,
)
from gtaf_factory.validation_engine.schema_export import SCHEMA_FILE, build_schema
from tests.validation_engine.support import FakeSandbox, make_config, sandbox_result

ENGINEERING_RUN_ID = str(uuid.uuid4())
FOUR_CHECKS = ("install: npm ci", "lint: npm run lint", "test: npm test", "build: npm run build")


def build(run: ValidationRunResult, **overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "workflow_id": str(uuid.uuid4()),
        "run_id": "val-test0001",
        "iteration": 1,
        "source_engineering_run_id": ENGINEERING_RUN_ID,
        "source_engineering_run_version": 1,
        "image": None,
        "network_mode": "none",
        "full_logs_artefact_id": str(uuid.uuid4()),
    }
    kwargs.update(overrides)
    return build_ci_result_content(run, **kwargs)


def run_of(*checks: str, outcomes: dict | None = None, **kw: Any) -> ValidationRunResult:
    return run_validation(Path("."), make_config(*checks, **kw), FakeSandbox(outcomes or {}))


def failing(check_line: str, command: str, **streams: Any) -> ValidationRunResult:
    """A run whose single check fails with exit code 1 and the given output streams."""
    failed = sandbox_result(SandboxStatus.FAILED, 1, **streams)
    return run_of(check_line, outcomes={command: failed})


def check_named(content: dict[str, Any], name: str) -> dict[str, Any]:
    return next(c for c in content["checks"] if c["name"] == name)


def valid(content: dict[str, Any]) -> bool:
    return ArtefactValidator().validate(ArtefactType.CI_RESULT, content).valid


def errors(content: dict[str, Any]) -> list[dict[str, str]]:
    result = ArtefactValidator().validate(ArtefactType.CI_RESULT, content)
    return [e.to_dict() for e in result.errors]


FAILED = sandbox_result(SandboxStatus.FAILED, exit_code=1, stdout="out", stderr="boom")

# ----- result building: one case per kind of run ------------------------------------------


def test_a_passed_run():
    content = build(run_of(*FOUR_CHECKS, outcomes={"npm run lint": sandbox_result(stdout="ok\n")}))

    assert valid(content)
    assert content["status"] == "passed"
    assert content["counts"] == {
        "total": 4,
        "passed": 4,
        "failed": 0,
        "timed_out": 0,
        "skipped": 0,
        "rejected": 0,
        "error": 0,
    }
    assert content["required_checks"] == ["install", "lint", "test", "build"]
    assert content["failed_required_checks"] == []
    assert [c["name"] for c in content["checks"]] == ["install", "lint", "test", "build"]
    lint = check_named(content, "lint")
    assert lint["stdout"]["text"] == "ok\n" and lint["stdout"]["truncated"] is False
    assert lint["failure_category"] is None and lint["failure_reason"] is None
    assert lint["command"] == "npm run lint" and lint["exit_code"] == 0
    assert lint["started_at"] and lint["ended_at"] and lint["duration_seconds"] == 1.5
    assert content["iteration"] == 1 and content["run_id"] == "val-test0001"
    assert content["source_engineering_run_id"] == ENGINEERING_RUN_ID


def test_a_failed_required_check():
    content = build(run_of(*FOUR_CHECKS, outcomes={"npm test": FAILED}))

    assert valid(content)
    assert content["status"] == "failed"
    assert content["failed_required_checks"] == ["test"]
    assert content["counts"]["failed"] == 1 and content["counts"]["passed"] == 3
    test = check_named(content, "test")
    assert (test["status"], test["exit_code"]) == ("failed", 1)
    assert test["failure_category"] == "TEST_FAILURE"
    assert test["failure_reason"] == "'test' failed with exit code 1"
    assert test["stderr"]["text"] == "boom" and test["stdout"]["text"] == "out"


def test_a_failed_optional_check_does_not_fail_the_run():
    run = run_of(
        "lint: npm run lint | , required: false",
        "test: npm test",
        outcomes={"npm run lint": FAILED},
    )
    content = build(run)

    assert valid(content)
    assert content["status"] == "passed"
    assert content["required_checks"] == ["test"]
    assert content["failed_required_checks"] == []
    lint = check_named(content, "lint")
    assert (lint["required"], lint["status"], lint["failure_category"]) == (
        False,
        "failed",
        "LINT_FAILURE",
    )


def test_a_timeout():
    timed_out = sandbox_result(SandboxStatus.TIMED_OUT, exit_code=137)
    run = run_of(
        "build: npm run build | , timeout_seconds: 90", outcomes={"npm run build": timed_out}
    )
    content = build(run)

    assert valid(content)
    build_check = check_named(content, "build")
    assert build_check["status"] == "timed_out"
    assert build_check["failure_category"] == "TIMEOUT"
    assert build_check["failure_reason"] == "'build' did not finish within 90s and was killed"
    assert build_check["timeout_seconds"] == 90
    assert content["status"] == "failed" and content["counts"]["timed_out"] == 1


def test_a_rejected_command():
    refusal = policy_violation("executable 'curl' is denied", rule_id="command.denied_executable")
    content = build(run_of("fetch: curl http://x", outcomes={"curl http://x": refusal}))

    assert valid(content)
    fetch = check_named(content, "fetch")
    assert fetch["status"] == "rejected" and fetch["exit_code"] is None
    assert fetch["failure_category"] == "POLICY_VIOLATION"
    assert "command.denied_executable" in fetch["failure_reason"]
    assert fetch["stdout"]["text"] == "" and fetch["stderr"]["original_chars"] == 0
    assert content["counts"]["rejected"] == 1 and content["status"] == "failed"


def test_checks_skipped_after_a_failure():
    content = build(
        run_of(
            "install: npm ci | , stop_on_failure: true",
            "lint: npm run lint",
            "test: npm test",
            outcomes={"npm ci": FAILED},
        )
    )

    assert valid(content)
    assert content["counts"]["skipped"] == 2 and content["counts"]["failed"] == 1
    assert content["failed_required_checks"] == ["install", "lint", "test"]
    install = check_named(content, "install")
    assert install["failure_category"] == "INSTALL_FAILURE"
    lint = check_named(content, "lint")
    assert lint["status"] == "skipped"
    assert lint["started_at"] is None and lint["ended_at"] is None and lint["exit_code"] is None
    assert lint["failure_category"] is None
    assert "stop_on_failure after 'install'" in lint["failure_reason"]


def test_a_sandbox_error_makes_the_run_status_error():
    content = build(run_of("test: npm test", outcomes={"npm test": docker_failure("daemon down")}))

    assert valid(content)
    assert content["status"] == "error"
    assert check_named(content, "test")["failure_category"] == "DOCKER_FAILURE"


def test_every_failure_category_the_engine_emits_passes_the_schema():
    oom = sandbox_result(SandboxStatus.OOM_KILLED, exit_code=137)
    content = build(run_of("test: npm test", outcomes={"npm test": oom}))
    assert valid(content)
    assert check_named(content, "test")["failure_category"] == "RESOURCE_LIMIT"


def test_environment_and_limits_are_recorded():
    content = build(run_of("t: npm test"), image="ai-factory-sandbox:node", network_mode="proxy")
    assert content["environment"] == {"image": "ai-factory-sandbox:node", "network_mode": "proxy"}
    assert content["output_limits"] == {
        "max_excerpt_chars": MAX_EXCERPT_CHARS,
        "head_chars": HEAD_CHARS,
        "tail_chars": TAIL_CHARS,
    }


# ----- truncation ---------------------------------------------------------------------------


def test_cap_text_keeps_head_and_tail_and_says_what_was_dropped():
    text = "H" * HEAD_CHARS + "M" * 5000 + "T" * TAIL_CHARS
    capped, omitted = cap_text(text)

    assert omitted == 5000
    assert capped.startswith("H" * HEAD_CHARS) and capped.endswith("T" * TAIL_CHARS)
    assert "[... 5000 characters omitted ...]" in capped
    assert "M" not in capped


def test_cap_text_leaves_text_that_fits_untouched():
    text = "x" * MAX_EXCERPT_CHARS
    assert cap_text(text) == (text, 0)


def test_oversized_output_is_truncated_explicitly_in_the_artefact():
    big = "start\n" + "line of output\n" * 20_000 + "the real error is here\n"
    content = build(failing("test: npm test", "npm test", stderr=big))

    assert valid(content)
    excerpt = check_named(content, "test")["stderr"]
    assert excerpt["truncated"] is True
    assert excerpt["original_chars"] == len(big)
    assert excerpt["omitted_chars"] == len(big) - MAX_EXCERPT_CHARS
    assert f"[... {excerpt['omitted_chars']} characters omitted ...]" in excerpt["text"]
    assert excerpt["text"].startswith("start")
    assert excerpt["text"].rstrip().endswith("the real error is here")
    assert len(excerpt["text"]) < MAX_EXCERPT_CHARS + 100
    # the untouched stream next to it says so too
    assert check_named(content, "test")["stdout"]["truncated"] is False


def test_the_full_log_is_kept_separately_and_untruncated():
    big = "x" * 50_000
    run = failing("test: npm test", "npm test", stderr=big)
    logs = build_logs_content(run, workflow_id="wf", run_id="val-1", iteration=2)

    assert CiLogsArtefact.model_validate(logs)
    assert logs["checks"][0]["stderr"] == big
    assert (logs["run_id"], logs["iteration"]) == ("val-1", 2)


def test_output_the_sandbox_already_cut_is_flagged_as_source_truncated():
    cut = sandbox_result(SandboxStatus.FAILED, 1, stdout="partial", stdout_truncated=True)
    content = build(run_of("test: npm test", outcomes={"npm test": cut}))
    test = check_named(content, "test")
    assert test["stdout"]["source_truncated"] is True
    assert test["stderr"]["source_truncated"] is False
    assert valid(content)


# ----- redaction ----------------------------------------------------------------------------


SECRETS = [
    ("OPENROUTER_API_KEY=", "sk-or-v1-" + "a1b2c3d4e5f6a7b8c9d0e1f2a3b4"),
    ("DATABASE_PASSWORD=", "hunter2" + "hunter2"),
    ("token: ", "ghp_" + "abcdefghijklmnop123456"),
    ("Authorization: Bearer ", "abcdefghijklmnopqrstuvwxyz" + "0123456789"),
    ("https://oauth2:", "s3cretvalue" + "@gitlab.example.com/x.git"),
    ("", "glpat" + "-abcdefghij1234567890"),
]


def test_secret_looking_output_is_redacted_before_it_is_stored():
    for prefix, secret in SECRETS:
        out = f"building...\n{prefix}{secret}\ndone\n"
        failed = sandbox_result(SandboxStatus.FAILED, 1, stdout=out, stderr=out)
        run = run_of("build: npm run build", outcomes={"npm run build": failed})
        content = build(run)
        logs = build_logs_content(run, workflow_id="wf", run_id="r", iteration=1)

        stored = json.dumps(content) + json.dumps(logs)
        assert secret.split("@")[0] not in stored
        build_check = check_named(content, "build")
        assert "[REDACTED]" in build_check["stdout"]["text"]
        assert build_check["stdout"]["redacted"] is True
        assert "building..." in stored and "done" in stored  # only the secret is removed


def test_registered_and_explicit_secret_values_are_masked_everywhere():
    default_redactor.register("registered-value-123456")
    try:
        out = "registered-value-123456 and explicit-value-654321"
        run = failing("t: npm test", "npm test", stdout=out)
        extra = ["explicit-value-654321"]
        content = build(run, known_secrets=extra)
        logs = build_logs_content(
            run, workflow_id="w", run_id="r", iteration=1, known_secrets=extra
        )
    finally:
        default_redactor.clear()
    stored = json.dumps(content) + json.dumps(logs)
    assert "registered-value-123456" not in stored and "explicit-value-654321" not in stored


def test_a_secret_found_after_redaction_withholds_the_text():
    # a canary shape is not masked by the redactor, only found by the scanner (AWS key shapes
    # used to be this case; the shared redactor now masks them, see test_review_secrets.py)
    key = "canary-" + "a-Zx9Qw3Lm"
    cleaned = clean_text(f"leaked {key} here")
    assert cleaned.text == WITHHELD and cleaned.redacted is True


def test_clean_text_leaves_ordinary_output_alone():
    cleaned = clean_text("npm WARN deprecated foo@1.0.0\n3 passing\n")
    assert cleaned.text.startswith("npm WARN") and cleaned.redacted is False


def test_redacted_text_does_not_make_the_original_size_lie():
    out = "KEY_TOKEN=" + "abcdefgh12345678" + "\n" + "z" * 100
    content = build(failing("t: npm test", "npm test", stdout=out))
    excerpt = check_named(content, "t")["stdout"]
    assert excerpt["original_chars"] == len(excerpt["text"])  # sizes describe the stored text
    assert excerpt["truncated"] is False


# ----- schema -------------------------------------------------------------------------------


def good() -> dict[str, Any]:
    return build(run_of(*FOUR_CHECKS, outcomes={"npm test": FAILED}))


def test_the_schema_is_registered_for_ci_result():
    assert ARTEFACT_SCHEMAS[ArtefactType.CI_RESULT] is CiResultArtefact
    assert REFERENCE_FIELDS[ArtefactType.CI_RESULT] == ("source_engineering_run_id",)


def test_a_valid_result_round_trips_through_the_model():
    content = good()
    assert json.loads(json.dumps(content)) == content  # plain JSON
    model = CiResultArtefact.model_validate(content)
    assert model.model_dump(mode="json")["checks"][2]["failure_category"] == "TEST_FAILURE"


def test_a_missing_top_level_field_fails():
    for field in [
        "run_id",
        "workflow_id",
        "iteration",
        "source_engineering_run_id",
        "source_engineering_run_version",
        "status",
        "started_at",
        "ended_at",
        "duration_seconds",
        "counts",
        "required_checks",
        "failed_required_checks",
        "checks",
        "output_limits",
        "environment",
    ]:
        content = good()
        del content[field]
        assert not valid(content)
        assert any(e["path"].startswith(field) and e["code"] == "required" for e in errors(content))


def test_a_missing_check_field_fails():
    for field in [
        "name",
        "kind",
        "command",
        "required",
        "status",
        "stdout",
        "stderr",
        "timeout_seconds",
    ]:
        content = good()
        del content["checks"][0][field]
        assert any(e["path"] == f"checks[0].{field}" for e in errors(content))


def test_bad_enums_and_values_fail():
    for path, value in [
        (("status",), "ok"),
        (("checks", 0, "status"), "success"),
        (("checks", 0, "kind"), "deploy"),
        (("checks", 2, "failure_category"), "BAD_CATEGORY"),
        (("iteration",), -1),
        (("iteration",), "one"),
        (("checks", 0, "timeout_seconds"), 0),
        (("source_engineering_run_version",), 0),
        (("schema_version",), "ci-result/9"),
        (("checks", 0, "stdout", "original_chars"), -5),
    ]:
        content = good()
        target = content
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        assert not valid(content)


def test_unknown_fields_fail_at_every_level():
    for where in ((), ("counts",), ("checks", 0), ("checks", 0, "stdout"), ("environment",)):
        content = good()
        target = content
        for key in where:
            target = target[key]
        target["surprise"] = 1
        assert any(e["code"] == "unknown_field" for e in errors(content)), where


def test_an_empty_checks_list_fails():
    content = good()
    content["checks"] = []
    assert not valid(content)


def test_a_truncated_flag_that_contradicts_the_counts_fails():
    content = good()
    content["checks"][0]["stdout"]["truncated"] = True  # but omitted_chars is 0
    assert not valid(content)


def test_summary_fields_that_contradict_the_checks_fail():
    content = good()
    content["counts"]["passed"] = 4
    assert not valid(content)

    content = good()
    content["status"] = "passed"  # but a required check failed
    assert not valid(content)

    content = good()
    content["failed_required_checks"] = []
    assert not valid(content)

    content = good()
    content["required_checks"].append("ghost")
    assert not valid(content)


def test_a_failed_check_without_category_or_reason_fails():
    content = good()
    check = check_named(content, "test")
    check["failure_category"] = None
    assert not valid(content)

    content = good()
    check_named(content, "test")["failure_reason"] = None
    assert not valid(content)


def test_a_passed_check_cannot_carry_a_failure():
    content = build(run_of("t: npm test"))
    content["checks"][0]["failure_category"] = "TEST_FAILURE"
    assert not valid(content)


def test_a_non_json_payload_is_rejected_by_the_validation_layer():
    result = ArtefactValidator().validate(ArtefactType.CI_RESULT, "{not json")
    assert not result.valid and result.errors[0].code.value == "malformed_json"


def test_the_checked_in_json_schema_matches_the_model():
    path = Path(__file__).resolve().parents[2] / "gtaf_factory" / "schemas" / SCHEMA_FILE
    checked_in = json.loads(path.read_text(encoding="utf-8"))
    assert checked_in == build_schema(), (
        "run: python -m gtaf_factory.validation_engine.schema_export"
    )


def test_the_json_schema_is_usable_by_a_generic_validator():
    import jsonschema

    schema = build_schema()
    jsonschema.Draft202012Validator.check_schema(schema)
    validator = jsonschema.Draft202012Validator(schema)
    assert not list(validator.iter_errors(good()))
    broken = copy.deepcopy(good())
    broken["status"] = "ok"
    assert list(validator.iter_errors(broken))
