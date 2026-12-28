"""The Design Agent's output, in full, for a person who has to judge the design.

Every section of the stored design is shown, with its reasoning: what each component is for and
what it owns, what flows in and out of it, what it depends on, how every acceptance criterion is
verified, and what the agent assumed or left open. Nothing is summarised away, so an engineer can
review the design from this screen alone (the raw JSON and the Markdown rendering remain one
choice away).

The story is optional: without it the coverage table is left out rather than guessed.
"""

from __future__ import annotations

import json
from typing import Any

from rich.console import Group, RenderableType
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from gtaf_factory.cli.format import Glyphs
from gtaf_factory.cli.ui.cards import attachments_section, run_line
from gtaf_factory.orchestrator.costs import RunCost

#: Sections that are plain lists of statements, in the order the design states them.
LIST_SECTIONS = (
    ("states", "UI states", "every state the feature can be in"),
    ("interactions", "Interaction behaviour", "what happens on each user action"),
    ("error_handling", "Error handling", "what fails and what the user sees"),
    ("empty_states", "Empty states", "what is shown when there is nothing to show"),
    ("loading_states", "Loading states", "what is shown while waiting"),
    ("accessibility_requirements", "Accessibility", "requirements the build must meet"),
    ("edge_cases", "Edge cases", "unusual inputs and conditions"),
    ("technical_constraints", "Technical constraints", "limits the build must respect"),
)


def _norm(text: object) -> str:
    return " ".join(str(text).split()).casefold()


def _section(title: str, hint: str = "") -> RenderableType:
    label = Text(title, style="key")
    if hint:
        label.append(f"  {hint}", style="muted")
    return Group(Text(), Rule(label, align="left", style="muted"))


def _bullets(items: list[Any] | None, g: Glyphs) -> list[Text]:
    return [Text(f"  {g.dot} {item}") for item in (items or [])] or [Text("  none", style="muted")]


def _numbered(items: list[Any] | None) -> list[Text]:
    return [Text(f"  {i}. {item}") for i, item in enumerate(items or [], start=1)] or [
        Text("  none", style="muted")
    ]


def _fields(rows: list[tuple[str, list[str]]], g: Glyphs) -> RenderableType:
    """Labelled bullet lists: the label once, then one line per item. Empty fields are skipped."""
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="muted", no_wrap=True, min_width=16)
    grid.add_column(overflow="fold")
    shown = 0
    for label, items in rows:
        if not items:
            continue
        shown += 1
        grid.add_row(label, Text("\n".join(f"{g.dot} {item}" for item in items)))
    return grid if shown else Text("  no further detail given", style="muted")


# ----- coverage -----------------------------------------------------------------------------------


def coverage(design: dict[str, Any], story: dict[str, Any] | None) -> list[tuple[str, list[str]]]:
    """``(acceptance criterion, ids of the test scenarios that cite it)`` for every criterion."""
    scenarios = design.get("test_scenarios") or []
    criteria = [str(c) for c in (story or {}).get("acceptance_criteria") or []]
    return [
        (
            criterion,
            [
                str(s.get("scenario_id", "?"))
                for s in scenarios
                if _norm(s.get("acceptance_criteria_ref", "")) == _norm(criterion)
            ],
        )
        for criterion in criteria
    ]


def _coverage_table(rows: list[tuple[str, list[str]]], g: Glyphs) -> RenderableType:
    table = Table(expand=False)
    table.add_column("#", justify="right", no_wrap=True)
    table.add_column("Acceptance criterion (from the approved story)", overflow="fold")
    table.add_column("Verified by", overflow="fold")
    for index, (criterion, ids) in enumerate(rows, start=1):
        table.add_row(
            str(index),
            criterion,
            Text(", ".join(ids)) if ids else Text(f"{g.failed} no test scenario", style="warn"),
        )
    return table


# ----- the parts ----------------------------------------------------------------------------------


