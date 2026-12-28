"""One file's unified diff as side-by-side rows, computed here so the browser only draws them.

The page never parses a diff: all handling of untrusted text (a repository's file content) is in
this one tested place, and the rows are returned as data that the page renders with
``textContent``, never as HTML.

A row is ``{kind, old_no, old_text, new_no, new_text}``:

* ``hunk``: the ``@@ ... @@`` line (text only);
* ``context``: the same line on both sides;
* ``change``: a removed line paired with the added line that replaced it;
* ``del`` / ``add``: a removed or added line with nothing opposite;
* ``note``: ``\\ No newline at end of file`` and the like;
* ``binary``: the file has no text to show (``old_text`` says why).

Runs of ``-`` lines followed by ``+`` lines are paired line by line, the way a review tool lines
up an edit; the leftovers of the longer run are ``del`` or ``add`` rows.
"""

from __future__ import annotations

import re
from typing import Any

MAX_LINE_CHARS = 2000
DEFAULT_LIMIT = 500
MAX_LIMIT = 2000
CUT_MARKER = " … [line cut at 2,000 characters]"

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

Row = dict[str, Any]


def _cut(text: str) -> str:
    text = text.rstrip("\r")
    return text if len(text) <= MAX_LINE_CHARS else text[:MAX_LINE_CHARS] + CUT_MARKER


def _row(
    kind: str,
    old_no: int | None = None,
    old_text: str | None = None,
    new_no: int | None = None,
    new_text: str | None = None,
) -> Row:
    return {
        "kind": kind,
        "old_no": old_no,
        "old_text": old_text,
        "new_no": new_no,
        "new_text": new_text,
    }


def _no_text_reason(patch: str) -> str:
    if "GIT binary patch" in patch or "Binary files" in patch:
        return "Binary file: there is no text to show."
    if "rename from" in patch or "similarity index" in patch:
        return "Renamed without changes to the content."
    if "old mode" in patch or "new mode" in patch:
        return "Only the file mode changed."
    return "No textual changes."


def build_rows(patch: str) -> list[Row]:
    """The side-by-side rows of a file's unified diff (headers before the first hunk ignored)."""
    rows: list[Row] = []
    deleted: list[tuple[int, str]] = []
    added: list[tuple[int, str]] = []
    old_no = new_no = 0
    in_hunk = False

    def flush() -> None:
        for index in range(max(len(deleted), len(added))):
            before = deleted[index] if index < len(deleted) else None
            after = added[index] if index < len(added) else None
            if before and after:
                rows.append(_row("change", before[0], before[1], after[0], after[1]))
            elif before:
                rows.append(_row("del", before[0], before[1]))
            elif after:
                rows.append(_row("add", None, None, after[0], after[1]))
        deleted.clear()
        added.clear()

    lines = patch.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    for line in lines:
        hunk = _HUNK_RE.match(line)
        if hunk:
            flush()
            in_hunk = True
            old_no, new_no = int(hunk.group(1)), int(hunk.group(2))
            rows.append(_row("hunk", None, _cut(line)))
            continue
        if not in_hunk:
            continue  # diff --git / index / --- / +++ lines
        if line.startswith("\\"):
            flush()
            rows.append(_row("note", None, _cut(line)))
        elif line.startswith("+"):
            added.append((new_no, _cut(line[1:])))
            new_no += 1
        elif line.startswith("-"):
            if added:  # a new run of removals after additions starts a new pairing
                flush()
            deleted.append((old_no, _cut(line[1:])))
            old_no += 1
        else:
            flush()
            text = _cut(line[1:] if line.startswith(" ") else line)
            rows.append(_row("context", old_no, text, new_no, text))
            old_no += 1
            new_no += 1
    flush()
    if not rows:
        rows.append(_row("binary", None, _no_text_reason(patch)))
    return rows


def page(rows: list[Row], offset: int = 0, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """A window of ``rows``: ``offset`` and ``limit`` are clamped (``limit`` to ``MAX_LIMIT``)."""
    offset = max(0, offset)
    limit = min(max(1, limit), MAX_LIMIT)
    window = rows[offset : offset + limit]
    end = offset + len(window)
    return {
        "rows": window,
        "total": len(rows),
        "offset": offset,
        "next_offset": end if end < len(rows) else None,
    }
