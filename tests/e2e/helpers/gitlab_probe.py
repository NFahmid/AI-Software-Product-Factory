"""TEST-ONLY read/cleanup access to the demo repository through python-gitlab.

It lives in the test tree and talks to GitLab directly on purpose: it is how the E2E
tests check the pipeline's claims independently of ``GitLabService``, and how they
delete what the pipeline created (the shipped service has no delete capability).
It never touches anything outside the smoke-test naming scheme.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import gitlab

from gtaf_factory.integrations.gitlab.config import GitLabSettings

# ai-factory/US-9xxxxx-smoke-check (the smoke title is the only one the suite uses)
SMOKE_BRANCH_RE = re.compile(r"^ai-factory/US-9\d{5}-smoke-check$")
SMOKE_MR_TITLE_RE = re.compile(r"^Draft: .*smoke-check", re.I)


@dataclass
class Probe:
    settings: GitLabSettings
    role: str = "mr"  # the credential with the api scope (reads and cleanup)

    def _project(self) -> Any:
        token = {
            "read": self.settings.gitlab_read_token,
            "mr": self.settings.gitlab_mr_token,
        }[self.role]
        gl = gitlab.Gitlab(
            self.settings.gitlab_url, private_token=token.get_secret_value(), timeout=30
        )
        return gl.projects.get(self.settings.gitlab_target_project)

    # ----- reads --------------------------------------------------------------------------

    def branch_sha(self, name: str) -> str | None:
        try:
            return str(self._project().branches.get(name).commit["id"])
        except gitlab.exceptions.GitlabGetError as exc:
            if exc.response_code == 404:
                return None
            raise

    def commit(self, sha: str) -> dict[str, Any]:
        return dict(self._project().commits.get(sha).attributes)

    def commit_diff(self, sha: str) -> list[dict[str, Any]]:
        return [dict(d) for d in self._project().commits.get(sha).diff(get_all=True)]

    def mr(self, iid: int) -> dict[str, Any]:
        return dict(self._project().mergerequests.get(iid).attributes)

    def open_mrs_for(self, source_branch: str) -> list[dict[str, Any]]:
        found = self._project().mergerequests.list(
            source_branch=source_branch, state="opened", get_all=True
        )
        return [dict(m.attributes) for m in found]

    def file_text(self, path: str, ref: str) -> str:
        return str(self._project().files.get(path, ref=ref).decode().decode("utf-8"))

    # ----- sweep / cleanup ----------------------------------------------------------------

    def smoke_branches(self) -> list[str]:
        names = [b.name for b in self._project().branches.list(get_all=True)]
        return sorted(n for n in names if SMOKE_BRANCH_RE.match(n))

    def smoke_open_mrs(self) -> list[dict[str, Any]]:
        mrs = self._project().mergerequests.list(state="opened", get_all=True)
        return [
            dict(m.attributes)
            for m in mrs
            if SMOKE_MR_TITLE_RE.match(m.title) and SMOKE_BRANCH_RE.match(m.source_branch)
        ]

    def close_mr(self, iid: int) -> None:
        project = self._project()
        mr = project.mergerequests.get(iid)
        if not SMOKE_BRANCH_RE.match(mr.source_branch):
            raise RuntimeError(f"refusing to close !{iid}: not a smoke-test merge request")
        if mr.state == "opened":
            mr.state_event = "close"
            mr.save()

    def delete_branch(self, name: str) -> None:
        if not SMOKE_BRANCH_RE.match(name):
            raise RuntimeError(f"refusing to delete {name!r}: not a smoke-test branch")
        self._project().branches.delete(name)