def _components(components: list[dict[str, Any]], g: Glyphs) -> list[RenderableType]:
    parts: list[RenderableType] = []
    for index, component in enumerate(components, start=1):
        parts += [
            Text(),
            Text.assemble((f"{index}. ", "muted"), (str(component.get("name", "")), "accent")),
            Text(f"   {component.get('purpose', '')}"),
            Padding(
                _fields(
                    [
                        ("Responsibilities", component.get("responsibilities") or []),
                        ("Inputs", component.get("inputs") or []),
                        ("Outputs", component.get("outputs") or []),
                        ("Data", component.get("data") or []),
                        ("Depends on", component.get("dependencies") or []),
                        ("Build requirements", component.get("implementation_requirements") or []),
                    ],
                    g,
                ),
                (0, 0, 0, 3),
            ),
        ]
    return parts


def _component_links(components: list[dict[str, Any]], g: Glyphs) -> list[Text]:
    """``A -> B`` for every dependency that names another component of this design: how the parts
    fit together, derived from the dependencies the design itself lists."""
    names = [str(c.get("name", "")) for c in components]
    links: list[Text] = []
    for component in components:
        own = str(component.get("name", ""))
        for dependency in component.get("dependencies") or []:
            for other in names:
                if other and other != own and _norm(other) in _norm(dependency):
                    links.append(Text(f"  {own} {g.arrow} {other}   ({dependency})"))
    return links


def _scenarios(scenarios: list[dict[str, Any]], g: Glyphs) -> list[RenderableType]:
    parts: list[RenderableType] = []
    for scenario in scenarios:
        parts += [
            Text(),
            Text.assemble(
                (f"{scenario.get('scenario_id', '?')}  ", "accent"),
                str(scenario.get("description", "")),
            ),
            Text.assemble(
                ("   Verifies  ", "muted"), str(scenario.get("acceptance_criteria_ref", ""))
            ),
        ]
        if scenario.get("preconditions"):
            parts.append(Text("   Given", style="muted"))
            parts += [Text(f"     {g.dot} {p}") for p in scenario["preconditions"]]
        parts.append(Text("   When", style="muted"))
        parts += [
            Text(f"     {i}. {step}") for i, step in enumerate(scenario.get("steps") or [], 1)
        ]
        parts.append(
            Text.assemble(("   Then  ", "muted"), str(scenario.get("expected_result", "")))
        )
    return parts


def _ui_consistency(section: dict[str, Any], g: Glyphs) -> list[RenderableType]:
    parts: list[RenderableType] = [
        _section(
            "UI consistency", "how every visible element is built so it matches the existing UI"
        )
    ]
    reference = section.get("design_system_reference") or {}
    if reference.get("profile_id"):
        parts.append(
            Text(
                f"Checked against repository profile {str(reference['profile_id'])[:8]} at commit "
                f"{str(reference.get('commit_sha', ''))[:12]}.",
                style="muted",
            )
        )
    if section.get("reference_files"):
        parts.append(Text("Built like these existing files", style="key"))
        parts += [
            Text.assemble((f"  {r.get('path', '')}", "accent"), f"  {r.get('why', '')}")
            for r in section["reference_files"]
        ]
    specs = section.get("element_specs") or []
    if specs:
        table = Table(title="Elements", title_justify="left", title_style="key", expand=False)
        for column in ("Element", "Screen", "Build with", "Classes", "Tokens", "Like"):
            table.add_column(column, overflow="fold")
        for spec in specs:
            table.add_row(
                str(spec.get("element", "")),
                str(spec.get("screen", "")),
                str(spec.get("build_with", "")),
                " ".join(spec.get("classes") or []),
                ", ".join(str(t) for t in spec.get("tokens") or []),
                str(spec.get("reference", "")),
            )
        parts += [Text(), table]
    if section.get("components_reused"):
        parts += [Text(), Text("Existing components reused", style="key")]
        parts += [
            Text(f"  {g.dot} {c.get('name', '')}  ({c.get('path', '')})")
            for c in section["components_reused"]
        ]
    for key, title, name_key in (
        ("new_components", "New components (why no existing one serves)", "name"),
        ("deviations", "Deviations from the style guide", "rule"),
    ):
        items = section.get(key) or []
        if not items:
            continue
        parts += [Text(), Text(title, style="warn")]
        for item in items:
            parts.append(
                Text(f"  {g.dot} {item.get(name_key, '')}: {item.get('justification', '')}")
            )
            if item.get("composed_from"):
                parts.append(Text(f"      built from {', '.join(item['composed_from'])}"))
    if section.get("new_dependencies"):
        parts += [Text(), Text("New dependencies", style="warn")]
        parts += _bullets(section["new_dependencies"], g)
    if not (specs or section.get("components_reused") or section.get("new_components")):
        parts.append(Text("  no element-level detail given", style="muted"))
    return parts


