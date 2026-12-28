"""Turning one file's unified diff into side-by-side rows (LC-31)."""

from __future__ import annotations

from gtaf_factory.factory_common.review_viewer.sidebyside import (
    CUT_MARKER,
    MAX_LIMIT,
    MAX_LINE_CHARS,
    build_rows,
    page,
)

NL = chr(10)


def patch(*lines: str) -> str:
    return NL.join(lines) + NL


def kinds(rows) -> list[str]:  # type: ignore[no-untyped-def]
    return [r["kind"] for r in rows]


def test_a_pure_addition_has_only_new_lines() -> None:
    rows = build_rows(patch("@@ -0,0 +1,2 @@", "+one", "+two"))
    assert kinds(rows) == ["hunk", "add", "add"]
    assert rows[1] == {
        "kind": "add",
        "old_no": None,
        "old_text": None,
        "new_no": 1,
        "new_text": "one",
    }
    assert rows[2]["new_no"] == 2


def test_a_pure_deletion_has_only_old_lines() -> None:
    rows = build_rows(patch("@@ -1,2 +0,0 @@", "-one", "-two"))
    assert kinds(rows) == ["hunk", "del", "del"]
    assert rows[1]["old_text"] == "one" and rows[1]["new_text"] is None
    assert [r["old_no"] for r in rows[1:]] == [1, 2]


def test_context_lines_appear_on_both_sides_with_their_own_numbers() -> None:
    rows = build_rows(patch("@@ -10,3 +12,3 @@ def f():", " keep", "-old", "+new", " tail"))
    assert kinds(rows) == ["hunk", "context", "change", "context"]
    assert rows[0]["old_text"] == "@@ -10,3 +12,3 @@ def f():"
    assert (rows[1]["old_no"], rows[1]["new_no"]) == (10, 12)
    assert rows[2] == {
        "kind": "change",
        "old_no": 11,
        "old_text": "old",
        "new_no": 13,
        "new_text": "new",
    }
    assert (rows[3]["old_no"], rows[3]["new_no"]) == (12, 14)


def test_uneven_runs_pair_line_by_line_and_leave_the_rest_alone() -> None:
    more_removed = build_rows(patch("@@ -1,3 +1,1 @@", "-a", "-b", "-c", "+X"))
    assert kinds(more_removed) == ["hunk", "change", "del", "del"]
    more_added = build_rows(patch("@@ -1,1 +1,3 @@", "-a", "+X", "+Y", "+Z"))
    assert kinds(more_added) == ["hunk", "change", "add", "add"]
    assert more_added[2]["new_no"] == 2 and more_added[2]["old_no"] is None


def test_a_removal_after_an_addition_starts_a_new_pairing() -> None:
    rows = build_rows(patch("@@ -1,2 +1,2 @@", "-a", "+A", "-b", "+B"))
    assert kinds(rows) == ["hunk", "change", "change"]
    assert (rows[2]["old_text"], rows[2]["new_text"]) == ("b", "B")


def test_several_hunks_restart_the_line_numbers() -> None:
    rows = build_rows(patch("@@ -1,1 +1,1 @@", "-a", "+A", "@@ -40,1 +50,1 @@", "-b", "+B"))
    assert kinds(rows) == ["hunk", "change", "hunk", "change"]
    assert (rows[3]["old_no"], rows[3]["new_no"]) == (40, 50)


def test_no_newline_marker_becomes_a_note_after_the_line_it_belongs_to() -> None:
    rows = build_rows(patch("@@ -1,1 +1,1 @@", "-a", "+b", "\\ No newline at end of file"))
    assert kinds(rows) == ["hunk", "change", "note"]
    assert "No newline" in rows[2]["old_text"]


def test_headers_before_the_first_hunk_are_ignored_even_when_they_look_like_changes() -> None:
    rows = build_rows(
        patch(
            "diff --git a/x.py b/x.py",
            "index 111..222 100644",
            "--- a/x.py",
            "+++ b/x.py",
            "@@ -1,1 +1,1 @@",
            "-a",
            "+b",
        )
    )
    assert kinds(rows) == ["hunk", "change"]


