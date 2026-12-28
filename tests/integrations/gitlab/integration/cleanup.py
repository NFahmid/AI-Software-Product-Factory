"""TEST-ONLY cleanup of branches and MRs created by the integration suite.

This deliberately lives in the test tree and talks to python-gitlab directly so
that the shipped ``GitLabService`` keeps no delete capability. It needs the MR
(api scope) credential; deleting an unprotected ``ai-factory/`` branch is
permitted for Developers. It refuses to touch anything outside the prefix.
"""

from __future__ import annotations

import gitlab

from gtaf_factory.integrations.gitlab.config import GitLabSettings


class TestOnlyCleanup:
    __test__ = False  # not a pytest test class

    def __init__(self, settings: GitLabSettings, *, branch_prefix: str) -> None:
        self._settings = settings
        self._prefix = branch_prefix
        self._branches: list[str] = []
        self._mr_iids: list[int] = []

    def track_branch(self, name: str) -> None:
        self._branches.append(name)

    def track_mr(self, iid: int) -> None:
        self._mr_iids.append(iid)

    def run(self) -> None:
        gl = gitlab.Gitlab(
            self._settings.gitlab_url,
            private_token=self._settings.gitlab_mr_token.get_secret_value(),
            timeout=30,
        )
        project = gl.projects.get(self._settings.gitlab_target_project)
        for iid in self._mr_iids:
            try:
                mr = project.mergerequests.get(iid)
                mr.state_event = "close"
                mr.save()
            except gitlab.exceptions.GitlabError:
                pass
        prefix = self._prefix
        for name in self._branches:
            if not name.startswith(prefix):
                continue  # never delete anything that is not one of ours
            try:
                project.branches.delete(name)
            except gitlab.exceptions.GitlabError:
                pass
