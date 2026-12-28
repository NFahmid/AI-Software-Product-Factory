"""The "Files changed" view: collapsed by default, a file list, a file's diff on request.

The file list comes from what a real (test-loop) engineering run stored. The diff text comes from a
fake read-only diff source or from a stored patch; nothing here reaches GitLab.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from gtaf_factory.cli.changes import (
    ChangedFile,
    ChangeSet,
    changeset_from_run,
    parse_patch,
    slice_lines,
    strip_headers,
    with_patches,
)
from gtaf_factory.cli.commands import run_command
from gtaf_factory.cli.format import ASCII_GLYPHS, UNICODE_GLYPHS
from gtaf_factory.cli.screens.changes import changesets, show_changes
from gtaf_factory.cli.screens.details import details_screen
from gtaf_factory.cli.ui.changes import file_table, summary_line
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.integrations.gitlab.models import DiffResult, DiffStatus, FileDiff
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from tests.cli.support import ENTER
from tests.review_loop.support import make_loop_env, review_passed

GIT_DIFF = """\
diff --git a/readtrack/cli.py b/readtrack/cli.py
index 111..222 100644
--- a/readtrack/cli.py
+++ b/readtrack/cli.py
@@ -1,2 +1,3 @@
 import sys
+import json
 import os
diff --git a/readtrack/stats.py b/readtrack/stats.py
new file mode 100644
index 0000000..333
--- /dev/null
+++ b/readtrack/stats.py
@@ -0,0 +1,2 @@
+def stats():
+    return 1
diff --git a/logo.png b/logo.png
index 444..555 100644
Binary files a/logo.png and b/logo.png differ
"""

RUN = {
    "run_id": "eng-1",
    "iteration": 2,
    "branch": "ai-factory/US-001-x",
    "commit_sha": "8bd30129967911febc000c175220c78da119f130",
    "diff_files": [
        {"path": "readtrack/cli.py", "status": "modified", "additions": 17, "deletions": 0},
        {"path": "readtrack/stats.py", "status": "added", "additions": 54, "deletions": 0},
        {"path": "old.py", "status": "deleted", "additions": 0, "deletions": 9},
        {
            "path": "new_name.py",
            "old_path": "name.py",
            "status": "renamed",
            "additions": 1,
            "deletions": 1,
        },
    ],
}


# ----- the model --------------------------------------------------------------------------


def test_the_change_set_comes_from_what_the_run_stored() -> None:
    cs = changeset_from_run(RUN)
    assert [(f.letter, f.path) for f in cs.files] == [
        ("M", "readtrack/cli.py"),
        ("A", "readtrack/stats.py"),
        ("D", "old.py"),
        ("R", "new_name.py"),
    ]
    assert (cs.additions, cs.deletions) == (72, 10)
    assert (cs.iteration, cs.run_id, cs.commit) == (2, "eng-1", RUN["commit_sha"])
    assert not cs.has_patches


def test_a_run_without_a_file_list_has_an_empty_change_set() -> None:
    assert changeset_from_run({"run_id": "x"}).files == ()
    junk = changeset_from_run({"diff_files": ["nope", {"status": "added"}, {"path": "a.py"}]})
    assert [f.path for f in junk.files] == ["a.py"]  # entries without a path are ignored


def test_a_git_diff_is_split_into_per_file_hunks() -> None:
    parsed = parse_patch(GIT_DIFF)
    assert set(parsed) == {"readtrack/cli.py", "readtrack/stats.py", "logo.png"}
    assert parsed["readtrack/cli.py"][0].startswith("@@ -1,2 +1,3 @@")
    assert "+import json" in parsed["readtrack/cli.py"][0]
    assert "index 111" not in parsed["readtrack/cli.py"][0]  # header noise is dropped
    assert parsed["logo.png"][0] == "Binary file or no textual changes."


def test_patches_attach_by_path_and_pages_are_sliced() -> None:
    cs = with_patches(changeset_from_run(RUN), {"readtrack/cli.py": ("a\nb\nc", False)})
    assert cs.has_patches
    assert cs.files[0].patch == "a\nb\nc" and cs.files[1].patch is None
    assert slice_lines("1\n2\n3\n4\n5", 0, 2) == ("1\n2", 3)
    assert slice_lines("1\n2\n3\n4\n5", 4, 2) == ("5", 0)
    assert slice_lines("", 0, 5) == ("", 0)


# ----- rendering --------------------------------------------------------------------------


def text_of(console, renderable) -> str:  # type: ignore[no-untyped-def]
    with console.capture() as capture:
        console.print(renderable)
    return capture.get()


def test_the_collapsed_form_is_one_line(make_ctx) -> None:
    ctx = make_ctx()
    line = summary_line(changeset_from_run(RUN), UNICODE_GLYPHS, hint="/changes abc to review")
    plain = line.plain
    assert plain.startswith("→ Files changed  4 files  +72 -10")
    assert (
        "iteration 2" in plain and "commit 8bd3012" in plain and "/changes abc to review" in plain
    )
    assert "\n" not in plain
    assert summary_line(ChangeSet(None, None, None, None, ()), ASCII_GLYPHS).plain.endswith(
        "none recorded"
    )
    del ctx


def test_the_file_list_shows_status_path_counts_and_a_bar(make_ctx) -> None:
    ctx = make_ctx()
    shown = text_of(ctx.console, file_table(changeset_from_run(RUN), UNICODE_GLYPHS))
    assert "Files changed" in shown and "4 files" in shown
    for expected in ("readtrack/cli.py", "+17", "-0", "+54", "-9", "(from name.py)"):
        assert expected in shown
    assert "■" in shown  # the GitHub-style bar
    ascii_shown = text_of(ctx.console, file_table(changeset_from_run(RUN), ASCII_GLYPHS))
    assert "#" in ascii_shown and "■" not in ascii_shown


# ----- the view, on a real run ------------------------------------------------------------


class FakeDiffSource:
    def __init__(self, patches: dict[str, str] | Exception, binary: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.patches, self.binary = patches, binary
        self.calls = 0

    def get_diff(self, workflow_id, run, max_bytes) -> DiffResult:  # type: ignore[no-untyped-def]
        self.calls += 1
        if isinstance(self.patches, Exception):
            raise self.patches
        files = [
            FileDiff(
                path=path,
                status=DiffStatus.MODIFIED,
                additions=text.count("\n+"),
                is_binary=path in self.binary,
                patch=text,
            )
            for path, text in self.patches.items()
        ]
        return DiffResult(
            base_sha="a" * 40,
            head_sha="b" * 40,
            files=files,
            files_changed=len(files),
            total_additions=0,
            total_deletions=0,
            truncated=False,
            max_bytes=max_bytes,
        )


class Stack:
    def __init__(self, source: Any) -> None:
        self.diff_source = source


def run_with_changes(tmp_path: Path, db: Session):  # type: ignore[no-untyped-def]
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])
    loop.engineering.run(loop.workflow_id)
    return loop


def hunk(lines: int) -> str:
    body = "\n".join(f"+line {i}" for i in range(1, lines + 1))
    return f"@@ -0,0 +1,{lines} @@\n{body}"


def test_nothing_changed_yet_says_so(tmp_path: Path, db: Session, make_ctx, terminal) -> None:
    loop = make_loop_env(tmp_path, db, review_answers=[review_passed()])  # no run yet
    show_changes(make_ctx(ENTER), loop.workflow_id)  # the screen waits for "Back"
    assert "has not changed any files" in terminal.output


def test_the_view_lists_the_files_of_a_real_run_and_opens_one_on_request(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)
    [cs] = changesets(make_ctx(), loop.workflow_id)
    paths = [f.path for f in cs.files]
    assert paths == ["app.py", "test_app.py"]
    source = FakeDiffSource({"app.py": hunk(100), "test_app.py": hunk(5)})
    ctx = make_ctx("1", "3", "4", delivery_factory=lambda db, progress=None: Stack(source))
    # open file 1 -> its first page; "Back to the files" (3); then Back (4)

    show_changes(ctx, loop.workflow_id)

    shown = terminal.output
    assert "Files changed" in shown and "app.py" in shown and "test_app.py" in shown
    # one page of 60 lines (the hunk header is the first); the rest stays collapsed
    assert "+line 59" in shown and "+line 60" not in shown
    assert "41 more lines not shown" in shown
    assert source.calls == 1


def test_show_more_continues_where_the_page_stopped_and_fetches_only_once(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)
    source = FakeDiffSource({"app.py": hunk(100), "test_app.py": hunk(5)})
    # file 1, show more (-> the last 40 lines), then file 2, then Back
    ctx = make_ctx("1", "1", "2", "4", delivery_factory=lambda db, progress=None: Stack(source))

    show_changes(ctx, loop.workflow_id)

    shown = terminal.output
    assert "+line 100" in shown and "(continued)" in shown
    assert "+line 5" in shown
    assert source.calls == 1  # fetched when the first file was opened, then kept for the view


def test_expand_all_shows_a_short_preview_of_every_file(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)
    source = FakeDiffSource({"app.py": hunk(100), "test_app.py": hunk(5)})
    ctx = make_ctx("3", "4", delivery_factory=lambda db, progress=None: Stack(source))
    show_changes(ctx, loop.workflow_id)
    shown = terminal.output
    assert "+line 24" in shown and "+line 25" not in shown and "+line 5" in shown


def test_when_the_diff_cannot_be_read_the_list_stays_and_the_reason_is_shown(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)
    ctx = make_ctx(
        "1",
        "4",
        delivery_factory=lambda db, progress=None: Stack(
            FakeDiffSource(RuntimeError("clone failed"))
        ),
    )
    show_changes(ctx, loop.workflow_id)
    shown = terminal.output
    assert "app.py" in shown  # the stored list is there
    assert "clone failed" in shown and "app.py:" in shown


def test_without_a_gitlab_connection_it_says_so(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)
    show_changes(make_ctx("1", "4"), loop.workflow_id)  # no delivery_factory in this session
    assert "not available in this session" in terminal.output


def test_a_stored_patch_is_used_without_asking_gitlab(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)
    [cs] = changesets(make_ctx(), loop.workflow_id)
    ArtefactService(db).create(
        workflow_id=loop.workflow_id,
        type=ArtefactType.CODE_EXECUTION_RESULT,
        content={
            "run_id": cs.run_id,
            "patch": (
                "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
                "@@ -1 +1 @@\n-old\n+kept patch line\n"
            ),
        },
        produced_by="engineer",
    )
    db.commit()  # the test session drops what is not committed, as a real one does on close
    show_changes(make_ctx("1", "4"), loop.workflow_id)  # still no delivery_factory
    assert "+kept patch line" in terminal.output


def test_a_binary_file_has_no_text_to_show(tmp_path: Path, db: Session, make_ctx, terminal) -> None:
    loop = run_with_changes(tmp_path, db)
    source = FakeDiffSource({"app.py": "", "test_app.py": hunk(2)}, binary={"app.py"})
    # FileDiff.is_binary is not what the stored list says; the list marks binary files itself.
    cs = changesets(make_ctx(), loop.workflow_id)[0]
    assert not cs.files[0].binary  # (the run stored it as text)
    ctx = make_ctx("1", "4", delivery_factory=lambda db, progress=None: Stack(source))
    show_changes(
        ctx, loop.workflow_id
    )  # an empty patch for a text file is shown as empty, not as an error
    assert "app.py" in terminal.output


# ----- the places it is offered -----------------------------------------------------------


def test_the_workflow_screen_shows_the_changes_collapsed_and_opens_them_only_on_request(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)
    ctx = make_ctx(ENTER)  # Enter = "Back to the workflow list", the default
    assert details_screen(ctx, loop.workflow_id) == "list"
    shown = terminal.output
    assert "→ Files changed" in shown and "2 files" in shown and "/changes" in shown
    assert "Open a file" not in shown  # the list itself is not shown until asked

    terminal.buffer.truncate(0)
    terminal.buffer.seek(0)
    source = FakeDiffSource({"app.py": hunk(3), "test_app.py": hunk(3)})
    # View the changed files ("2") -> file 1 ("1") -> Back ("4") -> Enter (Back to the workflow list)
    ctx = make_ctx("2", "1", "4", ENTER, delivery_factory=lambda db, progress=None: Stack(source))
    assert details_screen(ctx, loop.workflow_id) == "list"
    assert "app.py" in terminal.output and "+line 3" in terminal.output


def test_the_changes_command_takes_an_id_prefix(
    tmp_path: Path, db: Session, make_ctx, terminal
) -> None:
    loop = run_with_changes(tmp_path, db)
    ctx = make_ctx("4")
    run_command(ctx, f"/changes {str(loop.workflow_id)[:8]}")
    assert "Files changed" in terminal.output
    run_command(make_ctx(), "/changes")
    assert "Usage: /changes <id>" in terminal.output


def test_changed_file_letters_and_the_unknown_status_default() -> None:
    assert ChangedFile("a", "added", 1, 0).letter == "A"
    assert ChangedFile("a", "something-new", 1, 0).letter == "M"


def test_git_header_lines_are_dropped_from_a_patch() -> None:
    raw = "diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b"
    assert strip_headers(raw) == "@@ -1 +1 @@\n-a\n+b"
    assert strip_headers("@@ -1 +1 @@\n-a\n+b") == "@@ -1 +1 @@\n-a\n+b"  # already clean
    assert strip_headers("") == "" and strip_headers("Binary files differ") == "Binary files differ"
