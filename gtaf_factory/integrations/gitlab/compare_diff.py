"""Build the review's ``DiffResult`` from a GitLab compare, without a clone.

``GitLabService.get_diff`` diffs a checked-out workspace with git. When the clone itself fails (a
dropped connection half-way through a large transfer: ``early EOF``, exit 128), the same diff can
be read over the API in two small requests (``GitLabApi.compare_diff``). This turns that answer
into the same ``DiffResult`` shape, under the same byte budget and the same rule: smallest change
first, a patch that does not fit is cut at a line end (``patch_truncated``), and the files left
without a patch are listed in ``omitted_files`` so the Reviewer knows what it did not see.

Pure: no I/O. The patch text GitLab returns has no file header, so one is added
(``diff --git a/... b/...``, ``--- a/...``, ``+++ b/...``) to match what git prints.
"""

from __future__ import annotations

from gtaf_factory.integrations.gitlab.api_client import CompareDiffResult, CompareFileDiff
from gtaf_factory.integrations.gitlab.models import DiffResult, DiffStatus, FileDiff

#: Below this many bytes left a patch is not worth starting (same as the git path).
MIN_USEFUL_PATCH_BYTES = 256


def _status(d: CompareFileDiff) -> DiffStatus:
    if d.new_file:
        return DiffStatus.ADDED
    if d.deleted_file:
        return DiffStatus.DELETED
    if d.renamed_file:
        return DiffStatus.RENAMED
    return DiffStatus.MODIFIED


def _is_binary(d: CompareFileDiff) -> bool:
    return d.diff.lstrip().startswith("Binary files") or (
        not d.diff and not d.too_large and not d.deleted_file and not d.new_file
    )


def _counts(diff: str) -> tuple[int, int]:
    added = removed = 0
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _patch(d: CompareFileDiff) -> str:
    old = "/dev/null" if d.new_file else f"a/{d.old_path}"
    new = "/dev/null" if d.deleted_file else f"b/{d.new_path}"
    body = d.diff if d.diff.endswith("\n") or not d.diff else d.diff + "\n"
    return f"diff --git a/{d.old_path} b/{d.new_path}\n--- {old}\n+++ {new}\n{body}"


def diff_from_compare(compare: CompareDiffResult, budget: int) -> DiffResult:
    """The ``DiffResult`` for ``compare`` within ``budget`` bytes of patch text."""
    files: list[FileDiff] = []
    patches: list[str | None] = []
    for d in compare.diffs:
        binary = _is_binary(d)
        added, removed = (0, 0) if binary else _counts(d.diff)
        files.append(
            FileDiff(
                path=d.new_path,
                old_path=d.old_path if d.renamed_file else None,
                status=_status(d),
                additions=added,
                deletions=removed,
                is_binary=binary,
            )
        )
        patches.append(None if binary or d.too_large else _patch(d))

    order = sorted(
        (i for i, f in enumerate(files) if not f.is_binary),
        key=lambda i: (files[i].additions + files[i].deletions, files[i].path),
    )
    omitted: list[str] = []
    remaining = budget
    for i in order:
        f, patch = files[i], patches[i]
        if patch is None or remaining < MIN_USEFUL_PATCH_BYTES:
            files[i] = f.model_copy(update={"patch_truncated": True})
            omitted.append(f.path)
            continue
        data = patch.encode("utf-8")
        if len(data) <= remaining:
            files[i] = f.model_copy(update={"patch": patch})
            remaining -= len(data)
            continue
        cut = data[:remaining]
        newline = cut.rfind(b"\n")
        if newline > 0:
            cut = cut[: newline + 1]
        files[i] = f.model_copy(
            update={"patch": cut.decode("utf-8", "ignore"), "patch_truncated": True}
        )
        remaining = 0
    return DiffResult(
        base_sha=compare.base_sha or compare.head_sha,
        head_sha=compare.head_sha,
        files=files,
        files_changed=len(files),
        total_additions=sum(f.additions for f in files),
        total_deletions=sum(f.deletions for f in files),
        truncated=bool(omitted) or any(f.patch_truncated for f in files),
        omitted_files=omitted,
        max_bytes=budget,
    )
