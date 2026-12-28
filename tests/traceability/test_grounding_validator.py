"""Stories and designs checked against the repository's measured facts (WS2)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from gtaf_factory.orchestrator.design.approval_need import design_approval_reasons
from gtaf_factory.orchestrator.impact import impact_for, render_impact
from gtaf_factory.orchestrator.validation.grounding_validator import (
    story_grounding_report,
    validate_design_grounding,
    validate_story_grounding,
)
from gtaf_factory.policy_engine.checklists import checklist_for, render_checklist
from gtaf_factory.schemas.repo_profile import (
    ColumnFact,
    DataSourceFact,
    EntryPointFact,
    FieldFact,
    FormatterFact,
    GlossaryTerm,
    GroundingFacts,
    InvariantFact,
    TableFact,
)

FACTS = GroundingFacts(
    fields=[
        FieldFact(
            id="fld:Event.year",
            entity="Event",
            name="year",
            type="int?",
            path="lib/model/Event.dart",
        ),
        FieldFact(
            id="fld:Event.title",
            entity="Event",
            name="title",
            type="String",
            path="lib/model/Event.dart",
        ),
    ],
    data_sources=[
        DataSourceFact(
            path="assets/app.db",
            kind="sqlite",
            tables=[
                TableFact(
                    name="event",
                    columns=[
                        ColumnFact(
                            name="year",
                            type="INTEGER",
                            samples=["570", "632"],
                            minimum="-2000",
                            maximum="632",
                        )
                    ],
                )
            ],
        )
    ],
    formatters=[
        FormatterFact(
            id="fmt:dateConverter",
            name="dateConverter",
            path="lib/util/DateUtil.dart",
            line=2,
            fields=["fld:Event.year"],
            call_sites=5,
        )
    ],
    invariants=[
        InvariantFact(
            id="inv:scope:book",
            kind="scope",
            key="book",
            statement="scoped",
            evidence_count=6,
            total=19,
        )
    ],
    glossary=[GlossaryTerm(id="term:bookmark", term="bookmark", symbols=["BookmarkRepository"])],
    entry_points=[
        EntryPointFact(
            id="ep:screen:ReadingView",
            kind="screen",
            name="ReadingView",
            path="lib/widget/ReadingView.dart",
        )
    ],
)


def _story(**overrides: Any) -> dict[str, Any]:
    story: dict[str, Any] = {
        "title": "Show the reading time",
        "i_want": "to see how long an event takes to read",
        "so_that": "I can plan",
        "acceptance_criteria": ["The reading screen shows '<n> min read'."],
        "overlaps": [{"fact_id": "none", "relation": "none", "note": ""}],
    }
    story.update(overrides)
    return story


def _messages(result) -> list[str]:  # type: ignore[no-untyped-def]
    return [e.message for e in result.errors]


# -- stories ------------------------------------------------------------------------------------


def test_a_grounded_story_passes() -> None:
    story = _story(
        touches={"entry_points": ["ep:screen:ReadingView"], "fields": ["fld:Event.title"]}
    )
    assert validate_story_grounding(story, FACTS).valid


def test_an_unknown_fact_id_is_rejected() -> None:
    story = _story(touches={"fields": ["fld:Event.ceYear"]})
    result = validate_story_grounding(story, FACTS)
    assert not result.valid and "fld:Event.ceYear" in _messages(result)[0]


def test_overlaps_must_be_stated() -> None:
    result = validate_story_grounding(_story(overlaps=[]), FACTS)
    assert not result.valid and "overlaps" in result.errors[0].path


def test_a_word_the_code_already_uses_must_be_named_as_an_overlap() -> None:
    story = _story(title="Bookmark an event", i_want="to bookmark an event")
    result = validate_story_grounding(story, FACTS)
    assert not result.valid and "term:bookmark" in _messages(result)[0]
    ok = _story(
        title="Bookmark an event",
        overlaps=[{"fact_id": "term:bookmark", "relation": "conflicts", "note": "means last-read"}],
    )
    assert validate_story_grounding(ok, FACTS).valid


def test_without_v5_facts_nothing_is_checked() -> None:
    assert validate_story_grounding(_story(overlaps=[]), None).valid
    assert validate_story_grounding(_story(overlaps=[]), GroundingFacts()).valid


def test_the_report_lists_unknown_code_names_and_conflicts() -> None:
    story = _story(
        acceptance_criteria=["Event.hijriYear is shown next to Event.year"],
        overlaps=[{"fact_id": "ep:screen:ReadingView", "relation": "replaces", "note": ""}],
    )
    report = story_grounding_report(story, FACTS, "p1")
    assert report is not None
    assert "Event.hijriYear" in report["unverified_names"]
    assert "Event.year" not in report["unverified_names"]
    assert report["conflicts"] == ["ep:screen:ReadingView"]


# -- designs ------------------------------------------------------------------------------------


def _scenario(**overrides: Any) -> dict[str, Any]:
    s: dict[str, Any] = {
        "description": "shows the year",
        "steps": ["open"],
        "fixture_values": ["570"],
    }
    s.update(overrides)
    return s


def test_a_contract_with_the_wrong_type_or_formatter_is_rejected() -> None:
    design = {
        "data_contracts": [{"field_id": "fld:Event.year", "type": "String", "format_via": None}],
        "test_scenarios": [_scenario(fixture_values=["5 AH"])],
    }
    messages = _messages(validate_design_grounding(design, None, FACTS))
    assert any("declared as 'int?'" in m for m in messages)
    assert any("fmt:dateConverter" in m for m in messages)
    assert any("real value" in m for m in messages)


def test_a_grounded_design_passes() -> None:
    design = {
        "data_contracts": [
            {"field_id": "fld:Event.year", "type": "int?", "format_via": "fmt:dateConverter"}
        ],
        "test_scenarios": [_scenario(intent="new_behaviour")],
    }
    assert validate_design_grounding(design, _story(), FACTS).valid


def test_story_changes_need_intents_and_invariant_scenarios() -> None:
    story = _story(
        behaviour_changes=[{"target": "ep:screen:ReadingView", "kind": "changed"}],
        preserved_behaviours=["Next goes to the next chapter"],
        touches={"invariants": ["inv:scope:book"]},
    )
    design = {"test_scenarios": [_scenario(intent="new_behaviour")]}
    messages = _messages(validate_design_grounding(design, story, FACTS))
    assert any("preserved_behaviour" in m for m in messages)
    assert any("inv:scope:book" in m for m in messages)
    design["test_scenarios"].append(
        _scenario(intent="preserved_behaviour", description="switch the book and check the list")
    )
    assert validate_design_grounding(design, story, FACTS).valid


# -- impact, checklists, design gate ------------------------------------------------------------


def test_impact_finds_the_callers_of_what_the_story_touches(tmp_path: Path) -> None:
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "a.dart").write_text("Text(dateConverter(event.year));\nEvent e;\n")
    (tmp_path / "lib" / "b.dart").write_text("x(dateConverter(chapter.year));\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    design = {
        "data_contracts": [
            {"field_id": "fld:Event.year", "type": "int?", "format_via": "fmt:dateConverter"}
        ]
    }
    impact = impact_for(tmp_path, _story(), design, FACTS)
    by_id = {t["fact_id"]: t for t in impact["targets"]}
    assert by_id["fmt:dateConverter"]["count"] == 2
    assert by_id["fld:Event.year"]["usages"] == ["lib/a.dart:1"]
    assert "lib/b.dart:1" in render_impact(impact)


def test_checklists_are_selected_by_tag_and_stack() -> None:
    lists = checklist_for(["persistence", "scope"], "dart-flutter")
    assert any("background" in i for i in lists["persistence"])
    assert any("AppLifecycleState" in i for i in lists["persistence"])
    assert "scope" in lists and checklist_for([]) == {}
    assert "[scope]" in render_checklist(lists, for_reviewer=True)


def test_the_design_gate_holds_for_changed_behaviour() -> None:
    assert design_approval_reasons(_story()) == []
    reasons = design_approval_reasons(
        _story(
            behaviour_changes=[{"target": "x", "kind": "removed"}],
            overlaps=[{"fact_id": "term:bookmark", "relation": "conflicts"}],
        )
    )
    assert len(reasons) == 2 and "term:bookmark" in reasons[1]


def _text_facts() -> GroundingFacts:
    """A free-text field: the profile keeps only cut-off paragraphs (ending "...") and a blank."""
    return FACTS.model_copy(
        update={
            "fields": [
                *FACTS.fields,
                FieldFact(
                    id="fld:Event.details",
                    entity="Event",
                    name="details",
                    type="String",
                    path="lib/model/Event.dart",
                ),
            ],
            "data_sources": [
                DataSourceFact(
                    path="assets/app.db",
                    kind="sqlite",
                    tables=[
                        TableFact(
                            name="event",
                            columns=[
                                ColumnFact(
                                    name="details",
                                    type="TEXT",
                                    samples=[
                                        "",
                                        "### (The Night Journey from Makkah to the Farthes...",
                                    ],
                                    minimum="### (The Night Journey from Makkah to the Farthes...",
                                    maximum="The Hour has drawn near and the moon...",
                                )
                            ],
                        )
                    ],
                )
            ],
        }
    )


def _details_design(*fixture_values: str) -> dict[str, Any]:
    return {
        "data_contracts": [{"field_id": "fld:Event.details", "type": "String", "format_via": None}],
        "test_scenarios": [_scenario(fixture_values=list(fixture_values))],
    }


def test_a_text_field_with_only_cut_off_samples_is_not_asked_for_a_real_value() -> None:
    # The model cannot type a cut-off paragraph back exactly, and it failed a design for it.
    result = validate_design_grounding(_details_design("A short sample text"), None, _text_facts())
    assert not any("real value" in m for m in _messages(result))


def test_a_whole_short_value_is_still_asked_for() -> None:
    facts = _text_facts()
    column = facts.data_sources[0].tables[0].columns[0]
    column.samples.append("Badr")
    assert any(
        "real value" in m and "Badr" in m
        for m in _messages(validate_design_grounding(_details_design("other"), None, facts))
    )
    assert validate_design_grounding(_details_design("Badr"), None, facts).valid


def test_the_last_attempt_does_not_insist_on_what_only_improves_a_design() -> None:
    design = {
        "data_contracts": [
            {"field_id": "fld:Event.year", "type": "int?", "format_via": "fmt:dateConverter"}
        ],
        "test_scenarios": [_scenario(fixture_values=["5 AH"])],
    }
    story = _story(
        behaviour_changes=[{"target": "ep:screen:ReadingView", "kind": "changed"}],
        preserved_behaviours=["Next goes to the next chapter"],
    )
    assert not validate_design_grounding(design, story, FACTS, strict=True).valid
    assert validate_design_grounding(design, story, FACTS, strict=False).valid


def test_what_the_code_declares_is_checked_on_every_attempt() -> None:
    design = {
        "data_contracts": [{"field_id": "fld:Event.year", "type": "String", "format_via": None}],
        "test_scenarios": [_scenario()],
    }
    messages = _messages(validate_design_grounding(design, None, FACTS, strict=False))
    assert any("declared as 'int?'" in m for m in messages)
    assert any("fmt:dateConverter" in m for m in messages)


def test_the_last_attempt_does_not_ask_for_an_overlap_per_common_word() -> None:
    story = _story(title="Bookmark an event", i_want="to bookmark an event")
    assert not validate_story_grounding(story, FACTS, strict=True).valid
    assert validate_story_grounding(story, FACTS, strict=False).valid
    # what the story cites and states is checked on every attempt
    bad = _story(overlaps=[], touches={"entry_points": ["ep:screen:Nowhere"]})
    assert not validate_story_grounding(bad, FACTS, strict=False).valid


def _with_terms() -> GroundingFacts:
    return FACTS.model_copy(
        update={
            "glossary": [
                *FACTS.glossary,
                GlossaryTerm(id="term:read", term="read", symbols=["LastRead", "LastReadData"]),
                GlossaryTerm(id="term:time", term="time", symbols=["ReminderTime"]),
            ]
        }
    )


def test_an_ordinary_word_does_not_demand_an_overlap_unless_a_code_symbol_is_named() -> None:
    plain = _story(
        title="Show reading time",
        i_want="to read how long an event takes",
        overlaps=[{"fact_id": "none", "relation": "none"}],
    )
    assert validate_story_grounding(plain, _with_terms()).valid
    named = _story(
        title="Show reading time",
        i_want="to change LastRead",
        overlaps=[{"fact_id": "none", "relation": "none"}],
    )
    result = validate_story_grounding(named, _with_terms())
    assert not result.valid and "term:read" in _messages(result)[0]


def test_a_domain_word_still_demands_an_overlap_but_only_when_the_story_asks_for_it() -> None:
    reason_only = _story(
        title="Show reading time",
        i_want="to see how long an event takes",
        so_that="I can bookmark the long ones later",
        overlaps=[{"fact_id": "none", "relation": "none"}],
    )
    assert validate_story_grounding(reason_only, _with_terms()).valid  # 'bookmark' only in so_that
    asked = _story(
        title="Bookmark an event",
        i_want="to bookmark an event",
        overlaps=[{"fact_id": "none", "relation": "none"}],
    )
    assert not validate_story_grounding(asked, _with_terms()).valid


def test_a_story_may_cite_an_existing_component_and_not_an_invented_one() -> None:
    from gtaf_factory.schemas.repo_profile import ComponentFact

    facts = FACTS.model_copy(
        update={
            "components": [
                ComponentFact(
                    id="cmp:NextPreviousButtonWidget",
                    name="NextPreviousButtonWidget",
                    path="lib/widget/ReadingView.dart",
                    line=486,
                    used_by=["ReadingView"],
                )
            ]
        }
    )
    exists = _story(
        overlaps=[
            {
                "fact_id": "cmp:NextPreviousButtonWidget",
                "relation": "exists",
                "note": "already built",
            }
        ]
    )
    assert validate_story_grounding(exists, facts).valid
    invented = _story(overlaps=[{"fact_id": "cmp:PreviousNextBar", "relation": "exists"}])
    result = validate_story_grounding(invented, facts)
    assert not result.valid and "cmp:PreviousNextBar" in _messages(result)[0]
