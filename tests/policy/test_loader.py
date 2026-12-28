"""Fail-closed loading, immutability, effective sets and fingerprints."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from gtaf_factory.policy_engine import PolicyLoadError, load_policy
from gtaf_factory.policy_engine.__main__ import main as cli_main
from gtaf_factory.policy_engine.invariants import (
    ALWAYS_PROTECTED_BRANCHES,
    FORBIDDEN_YAML_KEYS,
    MIN_FORBIDDEN_FILE_PATTERNS,
    MIN_PRODUCTION_CREDENTIAL_PATTERNS,
    NEVER_ALLOWED_TOOLS,
)
from tests.policy_support import (
    BROKEN_DIR,
    TEST_WORKSPACE_ROOT,
    VALID_DIR,
    make_engine,
    write_policy_dir,
)

SEC, RET, APP = "security_policy.yaml", "retry_policy.yaml", "approval_policy.yaml"


def load(directory: Path) -> Any:
    return load_policy(directory, workspace_root=TEST_WORKSPACE_ROOT)


def expect_load_error(directory: Path, *, contains: str = "", rule_id: str | None = None):
    with pytest.raises(PolicyLoadError) as exc:
        load(directory)
    assert contains.lower() in str(exc.value).lower(), str(exc.value)
    if rule_id:
        assert exc.value.rule_id == rule_id, exc.value
    return exc.value


def test_valid_fixture_and_shipped_policy_load():
    assert load(VALID_DIR).security.version == 1
    shipped = Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies"
    loaded = load(shipped)
    assert loaded.fingerprint.sha256 == load(VALID_DIR).fingerprint.sha256


# ----- raw broken fixtures ------------------------------------------------------------------

RAW_CASES = {
    "empty": "empty",
    "invalid_yaml": "invalid yaml",
    "duplicate_keys": "duplicate key",
    "anchors_aliases": "anchors are not allowed",
    "custom_tag": "tags are not allowed",
    "explicit_tag": "tags are not allowed",
    "timeout_out_of_bounds": "gitlab_api=999",
    "max_iterations_9": "max_engineering_iterations",
    "non_retryable_retried": "GIT_CONFLICT is non-retryable",
    "unknown_category": "SOMETHING_NEW",
    "unknown_top_key": "notes",
    "wrong_type": "version",
    "merge_gate": "never made by the factory",
    "forbidden_key_nested": "restriction is not configurable",
    "comment_not_subset": "subset",
}


def test_raw_broken_fixtures_fail_closed(tmp_path):
    for case in sorted(RAW_CASES):
        overlay = BROKEN_DIR / case
        raw = {p.name: p.read_text(encoding="utf-8") for p in overlay.glob("*.yaml")}
        directory = write_policy_dir(tmp_path / case, raw=raw)
        err = expect_load_error(directory, contains=RAW_CASES[case])
        assert err.file in raw  # the error names the offending file


def test_every_raw_fixture_is_covered():
    assert {p.name for p in BROKEN_DIR.iterdir() if p.is_dir()} == set(RAW_CASES)


@pytest.mark.parametrize("name", [SEC, RET, APP])
def test_missing_file(tmp_path, name):
    directory = write_policy_dir(tmp_path / "p")
    (directory / name).unlink()
    expect_load_error(directory, contains="missing")


def test_missing_directory(tmp_path):
    expect_load_error(tmp_path / "nope", contains="does not exist")


def test_directory_is_a_file(tmp_path):
    f = tmp_path / "file"
    f.write_text("x")
    expect_load_error(f, contains="not a directory")


def test_oversized_file(tmp_path):
    directory = write_policy_dir(tmp_path / "p")
    with (directory / APP).open("a") as fh:
        fh.write("#" + "x" * (300 * 1024) + "\n")
    expect_load_error(directory, contains="limit")


def test_non_utf8_file(tmp_path):
    directory = write_policy_dir(tmp_path / "p")
    (directory / APP).write_bytes(b"version: 1\n\xff\xfe\n")
    expect_load_error(directory, contains="utf-8")


def test_unknown_extra_files_are_ignored(tmp_path):
    directory = write_policy_dir(tmp_path / "p")
    (directory / "notes.yaml").write_text("anything: [goes")
    (directory / "README.txt").write_text("hi")
    assert load(directory).approval.version == 1


# ----- semantic mutations of the security policy -------------------------------------------


def _sec(path: list[Any], value: Any):
    def mutate(trees: dict[str, Any]) -> None:
        node = trees[SEC]
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    return mutate


SEMANTIC_CASES = [
    ("unknown_nested_key", _sec(["branches", "max_lenght"], 50), "max_lenght"),
    ("unknown_top_key", _sec(["extras"], {}), "extras"),
    ("wrong_type_int_as_str", _sec(["commands", "max_args"], "64"), "max_args"),
    ("wrong_type_bool", _sec(["sandbox", "git_read_only"], "yes"), "git_read_only"),
    ("invalid_regex", _sec(["commands", "denied_patterns"], ["(unclosed"]), "invalid regex"),
    (
        "invalid_branch_regex",
        _sec(["branches", "name_pattern"], "^ai-factory/[a-"),
        "invalid regex",
    ),
    ("executable_with_slash", _sec(["commands", "denied_executables"], ["/usr/bin/curl"]), "bare"),
    ("executable_with_space", _sec(["commands", "denied_executables"], ["rm -rf"]), "bare"),
    ("require_bare_false", _sec(["commands", "require_bare_executable"], False), "require_bare"),
    ("max_args_too_big", _sec(["commands", "max_args"], 10_000), "max_args"),
    (
        "unknown_context",
        _sec(["commands", "contexts", "root_shell"], {"allowed_executables": ["ls"]}),
        "unknown command contexts",
    ),
    (
        "allowed_and_denied",
        _sec(["commands", "contexts", "validation"], {"allowed_executables": ["python", "curl"]}),
        "denied",
    ),
    ("pids_out_of_bounds", _sec(["sandbox", "limits", "pids"], 999_999), "pids"),
    ("bad_memory", _sec(["sandbox", "limits", "memory"], "lots"), "memory"),
    ("ceiling_below_limit", _sec(["sandbox", "ceilings", "memory"], "1g"), "ceilings.memory"),
    ("bridge_default", _sec(["sandbox", "network", "default_mode"], "bridge"), "default_mode"),
    ("bad_domain", _sec(["sandbox", "network", "egress_allowlist"], ["*.evil"]), "egress domain"),
    ("prefix_mismatch", _sec(["branches", "required_prefix"], "bot/"), "required_prefix"),
    ("unanchored_pattern", _sec(["branches", "name_pattern"], "ai-factory/.*"), "anchored"),
    ("bad_glob", _sec(["branches", "protected_globs"], ["../*"]), "glob"),
    (
        "bad_env_name",
        _sec(["credentials", "components", "database", "allowed"], ["database-url"]),
        "environment variable name",
    ),
    ("unknown_component", _sec(["credentials", "components", "ci"], {"allowed": []}), "unknown"),
    ("unknown_agent", _sec(["tools", "agents", "hacker"], {"allowed": []}), "unknown agents"),
    (
        "unknown_tool",
        _sec(["tools", "agents", "reviewer"], {"allowed": ["teleport"]}),
        "unknown tool",
    ),
    (
        "shell_without_context",
        _sec(["tools", "agents", "engineer"], {"allowed": ["shell"]}),
        "shell_context",
    ),
    ("wrong_version", _sec(["version"], 2), "version"),
]


def test_semantic_errors_fail_closed(tmp_path):
    for case, mutate, message in SEMANTIC_CASES:
        expect_load_error(write_policy_dir(tmp_path / case, mutate), contains=message)


def test_never_allowed_tool_in_yaml_is_an_invariant_error(tmp_path):
    for tool in sorted(NEVER_ALLOWED_TOOLS):
        directory = write_policy_dir(
            tmp_path / tool, _sec(["tools", "agents", "engineer"], {"allowed": [tool]})
        )
        expect_load_error(directory, contains="can never be granted", rule_id="policy.invariant")


@pytest.mark.parametrize("where", ["top", "nested", "deep"])
def test_forbidden_yaml_keys_at_any_depth(tmp_path, where):
    for key in sorted(FORBIDDEN_YAML_KEYS):

        def mutate(trees: dict[str, Any], key: str = key) -> None:
            target = {
                "top": trees[SEC],
                "nested": trees[SEC]["branches"],
                "deep": trees[RET]["retries"]["by_category"]["TIMEOUT"],
            }[where]
            target[key] = True

        err = expect_load_error(
            write_policy_dir(tmp_path / f"{key}-{where}", mutate),
            contains="restriction is not configurable",
            rule_id="policy.invariant",
        )
        assert err.details["key"] == key


def test_credential_invariants(tmp_path):
    for component, name in [
        ("agents", "OPENROUTER_API_KEY"),
        ("sandbox_container", "GITLAB_WRITE_TOKEN"),
        ("sandbox_container", "DATABASE_URL"),
        ("llm_client", "PROD_OPENAI_KEY"),
        ("gitlab_module", "DEPLOY_TOKEN"),
        ("database", "AWS_SECRET_ACCESS_KEY"),
    ]:

        def mutate(trees: dict[str, Any], component: str = component, name: str = name) -> None:
            trees[SEC]["credentials"]["components"][component]["allowed"].append(name)

        expect_load_error(
            write_policy_dir(tmp_path / "p", mutate),
            contains="not configurable",
            rule_id="policy.invariant",
        )


def test_policy_dir_inside_workspace_root(tmp_path):
    root = tmp_path / "workspaces"
    directory = write_policy_dir(root / "wf" / "policies")
    with pytest.raises(PolicyLoadError) as exc:
        load_policy(directory, workspace_root=root)
    assert "inside FACTORY_WORKSPACE_ROOT" in str(exc.value)
    assert exc.value.rule_id == "policy.invariant"
    with pytest.raises(PolicyLoadError):
        load_policy(root, workspace_root=root)  # equal to the root


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions only")
def test_group_writable_file_rejected(tmp_path, monkeypatch):
    # A group other people belong to (the owner's private group is allowed: see the next test).
    monkeypatch.setattr(
        "gtaf_factory.policy_engine.loader._is_private_group", lambda gid, uid: False
    )
    directory = write_policy_dir(tmp_path / "p")
    os.chmod(directory / SEC, 0o664)
    expect_load_error(directory, contains="writable")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions only")
def test_group_write_by_the_owners_private_group_is_allowed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "gtaf_factory.policy_engine.loader._is_private_group", lambda gid, uid: True
    )
    directory = write_policy_dir(tmp_path / "p")
    os.chmod(directory / SEC, 0o664)
    load_policy(directory, workspace_root=TEST_WORKSPACE_ROOT)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions only")
def test_world_writable_directory_rejected(tmp_path):
    directory = write_policy_dir(tmp_path / "p")
    os.chmod(directory, 0o777)
    expect_load_error(directory, contains="writable")


def test_symlinked_policy_file_rejected(tmp_path):
    directory = write_policy_dir(tmp_path / "p")
    target = tmp_path / "elsewhere.yaml"
    shutil.move(directory / APP, target)
    try:
        (directory / APP).symlink_to(target)
    except OSError:
        pytest.skip("cannot create symlinks here")
    expect_load_error(directory, contains="symlink")


# ----- immutability -------------------------------------------------------------------------


def test_loaded_models_are_immutable():
    loaded = load(VALID_DIR)
    with pytest.raises(ValidationError):
        loaded.security.branches.max_length = 1  # type: ignore[misc]
    with pytest.raises(TypeError):
        loaded.security.commands.contexts["validation"] = None  # type: ignore[index]
    with pytest.raises(TypeError):
        loaded.security.credentials.components["agents"] = None  # type: ignore[index]
    with pytest.raises((TypeError, AttributeError)):  # read-only mapping: no clear()
        loaded.retry.retries.by_category.clear()  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        loaded.security.commands.denied_executables.append("x")  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):
        loaded.security.tools.agents["engineer"].allowed = ()  # type: ignore[misc]
    with pytest.raises(TypeError):
        loaded.fingerprint.files["x"] = "y"  # type: ignore[index]
    with pytest.raises(AttributeError):
        loaded.fingerprint.sha256 = "0"  # type: ignore[misc]
    engine = make_engine()
    with pytest.raises(AttributeError):
        engine.effective_protected_branches.add("x")  # type: ignore[attr-defined]
    assert not hasattr(engine, "reload")


# ----- effective sets: YAML can only add ----------------------------------------------------


def test_yaml_cannot_remove_main_or_master(tmp_path):
    def strip(trees: dict[str, Any]) -> None:
        trees[SEC]["branches"]["additional_protected"] = []
        trees[SEC]["branches"]["protected_globs"] = []

    engine = make_engine(write_policy_dir(tmp_path / "p", strip))
    assert ALWAYS_PROTECTED_BRANCHES <= engine.effective_protected_branches
    assert engine.is_protected_branch("main") and engine.is_protected_branch("master")


def test_yaml_cannot_remove_forbidden_file_patterns(tmp_path):
    for pattern in MIN_FORBIDDEN_FILE_PATTERNS:
        engine = make_engine(
            write_policy_dir(
                tmp_path / "p", _sec(["sandbox", "additional_forbidden_file_patterns"], [])
            )
        )
        assert pattern in engine.forbidden_file_patterns()


def test_yaml_cannot_remove_production_patterns(tmp_path):
    for pattern in MIN_PRODUCTION_CREDENTIAL_PATTERNS:
        engine = make_engine(
            write_policy_dir(
                tmp_path / "p", _sec(["credentials", "additional_production_patterns"], [])
            )
        )
        assert pattern in engine.effective_production_patterns()


def test_yaml_additions_are_applied(tmp_path):
    def add(trees: dict[str, Any]) -> None:
        trees[SEC]["branches"]["additional_protected"].append("qa")
        trees[SEC]["sandbox"]["additional_forbidden_file_patterns"].append("*.secret")
        trees[SEC]["credentials"]["additional_production_patterns"] = ["^LIVE_"]

    engine = make_engine(write_policy_dir(tmp_path / "p", add))
    assert "qa" in engine.effective_protected_branches
    assert "*.secret" in engine.forbidden_file_patterns()
    assert "^LIVE_" in engine.effective_production_patterns()


# ----- fingerprint --------------------------------------------------------------------------


def test_fingerprint_stable_across_formatting(tmp_path):
    original = load(VALID_DIR).fingerprint
    reformatted = write_policy_dir(tmp_path / "p", lambda trees: None)  # re-dumped: new layout
    with (reformatted / SEC).open("a") as fh:
        fh.write("\n# a trailing comment\n\n")
    again = load(reformatted).fingerprint
    assert again.sha256 == original.sha256
    assert again.files[SEC] != original.files[SEC]  # file bytes differ, semantics do not


def test_fingerprint_stable_across_key_order(tmp_path):
    def reorder(trees: dict[str, Any]) -> None:
        sec = trees[SEC]
        trees[SEC] = dict(reversed(list(sec.items())))
        trees[SEC]["sandbox"] = dict(reversed(list(sec["sandbox"].items())))

    assert (
        load(write_policy_dir(tmp_path / "p", reorder)).fingerprint.sha256
        == load(VALID_DIR).fingerprint.sha256
    )


def test_fingerprint_changes_when_a_value_changes(tmp_path):
    changed = load(write_policy_dir(tmp_path / "p", _sec(["commands", "max_args"], 63)))
    assert changed.fingerprint.sha256 != load(VALID_DIR).fingerprint.sha256


def test_fingerprint_has_per_file_hashes():
    fp = load(VALID_DIR).fingerprint
    assert set(fp.files) == {SEC, RET, APP}
    assert all(len(h) == 64 for h in fp.files.values()) and len(fp.sha256) == 64
    assert fp.to_dict()["loaded_at"]


# ----- CLI ----------------------------------------------------------------------------------


def test_cli_validate_succeeds_on_shipped_policy(capsys):
    shipped = Path(__file__).resolve().parents[2] / "gtaf_factory" / "policies"
    assert cli_main(["--dir", str(shipped), "validate"]) == 0
    out = capsys.readouterr().out
    assert "fingerprint:" in out and "main" in out


def test_cli_validate_fails_on_each_broken_fixture(tmp_path, capsys):
    for case in sorted(RAW_CASES):
        raw = {p.name: p.read_text(encoding="utf-8") for p in (BROKEN_DIR / case).glob("*.yaml")}
        directory = write_policy_dir(tmp_path / case, raw=raw)
        assert cli_main(["--dir", str(directory), "validate"]) == 1
        assert "INVALID" in capsys.readouterr().err


def test_cli_check_command(capsys):
    assert (
        cli_main(
            [
                "--dir",
                str(VALID_DIR),
                "check-command",
                "--context",
                "validation",
                "--",
                "pytest",
                "-q",
            ]
        )
        == 0
    )
    assert '"allowed": true' in capsys.readouterr().out
    assert (
        cli_main(
            ["--dir", str(VALID_DIR), "check-command", "--context", "validation", "--", "curl", "x"]
        )
        == 1
    )
    assert "command.denied_executable" in capsys.readouterr().out
