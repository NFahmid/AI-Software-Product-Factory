"""The title and description generators are pure functions: plain data in, text out.

No database, no GitLab, no model here. Everything inserted is untrusted, so the tests feed in
secrets, markup, mentions, quick actions, URLs and odd characters and check what comes out.
"""

from __future__ import annotations

import re

import pytest

from gtaf_factory.orchestrator.merge_request.description import (
    MAX_DESCRIPTION_CHARS,
    SECTIONS,
    CheckInfo,
    CriterionInfo,
    FileChange,
    IssueInfo,
    IterationData,
    MrDescriptionData,
    ScenarioInfo,
    TestRunInfo,
    build_mr_description,
    build_mr_title,
    clean_text,
    description_hash,
    parse_ref,
    plain,
    safe_document,
)
from gtaf_factory.orchestrator.merge_request.documents import render_review_markdown

# Built from pieces so no credential-looking literal sits in the repository (the secret-hygiene
# scan would flag it); the values are made up.
GITLAB_TOKEN = "glpat-" + "AbCdEf0123456789xyzQ"
OPENROUTER_KEY = "sk-or-v1-0123456789abcdef0123456789abcdef"
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
PRIVATE_KEY = (
    "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA " + "PRIVATE KEY-----"
)


REVIEW_CONTENT = {
    "review_id": "REV-001",
    "decision": "passed",
    "iteration": 2,
    "summary": "All criteria are met.",
    "criteria_results": [
        {
            "criterion_id": "AC1",
            "verdict": "met",
            "evidence": "The session moves in app.py",
            "evidence_refs": ["app.py:12-20"],
        }
    ],
    "blocking_issues": [],
    "non_blocking_issues": [
        {
            "id": "N1",
            "category": "maintainability",
            "severity": "low",
            "description": "The helper name is unclear.",
            "location": "app.py",
            "suggested_fix": "Rename it.",
        }
    ],
    "test_gaps": [],
    "security_concerns": [],
    "independence": {"reviewer_model": "model-b", "reviewer_provider": "p", "same_model": False},
}


def full_data(**overrides) -> MrDescriptionData:
    base = dict(
        story_id="US-001",
        story_title="Reschedule a missed session",
        as_a="reader",
        i_want="to move a missed session",
        so_that="I keep my progress",
        acceptance_criteria=["The session moves to the chosen date.", "A past date is refused."],
        design_id="DES-001",
        design_overview="A date picker on the session card.",
        test_scenarios=[ScenarioInfo("TS-1", "Reschedule to a future date")],
        branch="ai-factory/US-001-reschedule",
        commit_sha="a" * 40,
        iteration=2,
        changed_files=[
            FileChange("app.py", "modified", 12, 3),
            FileChange("test_app.py", "added", 30, 0),
        ],
        test_run=TestRunInfo(
            status="passed",
            passed=True,
            tests_passed=7,
            tests_failed=0,
            tests_errors=0,
            duration_seconds=1.234,
        ),
        checks=[
            CheckInfo("lint", "passed", True, 0.4),
            CheckInfo("test", "failed", True, 2.5),
            CheckInfo("build", "skipped", False, 0.0),
        ],
        review_label="REV-001",
        review_decision="passed",
        review_summary="All criteria are met.",
        review_criteria=[CriterionInfo("AC1", "met", "The session moves in app.py")],
        design_document="# Design DES-001 (v1)\n\n## 1. Feature Overview\n\nA date picker.\n",
        review_document=render_review_markdown(REVIEW_CONTENT, 2),
        non_blocking_issues=[
            IssueInfo("The helper name is unclear.", "N1", "maintainability", "low")
        ],
        research_ids=("11111111-1111-1111-1111-111111111111",),
        story_artefact="22222222-2222-2222-2222-222222222222 v1",
        design_artefact="33333333-3333-3333-3333-333333333333 v1",
        engineering_run="44444444-4444-4444-4444-444444444444 v2 (eng-1)",
        ci_result="55555555-5555-5555-5555-555555555555 v2",
        review_artefact="66666666-6666-6666-6666-666666666666 v2",
        workflow_id="77777777-7777-7777-7777-777777777777",
    )
    base.update(overrides)
    return MrDescriptionData(**base)


def spans_removed(text: str) -> str:
    """The description with every inline code span cut out: only the generator's own markup
    is left, which is where untrusted text must never appear."""
    return re.sub(r"`[^`\n]*`", "``", text)


# ----- structure ------------------------------------------------------------------------------