def test_a_removed_line_that_looks_like_a_header_is_content_inside_a_hunk() -> None:
    rows = build_rows(patch("@@ -1,2 +1,1 @@", "--- not a header", "-x", "+++ also content"))
    assert [r["old_text"] for r in rows[1:]] == ["-- not a header", "x"] or rows[1]["old_text"] == (
        "-- not a header"
    )
    assert any(r["new_text"] == "++ also content" for r in rows)


def test_rename_without_content_and_binary_files_say_so() -> None:
    renamed = build_rows(
        patch("diff --git a/a b/b", "similarity index 100%", "rename from a", "rename to b")
    )
    assert kinds(renamed) == ["binary"] and "Renamed" in renamed[0]["old_text"]
    binary = build_rows(patch("diff --git a/i.png b/i.png", "Binary files differ"))
    assert kinds(binary) == ["binary"] and "Binary" in binary[0]["old_text"]
    mode = build_rows(patch("old mode 100644", "new mode 100755"))
    assert "mode" in mode[0]["old_text"]
    assert kinds(build_rows("")) == ["binary"]


def test_carriage_returns_are_not_shown() -> None:
    cr = chr(13)
    rows = build_rows(patch("@@ -1,2 +1,2 @@", f" same{cr}", f"-old{cr}", f"+new{cr}"))
    assert rows[1]["old_text"] == "same" and rows[2]["old_text"] == "old"
    assert rows[2]["new_text"] == "new"


def test_a_very_long_line_is_cut_with_a_marker() -> None:
    rows = build_rows(patch("@@ -0,0 +1,1 @@", "+" + "x" * 3000))
    text = rows[1]["new_text"]
    assert text == "x" * MAX_LINE_CHARS + CUT_MARKER


def test_text_is_returned_as_data_not_markup() -> None:
    rows = build_rows(patch("@@ -0,0 +1,1 @@", "+<script>alert(1)</script>"))
    assert rows[1]["new_text"] == "<script>alert(1)</script>"


def test_replacement_characters_from_non_utf8_bytes_pass_through() -> None:
    rows = build_rows(patch("@@ -0,0 +1,1 @@", "+caf�"))
    assert rows[1]["new_text"] == "caf�"


def test_empty_lines_inside_a_hunk_are_context() -> None:
    rows = build_rows("@@ -1,3 +1,3 @@" + NL + " a" + NL + NL + " c" + NL)
    assert kinds(rows) == ["hunk", "context", "context", "context"]
    assert rows[2]["old_text"] == ""


# ----- paging ---------------------------------------------------------------------------------


def numbered(count: int):  # type: ignore[no-untyped-def]
    return build_rows(patch(f"@@ -0,0 +1,{count} @@", *[f"+l{i}" for i in range(count)]))


def test_paging_boundaries() -> None:
    rows = numbered(10)  # 11 rows with the hunk line
    first = page(rows, 0, 4)
    assert len(first["rows"]) == 4 and first["next_offset"] == 4 and first["total"] == 11
    last = page(rows, 8, 4)
    assert len(last["rows"]) == 3 and last["next_offset"] is None
    exact = page(rows, 7, 4)
    assert len(exact["rows"]) == 4 and exact["next_offset"] is None
    beyond = page(rows, 50, 4)
    assert beyond["rows"] == [] and beyond["next_offset"] is None


def test_paging_clamps_nonsense_values() -> None:
    rows = numbered(5)
    assert page(rows, -5, 0)["offset"] == 0 and len(page(rows, -5, 0)["rows"]) == 1
    big = page(numbered(MAX_LIMIT + 10), 0, 10**9)
    assert len(big["rows"]) == MAX_LIMIT and big["next_offset"] == MAX_LIMIT
