"""``FakeDiffSource``: a ``DiffSource`` that keeps the real adapter's contract, without GitLab.

``gtaf_factory.orchestrator.review.gitlab_diff.GitLabDiffSource`` promises: a diff of exactly the commit the
engineering run recorded (anything else is ``DiffUnavailableError`` with ``HEAD_MISMATCH``), within
``max_bytes`` with ``truncated`` and ``omitted_files`` saying what is missing, and every failure as
a ``DiffUnavailableError`` with a reason and a ``retryable`` flag. This fake does the same from
canned files, so a test that uses it cannot pass on behaviour the real adapter does not have.
``tests/review_loop/test_gitlab_diff.py`` runs one contract suite against both.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from gtaf_factory.database.models.artefact import Artefact
from gtaf_factory.integrations.gitlab.models import DiffResult, DiffStatus, FileDiff
from gtaf_factory.orchestrator.review.gitlab_diff import DiffFailureReason, DiffUnavailableError

BASE_SHA = "b" * 40
MIN_USEFUL_PATCH_BYTES = 256  # the integration's own floor (``_MIN_USEFUL_PATCH_BYTES``)


def default_files() -> list[FileDiff]:
    return [
        FileDiff(
            path="app.py",
            status=DiffStatus.MODIFIED,
            additions=3,
            deletions=0,
            patch="@@ -1,2 +1,5 @@\n def f():\n+    return 1\n+\n+# done\n",
        ),
        FileDiff(
            path="test_app.py",
            status=DiffStatus.MODIFIED,
            additions=2,
            deletions=0,
            patch="@@ -1 +1,3 @@\n+def test_f():\n+    assert True\n",
        ),
    ]


class FakeDiffSource:
    def __init__(
        self,
        files: Sequence[FileDiff] | None = None,
        *,
        head_sha: str | None = None,
        failures: Sequence[Exception] = (),
    ) -> None:
        self._files = list(files) if files is not None else default_files()
        self._head_sha = head_sha  # None: the run's own commit (a faithful diff)
        self._failures = list(failures)  # raised one per call, in order, before succeeding
        self.calls: list[tuple[uuid.UUID, uuid.UUID, int]] = []

    def get_diff(
        self, workflow_id: uuid.UUID, engineering_run: Artefact, max_bytes: int
    ) -> DiffResult:
        self.calls.append((workflow_id, engineering_run.artefact_id, max_bytes))
        if self._failures:
            raise self._failures.pop(0)
        commit = engineering_run.content.get("commit_sha")
        if not isinstance(commit, str) or not commit:
            raise DiffUnavailableError(
                DiffFailureReason.RUN_RECORD_INCOMPLETE, "the run records no commit_sha"
            )
        head = self._head_sha or commit
        if head != commit:
            raise DiffUnavailableError(
                DiffFailureReason.HEAD_MISMATCH,
                f"the branch head is {head[:12]}, not the run's commit {commit[:12]}",
            )
        return _within_budget(self._files, head, max_bytes)


def _within_budget(files: list[FileDiff], head: str, budget: int) -> DiffResult:
    """Smallest patch first, as the real integration does; cut or omit what does not fit."""
    remaining = budget
    shown: dict[str, FileDiff] = {}
    omitted: list[str] = []
    for f in sorted(files, key=lambda x: (x.additions + x.deletions, x.path)):
        size = len(f.patch.encode("utf-8"))
        if f.is_binary or size <= remaining:
            shown[f.path] = f
            remaining -= 0 if f.is_binary else size
        elif remaining >= MIN_USEFUL_PATCH_BYTES:
            cut = f.patch.encode("utf-8")[:remaining].decode("utf-8", "ignore")
            cut = cut[: cut.rfind("\n") + 1] if "\n" in cut else cut
            shown[f.path] = f.model_copy(update={"patch": cut, "patch_truncated": True})
            remaining = 0
        else:
            shown[f.path] = f.model_copy(update={"patch": "", "patch_truncated": True})
            omitted.append(f.path)
    ordered = [shown[f.path] for f in files]
    return DiffResult(
        base_sha=BASE_SHA,
        head_sha=head,
        files=ordered,
        files_changed=len(ordered),
        total_additions=sum(f.additions for f in ordered),
        total_deletions=sum(f.deletions for f in ordered),
        truncated=bool(omitted) or any(f.patch_truncated for f in ordered),
        omitted_files=omitted,
        max_bytes=budget,
    )