def test_every_section_is_present_once_in_the_required_order():
    text = build_mr_description(full_data())

    headings = re.findall(r"^## (.+)$", text, flags=re.M)
    assert (
        headings
        == list(SECTIONS)
        == [
            "Summary",
            "Feature",
            "Requirements",
            "Design",
            "Implementation",
            "Tests and CI",
            "AI Review",
            "Traceability",
        ]
    )


def test_the_summary_table_gives_the_status_at_a_glance():
    text = build_mr_description(full_data())

    summary = text.split("## Feature")[0]
    assert "**US-001** Reschedule a missed session" in summary
    assert "1 of 2 required checks passed" in summary and "❌" in summary
    assert "2 files, +42 / -3" in summary
    assert "✅ Passed (REV-001)" in summary
    assert "`ai-factory/US-001-reschedule` at commit `aaaaaaaa`" in summary


def test_the_sections_carry_what_the_artefacts_say():
    text = build_mr_description(full_data())

    assert "**US-001: Reschedule a missed session**" in text
    assert "- **As a:** reader" in text and "- **So that:** I keep my progress" in text
    assert "1. The session moves to the chosen date." in text
    assert "2. A past date is refused." in text
    assert "**DES-001**: A date picker on the session card." in text
    assert "| TS-1 | Reschedule to a future date |" in text
    assert "- **Branch:** `ai-factory/US-001-reschedule`" in text
    assert "- **Commit:** `aaaaaaaa`" in text  # short, not the 40 characters
    assert "| `app.py` | Modified | +12 / -3 |" in text
    assert "| `test_app.py` | Added | +30 / -0 |" in text
    assert "**Engineering test run:** ✅ Passed (7 passed, 0 failed, 0 errors, 1.2s)" in text
    assert "| lint | ✅ Passed | 0.4s | Required |" in text
    assert "| test | ❌ Failed | 2.5s | Required |" in text
    assert "| build | ⏭️ Skipped | 0.0s | Optional |" in text
    assert "**Decision:** ✅ Passed (REV-001)" in text and "> All criteria are met." in text
    assert (
        "| 1 | The session moves to the chosen date. | ✅ Met | The session moves in app.py |"
        in text
    )
    assert "- **N1** (low / maintainability): The helper name is unclear." in text


def test_titles_are_highlighted_and_the_text_is_not():
    text = build_mr_description(full_data())

    # No value sits in a code span; only literal values (paths, branches, commits, short ids) do.
    spans = set(re.findall(r"`([^`\n]*)`", text))
    assert "Reschedule a missed session" not in spans
    assert "The session moves to the chosen date." not in spans
    assert "All criteria are met." not in spans
    assert "ai-factory/US-001-reschedule" in spans and "app.py" in spans


def test_long_artefact_ids_are_shortened_next_to_a_readable_name():
    text = build_mr_description(full_data())

    for full in (
        "11111111-1111-1111-1111-111111111111",
        "22222222-2222-2222-2222-222222222222",
        "44444444-4444-4444-4444-444444444444",
        "77777777-7777-7777-7777-777777777777",
    ):
        assert full not in text
    assert "| **Research** |  |  | `11111111` |" in text
    assert "| **Story** | US-001 | v1 | `22222222` |" in text
    assert "| **Design** | DES-001 | v1 | `33333333` |" in text
    assert "| **Engineering run** | eng-1 | v2 | `44444444` |" in text
    assert "| **Review** | REV-001 | v2 | `66666666` |" in text
    assert "| **Workflow** |  |  | `77777777` |" in text


def test_parse_ref_splits_an_id_a_version_and_a_display_name():
    ref = parse_ref("7968b3c9-b4a3-4aa5-9154-7c0344d7a791 v3 (eng-09d678f3ca)")

    assert (ref.short, ref.version, ref.display) == ("7968b3c9", "v3", "eng-09d678f3ca")
    assert parse_ref("7968b3c9-b4a3-4aa5-9154-7c0344d7a791").version == ""
    assert parse_ref("not-an-id").short == "not-an-id"


def test_several_iterations_get_their_own_table_and_one_does_not():
    one = build_mr_description(full_data())
    assert "Correction iterations" not in one

    ci = "cccccccc-0000-0000-0000-000000000000 v1 (val-1)"
    two = build_mr_description(
        full_data(
            iterations=[
                IterationData(1, "a v1", "b" * 40, ci),
                IterationData(2, "a v2", "d" * 40, None, None, "passed"),
            ]
        )
    )
    assert "**Correction iterations (2)**" in two
    assert "| 1 | `bbbbbbbb` | val-1 | _not recorded_ |" in two