# ----- the card -----------------------------------------------------------------------------------


def render_design_card(
    design: dict[str, Any],
    story: dict[str, Any] | None,
    g: Glyphs,
    version: int | None = None,
    *,
    run: RunCost | None = None,
    revision_comments: list[str] | None = None,
    attachments: list[tuple[str, str, str]] | None = None,
) -> RenderableType:
    parts: list[RenderableType] = []

    head = Text()
    head.append(f"{design.get('design_id', 'DS')}  ", style="accent")
    if story and story.get("title"):
        head.append(f"Design for {story.get('story_id', 'the story')}: ", style="key")
        head.append(str(story["title"]), style="key")
    else:
        head.append("Design", style="key")
    parts.append(head)

    for number, comment in enumerate(revision_comments or [], start=1):
        parts.append(Text(f"Revision {number} asked for: {comment}", style="muted"))

    parts += attachments_section(attachments or [])

    parts += [
        _section("Feature overview", "what is being built and why"),
        Text(design.get("feature_overview", "")),
    ]

    rows = coverage(design, story)
    scenarios = design.get("test_scenarios") or []
    if rows:
        covered = sum(1 for _, ids in rows if ids)
        parts += [
            _section(
                "Requirement coverage",
                f"{covered}/{len(rows)} acceptance criteria cited by {len(scenarios)} "
                f"test scenario{'s' if len(scenarios) != 1 else ''}",
            ),
            _coverage_table(rows, g),
        ]

    parts += [
        _section("User journey", "the steps a person takes, in order"),
        *_numbered(design.get("user_journey")),
    ]

    components = design.get("components") or []
    parts += [_section("Components", f"{len(components)} the design introduces or changes")]
    parts += _components(components, g)
    links = _component_links(components, g)
    if links:
        parts += [Text(), Text("How the components connect", style="key"), *links]

    for key, title, hint in LIST_SECTIONS:
        parts += [_section(title, hint), *_bullets(design.get(key), g)]

    parts += [_section("Test scenarios", "how the design is verified, given / when / then")]
    parts += _scenarios(scenarios, g)

    if isinstance(design.get("ui_consistency"), dict):
        parts += _ui_consistency(design["ui_consistency"], g)

    parts += [
        _section("Assumptions", "taken as true without being told"),
        *_bullets(design.get("assumptions"), g),
        _section("Limitations and open questions", "what this design does not settle"),
        *_bullets(design.get("limitations"), g),
    ]

    trace = Table.grid(padding=(0, 2))
    trace.add_column(style="muted", no_wrap=True)
    trace.add_column(overflow="fold")
    trace.add_row("Schema", str(design.get("schema_version", "")))
    story_ref = f"{design.get('source_story_id', '?')} v{design.get('source_story_version', '?')}"
    trace.add_row("Implements", f"user story {story_ref}")
    if design.get("source_artefact_ids"):
        trace.add_row("Also used", ", ".join(str(i) for i in design["source_artefact_ids"]))
    parts += [_section("Evidence and traceability"), trace]
    parts += [Text(), Text.assemble(("Design run  ", "muted"), run_line(run, g))]

    suffix = f" v{version}" if version else ""
    return Panel(
        Group(*parts),
        title=Text(f"Design{suffix}", style="brand"),
        title_align="left",
        border_style="accent",
    )


def design_json(design: dict[str, Any]) -> str:
    return json.dumps(design, indent=2, ensure_ascii=False)
