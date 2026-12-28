"""The review diff built from a GitLab compare (no clone): same shape and budget as git's."""

from __future__ import annotations

from gtaf_factory.integrations.gitlab.api_client import CompareDiffResult, CompareFileDiff
from gtaf_factory.integrations.gitlab.compare_diff import diff_from_compare
from gtaf_factory.integrations.gitlab.models import DiffStatus

BASE, HEAD = "b" * 40, "c" * 40


def compare(*diffs: CompareFileDiff) -> CompareDiffResult:
    return CompareDiffResult(base_sha=BASE, head_sha=HEAD, diffs=diffs)


def test_statuses_counts_and_headers_match_what_git_prints() -> None:
    result = diff_from_compare(
        compare(
            CompareFileDiff("a.py", "a.py", "@@ -1,2 +1,2 @@\n-x = 1\n+x = 2\n y = 3\n"),
            CompareFileDiff("new.py", "new.py", "@@ -0,0 +1 @@\n+z = 1\n", new_file=True),
            CompareFileDiff("old.py", "old.py", "@@ -1 +0,0 @@\n-gone\n", deleted_file=True),
            CompareFileDiff("was.py", "now.py", "", renamed_file=True),
        ),
        100_000,
    )

    by_path = {f.path: f for f in result.files}
    assert by_path["a.py"].status is DiffStatus.MODIFIED
    assert (by_path["a.py"].additions, by_path["a.py"].deletions) == (1, 1)
    assert by_path["a.py"].patch.startswith("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n")
    assert by_path["new.py"].status is DiffStatus.ADDED
    assert "--- /dev/null" in by_path["new.py"].patch
    assert by_path["old.py"].status is DiffStatus.DELETED
    assert "+++ /dev/null" in by_path["old.py"].patch
    assert by_path["now.py"].status is DiffStatus.RENAMED and by_path["now.py"].old_path == "was.py"
    assert (result.base_sha, result.head_sha) == (BASE, HEAD)
    assert result.files_changed == 4 and result.total_additions == 2
    assert not result.truncated


def test_binary_and_too_large_files_say_what_is_missing() -> None:
    result = diff_from_compare(
        compare(
            CompareFileDiff(
                "logo.png", "logo.png", "Binary files a/logo.png and b/logo.png differ\n"
            ),
            CompareFileDiff("data.json", "data.json", "", too_large=True),
        ),
        100_000,
    )

    by_path = {f.path: f for f in result.files}
    assert by_path["logo.png"].is_binary and by_path["logo.png"].patch == ""
    assert by_path["data.json"].patch_truncated
    assert result.omitted_files == ["data.json"] and result.truncated


def test_the_byte_budget_cuts_at_a_line_end_smallest_change_first() -> None:
    small = CompareFileDiff("small.py", "small.py", "@@ -1 +1 @@\n-a\n+b\n")
    big_body = "@@ -0,0 +1,400 @@\n" + "".join(f"+line {i}\n" for i in range(400))
    big = CompareFileDiff("big.py", "big.py", big_body, new_file=True)

    result = diff_from_compare(compare(big, small), 1_000)

    by_path = {f.path: f for f in result.files}
    assert by_path["small.py"].patch and not by_path["small.py"].patch_truncated
    assert by_path["big.py"].patch_truncated and by_path["big.py"].patch.endswith("\n")
    total = sum(len(f.patch.encode()) for f in result.files)
    assert total <= 1_000 and result.truncated