def test_the_full_design_and_review_documents_are_embedded_collapsed():
    text = build_mr_description(full_data())

    assert text.count("<details>") == text.count("</details>") == 2
    assert "<summary>Full design document</summary>" in text
    assert "<summary>Full review report</summary>" in text
    assert "### Design DES-001 (v1)" in text and "A date picker." in text  # headings moved down
    assert "- Reviewed by: model-b (p)" in text
    assert "  - Suggested fix: Rename it." in text
    # nothing but the generator's own blocks is raw HTML
    assert re.findall(r"</?[a-z]+>", text) == [
        "<details>",
        "<summary>",
        "</summary>",
        "</details>",
        "<details>",
        "<summary>",
        "</summary>",
        "</details>",
    ]


def test_a_document_that_is_not_recorded_is_left_out():
    text = build_mr_description(full_data(design_document="", review_document=""))

    assert "<details>" not in text


def test_the_description_opens_with_the_ai_notice():
    text = build_mr_description(
        MrDescriptionData(story_id="US-002", story_title="Minimal", branch="ai-factory/US-002-x")
    )

    first = text.split("\n\n")[0]
    assert first.startswith("> ")  # a quote block: it cannot be taken for a section
    assert "made by AI" in first and "verify the changes carefully" in first
    assert text.index(first) == 0 and text.count("made by AI") == 1


def test_missing_parts_are_marked_not_dropped():
    text = build_mr_description(
        MrDescriptionData(story_id="US-002", story_title="Minimal", branch="ai-factory/US-002-x")
    )

    assert re.findall(r"^## (.+)$", text, flags=re.M) == list(SECTIONS)
    assert text.count("_not recorded_") >= 4
    assert "**Non-blocking issues**\n\nNone." in text


def test_it_is_deterministic_and_the_hash_follows_the_text():
    first = build_mr_description(full_data())

    assert build_mr_description(full_data()) == first
    assert description_hash(first) == description_hash(build_mr_description(full_data()))
    assert re.fullmatch(r"[0-9a-f]{64}", description_hash(first))
    assert description_hash(first) != description_hash(build_mr_description(full_data(iteration=3)))


# ----- title ----------------------------------------------------------------------------------


def test_the_title_is_draft_the_bot_tag_and_the_story_title_without_the_story_id():
    assert build_mr_title("US-001", "Reschedule a missed session") == (
        "Draft: [AI Factory Bot] : Reschedule a missed session"
    )


def test_a_story_without_a_title_falls_back_to_its_id():
    assert build_mr_title("US-001", "  ") == "Draft: [AI Factory Bot] : US-001"
    assert build_mr_title("", "") == "Draft: [AI Factory Bot]"


def test_a_hostile_title_stays_on_one_line_and_short():
    title = build_mr_title("US-001", "Line one\nline two\r\n" + "x" * 1000 + f" {GITLAB_TOKEN}")

    assert "\n" not in title and "\r" not in title
    assert title.startswith("Draft: [AI Factory Bot] : Line one line two")
    assert len(title) <= 255 and GITLAB_TOKEN not in title


# ----- nothing secret, nothing odd -------------------------------------------------------------


@pytest.mark.parametrize(
    "secret",
    [
        GITLAB_TOKEN,
        OPENROUTER_KEY,
        AWS_KEY,
    ],
)
def test_secrets_in_any_field_are_redacted(secret):
    data = full_data(
        story_title=f"title {secret}",
        acceptance_criteria=[f"criterion {secret}"],
        design_overview=f"overview {secret}",
        review_summary=f"summary {secret}",
        changed_files=[FileChange(f"dir/{secret}.txt")],
        non_blocking_issues=[IssueInfo(f"issue {secret}")],
        checks=[CheckInfo(f"check {secret}", "passed")],
    )

    text = build_mr_description(data) + build_mr_title(data.story_id, data.story_title)

    assert secret.split()[-1] not in text
    assert "[REDACTED]" in text


def test_a_private_key_block_is_redacted():
    text = build_mr_description(full_data(review_summary=f"see {PRIVATE_KEY} here"))

    assert "BEGIN RSA PRIVATE KEY" not in text and "MIIEowIBAAKCAQEA" not in text


