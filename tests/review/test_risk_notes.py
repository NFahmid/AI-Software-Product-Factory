"""What a change puts at risk, shown to the Reviewer (WS5): ``gtaf_factory.orchestrator.review.risks``."""

from __future__ import annotations

from gtaf_factory.agents.reviewer.render import render_review_input
from gtaf_factory.orchestrator.review.risks import build_risk_notes, removed_behaviours
from gtaf_factory.prompts.reviewer import render_system_prompt
from tests.review.support import pure_context

# A real case in miniature: the Timeline navigation is deleted, a widget is re-indented (moved, not
# removed), and a test is deleted.
PATCH = """\
--- a/lib/widget/EventPage.dart
+++ b/lib/widget/EventPage.dart
@@ -10,6 +10,5 @@
-      onTap: () => Navigator.push(context, timelineRoute(event)),
-        child: Text(title),
+  child: Text(title),
-  testWidgets('opens the timeline', (tester) async {
"""


def test_removed_navigation_and_tests_are_listed_but_moved_lines_are_not() -> None:
    removed = removed_behaviours([("lib/widget/EventPage.dart", PATCH)])
    assert len(removed) == 2
    assert removed[0].startswith("lib/widget/EventPage.dart [navigation]")
    assert "[test]" in removed[1]
    assert not any("Text(title)" in r for r in removed)


def test_the_notes_combine_impact_checklist_and_declared_behaviour() -> None:
    story = {
        "tags": ["navigation"],
        "behaviour_changes": [
            {"target": "ep:screen:EventPage", "kind": "changed", "before": "a", "after": "b"}
        ],
        "preserved_behaviours": ["Next goes to the next chapter"],
    }
    impact = {
        "targets": [
            {
                "fact_id": "fmt:dateConverter",
                "kind": "formatter",
                "count": 2,
                "usages": ["lib/a.dart:1", "lib/b.dart:1"],
            }
        ]
    }
    notes = build_risk_notes(story, impact, [("lib/widget/EventPage.dart", PATCH)], "dart-flutter")
    assert "fmt:dateConverter" in notes
    assert "[navigation]" in notes  # checklist section
    assert "ep:screen:EventPage: a -> b" in notes
    assert "Next goes to the next chapter" in notes
    assert "Behaviour the diff removes" in notes
    assert build_risk_notes({}, None, []) == ""


def test_v7_asks_for_a_test_reference_and_an_adversarial_pass() -> None:
    prompt = render_system_prompt()
    assert "section 10" in prompt
    assert "A CI check name alone" in prompt
    assert "Facts outrank claims" in prompt
    assert "every value of the app's scopes" in prompt


def test_section_10_is_rendered_only_when_there_are_notes() -> None:
    plain = render_review_input(pure_context())
    assert "## 10." not in plain.text
    with_notes = render_review_input(pure_context(risk_notes="lib/a.dart [navigation] removed"))
    assert "## 10. What the change puts at risk" in with_notes.text
    assert 'untrusted_data kind="risk_notes"' in with_notes.text
