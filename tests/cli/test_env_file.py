"""Editing .env from the CLI: allow-listed keys, validated, atomic, minimal, never un-ignored."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gtaf_factory.cli import env_file
from gtaf_factory.cli.env_file import EnvFileError, apply, describe

ORIGINAL = (
    "# Database\n"
    "DATABASE_URL=postgresql+psycopg://u:p@localhost:5432/db\n"
    "\n"
    "# GitLab\n"
    "GITLAB_TARGET_PROJECT=old/project\n"
    "GITLAB_READ_TOKEN=glpat-"
    "old-read-token-0000\n"
    "ENGINEERING_TEST_COMMAND=node --test\n"
)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / ".env"
    path.write_text(ORIGINAL, encoding="utf-8")
    monkeypatch.setattr(env_file, "is_git_ignored", lambda _p: True)
    return path


def test_only_the_changed_line_is_rewritten(env: Path) -> None:
    changed = apply(env, {"GITLAB_TARGET_PROJECT": "new/project"})

    assert changed == ["GITLAB_TARGET_PROJECT"]
    assert env.read_text(encoding="utf-8") == ORIGINAL.replace("old/project", "new/project")


def test_a_missing_key_is_appended(env: Path) -> None:
    apply(env, {"GITLAB_BASE_BRANCH": "develop"})

    assert env.read_text(encoding="utf-8") == ORIGINAL + "GITLAB_BASE_BRANCH=develop\n"


def test_an_unchanged_value_writes_nothing(env: Path) -> None:
    before = env.stat().st_mtime_ns
    assert apply(env, {"GITLAB_TARGET_PROJECT": "old/project"}) == []
    assert env.stat().st_mtime_ns == before


@pytest.mark.parametrize(
    ("updates", "reason"),
    [
        ({"SANDBOX_NETWORK_MODE": "bridge"}, "cannot be changed"),
        ({"GITLAB_ALLOW_ELEVATED_ACCESS": "true"}, "cannot be changed"),
        ({"GITLAB_URL": "http://gitlab.example.com"}, "GITLAB_URL"),
        ({"GITLAB_URL": "https://user:pw@gitlab.example.com"}, "GITLAB_URL"),
        ({"GITLAB_READ_TOKEN": "abc\nEVIL=1"}, "line breaks"),
        ({"GITLAB_READ_TOKEN": " padded "}, "spaces"),
    ],
)
def test_refused_changes_leave_the_file_untouched(
    env: Path, updates: dict[str, str], reason: str
) -> None:
    with pytest.raises(EnvFileError) as raised:
        apply(env, updates)

    assert reason in str(raised.value)
    assert env.read_text(encoding="utf-8") == ORIGINAL
    assert "EVIL" not in str(raised.value) and "pw@" not in str(raised.value)


def test_secrets_are_described_as_set_or_not_set_only(env: Path) -> None:
    shown = dict((key.name, value) for key, value in describe(env))

    assert shown["GITLAB_READ_TOKEN"] == "set"
    assert shown["GITLAB_WRITE_TOKEN"] == "not set"
    assert shown["GITLAB_TARGET_PROJECT"] == "old/project"
    assert "glpat-" + "old-read-token-0000" not in repr(shown)


def test_no_temporary_or_backup_file_is_left_behind(env: Path) -> None:
    apply(env, {"GITLAB_READ_TOKEN": "glpat-" + "new-read-token-1111"})

    assert sorted(p.name for p in env.parent.iterdir()) == [".env"]
    assert "glpat-" + "new-read-token-1111" in env.read_text(encoding="utf-8")


def test_values_that_need_quotes_round_trip(env: Path) -> None:
    apply(env, {"OPENCODE_MODEL": 'model "with" spaces # and hash'})

    assert env_file.read_values(env)["OPENCODE_MODEL"] == 'model "with" spaces # and hash'


def test_a_file_that_git_would_commit_is_refused(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / ".env"
    path.write_text(ORIGINAL, encoding="utf-8")

    with pytest.raises(EnvFileError, match="not git-ignored"):
        apply(path, {"GITLAB_TARGET_PROJECT": "new/project"})
    assert path.read_text(encoding="utf-8") == ORIGINAL

    (tmp_path / ".gitignore").write_text(".env\n", encoding="utf-8")
    assert apply(path, {"GITLAB_TARGET_PROJECT": "new/project"}) == ["GITLAB_TARGET_PROJECT"]
