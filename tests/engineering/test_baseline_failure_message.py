"""A failing baseline says which step failed, which command, why, and what it printed."""

from __future__ import annotations

from types import SimpleNamespace

from gtaf_factory.orchestrator.engineer.run import _test_failure_detail
from gtaf_factory.orchestrator.engineer.run_models import RepositoryConfig, TestRunSummary


def summary(command: list[str], exit_code: int | None, tail: str = "", status: str = "FAILED"):
    return TestRunSummary(
        phase="baseline",
        command=command,
        status=status,
        exit_code=exit_code,
        passed=False,
        duration_seconds=0.16,
        output_tail=tail,
    )


def ctx(source: str = "the 'test' check of the validation config") -> SimpleNamespace:
    repository = RepositoryConfig(name="g/p", base_branch="main", test_source=source)
    return SimpleNamespace(deps=SimpleNamespace(repository=repository))


def test_the_message_names_the_command_and_where_it_comes_from() -> None:
    text = _test_failure_detail(ctx(), summary(["node", "--test"], 1, "not ok 1 - parses"))

    assert "`node --test`" in text
    assert "the 'test' check of the validation config" in text
    assert "exit code 1" in text
    assert "not ok 1 - parses" in text


def test_exit_127_says_the_command_is_not_in_the_image() -> None:
    text = _test_failure_detail(ctx(), summary(["pytest"], 127, "sh: pytest: not found"))

    assert "not found in the sandbox image" in text


def test_npm_gets_the_specific_advice() -> None:
    text = _test_failure_detail(ctx(), summary(["npm", "test"], 127))

    # The npm image exists now: the advice is to run the checks in it, not to avoid npm.
    assert "`npm` is not in the sandbox image" in text and "ai-factory-node-npm" in text


def test_a_sandbox_that_ended_the_run_is_named() -> None:
    text = _test_failure_detail(ctx(), summary(["pytest"], None, status="TIMED_OUT"))

    assert "TIMED_OUT" in text


def test_only_the_last_lines_of_a_long_output_are_shown() -> None:
    tail = "\n".join(f"line {n}" for n in range(30))

    text = _test_failure_detail(ctx(), summary(["pytest"], 1, tail))

    assert "line 29" in text and "line 27" in text and "line 5" not in text
