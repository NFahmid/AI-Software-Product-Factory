"""The forbidden-change-path policy: matcher, engine check, YAML loading."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.policy_engine import PolicyLoadError, PolicyViolationError
from gtaf_factory.policy_engine.invariants import MIN_FORBIDDEN_CHANGE_PATHS
from gtaf_factory.policy_engine.paths import find_forbidden_changes
from tests.policy_support import RecordingSink, make_engine, write_policy_dir

SEC = "security_policy.yaml"
FILES = (".env", ".env.*", "*.pem", "*.key", "id_rsa*")
PATHS = (".git", ".gitlab-ci.yml", ".github/**", "ci/*.yml", "Jenkinsfile")


def violations(*paths: str) -> list[str]:
    return find_forbidden_changes(paths, file_patterns=FILES, path_patterns=PATHS)


def test_forbidden_paths_are_found():
    for path in [
        ".gitlab-ci.yml",
        "sub/dir/.gitlab-ci.yml",  # a pattern without "/" matches at any depth
        "SUB/.GitLab-CI.yml",  # case-insensitive
        ".github/workflows/ci.yml",
        "ci/build.yml",
        "Jenkinsfile",
        ".git/config",
        "x/.git/hooks/pre-commit",
        ".env",
        "config/.env.local",
        "secrets/server.pem",
        "id_rsa",
        "keys/id_rsa.pub",
    ]:
        assert len(violations(path)) == 1


def test_ordinary_paths_pass():
    for path in [
        "app.py",
        "tests/test_app.py",
        "docs/environment.md",
        "src/github_client.py",  # not the .github directory
        "ci/nested/build.yml",  # "ci/*.yml" stays inside one component
        "gitlab-ci.yml.txt",
    ]:
        assert violations(path) == []


def test_paths_outside_the_repository_are_refused():
    for path in ["../outside.txt", "a/../../b", "/etc/passwd", "C:/Windows/x"]:
        (problem,) = violations(path)
        assert "outside the repository" in problem


def test_backslashes_and_dot_segments_are_normalised() -> None:
    assert violations(".github\\workflows\\ci.yml") and violations("./.gitlab-ci.yml")


def test_engine_check_raises_with_rule_id_and_audits(tmp_path: Path) -> None:
    sink = RecordingSink()
    engine = make_engine(audit_sink=sink)

    engine.check_changed_paths(["app.py", "test_app.py"], workflow_id="wf-1")
    with pytest.raises(PolicyViolationError) as exc:
        engine.check_changed_paths(["app.py", ".gitlab-ci.yml", ".env"], workflow_id="wf-1")

    assert exc.value.rule_id == "change.path_forbidden"
    assert len(exc.value.details["violations"]) == 2
    (event,) = sink.violations()
    assert event.metadata["rule_id"] == "change.path_forbidden"


def test_shipped_policy_lists_the_ci_configuration() -> None:
    shipped = Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies"
    engine = make_engine(shipped)
    for path in (".gitlab-ci.yml", ".github/workflows/x.yml", ".circleci/config.yml", ".git/HEAD"):
        with pytest.raises(PolicyViolationError):
            engine.check_changed_paths([path])


def test_yaml_cannot_remove_the_git_directory(tmp_path: Path) -> None:
    def clear(trees: dict[str, Any]) -> None:
        trees[SEC]["sandbox"]["forbidden_change_paths"] = []

    engine = make_engine(write_policy_dir(tmp_path / "p", clear))
    for pattern in MIN_FORBIDDEN_CHANGE_PATHS:
        assert pattern in engine.forbidden_change_paths()
    with pytest.raises(PolicyViolationError):
        engine.check_changed_paths([".git/config"])
    engine.check_changed_paths([".gitlab-ci.yml"])  # nothing else is forbidden without YAML


def test_yaml_additions_are_applied(tmp_path: Path) -> None:
    def add(trees: dict[str, Any]) -> None:
        trees[SEC]["sandbox"]["forbidden_change_paths"].append("infra/**")

    engine = make_engine(write_policy_dir(tmp_path / "p", add))
    with pytest.raises(PolicyViolationError):
        engine.check_changed_paths(["infra/main.tf"])


@pytest.mark.parametrize("pattern", ["", "  ", "/abs", "a/../b", "a\\b"])
def test_invalid_patterns_are_rejected_by_the_loader(tmp_path: Path, pattern: str) -> None:
    def bad(trees: dict[str, Any]) -> None:
        trees[SEC]["sandbox"]["forbidden_change_paths"] = [pattern]

    with pytest.raises(PolicyLoadError):
        make_engine(write_policy_dir(tmp_path / "p", bad))