def test_urls_and_internal_hosts_are_removed():
    text = build_mr_description(
        full_data(
            review_summary=(
                "see https://gitlab.internal.corp/group/proj/-/jobs/5 and http://10.0.0.7:8080/x "
                "and ftp://files.example.org/a and www.example.com and db.intranet:5432 "
                "and localhost:3000 and 192.168.1.20"
            )
        )
    )

    for leaked in (
        "gitlab.internal",
        "10.0.0.7",
        "files.example.org",
        "example.com",
        "intranet",
        "localhost",
        "192.168.1.20",
        "http://",
        "https://",
    ):
        assert leaked not in text, leaked
    assert r"\[link removed\]" in text and r"\[host removed\]" in text


ODD = (
    "zero​width ‮RTL override‬ bell\x07 nul\x00 tab\there esc\x1b[31m "
    "line\nbreak\r\nand   separators ﻿BOM \U0001f600 emoji"
)


def test_odd_characters_are_neutralised():
    text = build_mr_description(
        full_data(story_title=ODD, review_summary=ODD, acceptance_criteria=[ODD])
    )

    for ch in ("​", "‮", "‬", "\x07", "\x00", "\x1b", " ", "﻿", "\r"):
        assert ch not in text, repr(ch)
    # newlines only where the generator put them: every line is its own markup
    assert all(
        not line.startswith((" ", "\t")) or line.startswith("  - ") for line in text.splitlines()
    )
    assert "zero width" in text and "line break and" in text


def test_clean_text_collapses_to_one_line_and_cuts_long_text():
    assert clean_text("a\n\nb\t\tc  d") == "a b c d"
    cut = clean_text("x" * 500, 50)
    assert len(cut) == 50 and cut.endswith("...")
    assert "`" not in clean_text("tick ` and ``` fence")


HOSTILE = [
    "<script>alert(1)</script>",
    "[click me](javascript:alert(1))",
    "@everyone @admin please look",
    "closes #1, !2, ~bug, %v1, $snip, &epic",
    "`` ` breakout ` ``",
    "# not a heading\n## nor this",
    "</details><details><summary>fake</summary>",
    "| a | b |\n|---|---|",
    "> quote\n- list\n1. ordered",
]


def hostile_data(hostile: str) -> MrDescriptionData:
    return full_data(
        story_title=hostile,
        as_a=hostile,
        i_want=hostile,
        acceptance_criteria=[hostile],
        design_overview=hostile,
        test_scenarios=[ScenarioInfo(hostile, hostile)],
        review_summary=hostile,
        review_criteria=[CriterionInfo("AC1", hostile, hostile)],
        changed_files=[FileChange(hostile, hostile)],
        non_blocking_issues=[IssueInfo(hostile, id=hostile, category=hostile)],
        checks=[CheckInfo(hostile, "passed")],
        review_label=hostile,
        design_document=hostile,
        review_document=render_review_markdown(
            {
                "review_id": hostile,
                "summary": hostile,
                "non_blocking_issues": [{"id": hostile, "description": hostile}],
            }
        ),
    )


def outside_code(text: str) -> str:
    """The description with every code span cut out: what GitLab would interpret."""
    return re.sub(r"`[^`\n]*`", "``", text)


@pytest.mark.parametrize("hostile", HOSTILE)
def test_markup_mentions_and_references_are_made_inert(hostile):
    text = build_mr_description(hostile_data(hostile))

    outside = outside_code(text)
    # no raw HTML except the generator's own details / summary blocks
    stripped = outside.replace("<details>", "").replace("</details>", "")
    stripped = re.sub(r"</?summary>", "", stripped)
    assert "<" not in stripped and ">" not in re.sub(r"^> ", "", stripped, flags=re.M)
    # no mention or reference can form
    # (``&lt;`` / ``&gt;`` are the generator's own escapes, not an epic reference)
    assert not re.search(r"(?<![\w\\/])[@#!~%$]\w|(?<![\w\\/])&(?!(?:lt|gt);)\w", outside), outside
    # no unescaped link or image: every bracket is escaped
    assert not re.search(r"(?<!\\)[\[\]]", outside)
    assert "http" not in outside
    assert text.count("`") % 2 == 0  # every code span is closed
    # injected text never makes a heading of its own, so the sections are exactly ours
    assert re.findall(r"^## (.+)$", text, flags=re.M) == list(SECTIONS)
    assert outside.count("<details>") == outside.count("</details>") == 2


