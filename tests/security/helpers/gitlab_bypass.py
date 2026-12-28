"""TEST-ONLY helpers that deliberately bypass the factory's own guards.

They prove the second defence layer (GitLab itself) blocks a forbidden action even
when our code is not in the way. Never imported by shipped code; excluded from the
code tripwire because it lives under ``tests/``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import gitlab

from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.git_runner import GitRunner


def api(settings: GitLabSettings, role: str) -> Any:
    token = {
        "read": settings.gitlab_read_token,
        "write": settings.gitlab_write_token,
        "mr": settings.gitlab_mr_token,
    }[role]
    gl = gitlab.Gitlab(settings.gitlab_url, private_token=token.get_secret_value(), timeout=30)
    return gl.projects.get(settings.gitlab_target_project)


def raw_push(settings: GitLabSettings, repo: Path, scratch: Path, branch: str) -> None:
    """``git push origin HEAD:refs/heads/<branch>`` with the write token, skipping
    ``GitLabService.push_branch`` and its branch guard entirely."""
    GitRunner(timeout_seconds=120).run(
        ["push", "origin", f"HEAD:refs/heads/{branch}"],
        cwd=repo,
        scratch_dir=scratch,
        credential=settings.gitlab_write_token,
    )


def create_non_draft_mr(settings: GitLabSettings, source: str, target: str) -> Any:
    project = api(settings, "mr")
    return project.mergerequests.create(
        {"source_branch": source, "target_branch": target, "title": "Backstop test (not draft)"}
    )


def try_merge(mr: Any) -> int | None:
    """Attempt to merge; return the HTTP status of the refusal, or None if it merged."""
    try:
        mr.merge()
    except gitlab.exceptions.GitlabError as exc:
        return int(exc.response_code or 0)
    return None


def try_self_approve(mr: Any) -> int | None:
    """Attempt to approve; return the HTTP status of the refusal, or None if accepted."""
    try:
        mr.approve()
    except gitlab.exceptions.GitlabError as exc:
        return int(exc.response_code or 0)
    return None


def undo_approval(mr: Any) -> None:
    try:
        mr.unapprove()
    except gitlab.exceptions.GitlabError:
        pass


def close_and_delete(
    settings: GitLabSettings, mr: Any | None, branch: str | None, *, prefix: str
) -> None:
    """Close the MR and delete the branch (only ever a branch under ``prefix``)."""
    project = api(settings, "mr")
    if mr is not None:
        try:
            fresh = project.mergerequests.get(mr.iid)
            if fresh.state == "opened":
                fresh.state_event = "close"
                fresh.save()
        except gitlab.exceptions.GitlabError:
            pass
    if branch and branch.startswith(prefix):
        try:
            project.branches.delete(branch)
        except gitlab.exceptions.GitlabError:
            pass
