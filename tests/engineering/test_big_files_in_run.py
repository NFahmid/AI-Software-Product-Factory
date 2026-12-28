"""A repository's own big file must not fail an engineering run.

A Flutter workflow failed its policy check because the integrity check refused every file over
5 MiB: the repository's 8.7 MB database, the build cache and the fetched packages, none of which
the agent had touched. The integrity check has no per-file size limit now.
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session

from tests.engineering.failure_support import run
from tests.engineering.run_support import make_run_env

SIX_MIB = "x" * (6 * 1024 * 1024)  # above the policy's 5 MiB file limit


def test_a_big_file_the_repository_already_had_does_not_fail_the_run(
    tmp_path: Path, db: Session
) -> None:
    env = make_run_env(tmp_path, db, repo_overrides={"data.bin": SIX_MIB})

    result = run(env)

    assert result.status == "SUCCEEDED", result.error_message
    assert result.error_category is None