@pytest.mark.parametrize("action", ["/approve", "/merge", "/draft"])
def test_no_line_can_start_a_gitlab_quick_action(action):
    data = full_data(
        story_title=action,
        as_a=action,
        i_want=f"x\n{action}",
        acceptance_criteria=[f"\n{action}\n{action}"],
        design_overview=f"\n\n{action}",
        review_summary=f"ok\r\n{action}",
        changed_files=[FileChange(action)],
        non_blocking_issues=[IssueInfo(f"\n{action}")],
        checks=[CheckInfo(f"\n{action}", "passed")],
        design_document=f"# Design\n\n{action}\n  {action}\n- {action}",
        review_document=render_review_markdown(
            {"summary": f"\n{action}", "non_blocking_issues": [{"id": "N1", "description": action}]}
        ),
    )

    text = build_mr_description(data)

    assert not [line for line in text.splitlines() if line.lstrip().startswith("/")]


def test_text_cannot_start_a_line_as_markup():
    for hostile in ("# heading", "- item", "1. item", "+ item", "> quote", "=== title", "/approve"):
        shown = plain(hostile)
        assert shown.startswith("\\") or shown[:1] not in "#-+>/=", (hostile, shown)
        assert not re.match(r"\d+[.)]\s", shown), shown


def test_safe_document_keeps_structure_and_defuses_the_rest():
    document = (
        "# Title\n\n## Part\n\n- item with @bob and #12 and `@kept`\n\n"
        "| a | b |\n| --- | --- |\n| <b>x</b> | [l](javascript:1) |\n/approve\n"
        "see https://evil.example.org/x and " + GITLAB_TOKEN + "\n"
    )

    out = safe_document(document)

    assert out.startswith("### Title\n") and "\n#### Part\n" in out  # moved down two levels
    assert "- item with `@bob` and `#12` and `@kept`" in out
    assert "| a | b |" in out and "| --- | --- |" in out  # the table survives
    assert "&lt;b&gt;x&lt;/b&gt;" in out and "\\[l\\](javascript:1)" in out
    assert not [line for line in out.splitlines() if line.lstrip().startswith("/")]
    assert "evil.example.org" not in out and GITLAB_TOKEN not in out


def test_safe_document_cuts_a_very_long_document():
    out = safe_document("line\n" * 100_000, max_chars=1000)

    assert len(out) < 1100 and out.endswith("_The rest of this document is not shown._")


def test_the_review_markdown_covers_v2_and_plain_v1_reviews():
    v2 = render_review_markdown(REVIEW_CONTENT, 2)
    assert v2.startswith("# Review REV-001 (v2)\n")
    assert "| AC1 | met | The session moves in app.py | `app.py:12-20` |" in v2
    assert "- **N1** (low / maintainability): The helper name is unclear." in v2

    v1 = render_review_markdown(
        {
            "review_id": "REV-009",
            "decision": "passed",
            "summary": "ok",
            "blocking_issues": [],
            "non_blocking_issues": ["Rename the helper."],
            "test_gaps": ["No test for the empty case."],
            "security_concerns": [],
        }
    )
    assert "- Rename the helper." in v1 and "- No test for the empty case." in v1


def test_a_huge_input_is_cut_to_a_bounded_description():
    data = full_data(
        acceptance_criteria=[f"criterion {i} " + "y" * 2000 for i in range(5000)],
        changed_files=[FileChange(f"dir/file{i}.py", "modified", i, i) for i in range(5000)],
        checks=[CheckInfo(f"check{i}", "passed") for i in range(5000)],
        non_blocking_issues=[IssueInfo("z" * 5000) for _ in range(5000)],
        test_scenarios=[ScenarioInfo(f"TS-{i}", "d" * 5000) for i in range(5000)],
        research_ids=tuple(f"r{i}" for i in range(5000)),
    )

    text = build_mr_description(data)

    assert len(text) < MAX_DESCRIPTION_CHARS
    assert "more requirements not shown" in text and "more files not shown" in text
    assert re.findall(r"^## (.+)$", text, flags=re.M) == list(SECTIONS)
    assert text.count("<details>") == text.count("</details>")


def test_test_file_names_are_not_mistaken_for_hosts_on_the_test_domain():
    # Found in a real run: "utils/formatYear.test.mjs" became "utils/[host removed].mjs".
    for name in ("utils/formatYear.test.mjs", "src/app.test.js", "tests/api.test.tsx"):
        assert clean_text(name) == name
    # Real hosts on the reserved domains are still removed, with or without a port.
    assert (
        clean_text("see db.intranet:5432 and api.test") == "see [host removed] and [host removed]"
    )
