"""Deterministic Markdown rendering for validated Design artefacts."""

import re
from typing import Any

# Every LLM-supplied string is rendered as a single inline value (a list
# item, a heading fragment, a body line) — never as a multi-line Markdown
# block. Without escaping, a field containing an embedded blank line
# followed by "#"/"##..." renders as a real heading (confirmed: a
# component name containing "\n\n# Injected Heading\n\n..." produces an
# actual H1 that outranks the document's own title), and a field
# containing "\n- " or "\n1. " could similarly inject a bullet/ordered
# item outside its intended list. Collapsing embedded newlines to spaces
# closes both: the text still reads fully (nothing is dropped), it just
# can no longer start a new line of its own.
_NEWLINES_RE = re.compile(r"\s*\n\s*")


def _escape_inline(value: str) -> str:
    """Neutralize a single LLM-supplied string for safe inline Markdown use.

    Collapses any embedded newline (and surrounding whitespace) to a
    single space so the value can never start a new Markdown line/heading/
    list item of its own, regardless of what character follows.
    """
    return _NEWLINES_RE.sub(" ", value).strip()


SECTION_TITLES = (
    ("feature_overview", "1. Feature Overview"),
    ("user_journey", "2. User Journey"),
    ("components", "3. Screen/Component Requirements"),
    ("states", "4. UI States"),
    ("interactions", "5. Interaction Behaviour"),
    ("error_handling", "6. Error Handling"),
    ("empty_states", "7. Empty States"),
    ("loading_states", "8. Loading States"),
    ("accessibility_requirements", "9. Accessibility Requirements"),
    ("edge_cases", "10. Edge Cases"),
    ("technical_constraints", "11. Technical Constraints"),
    ("test_scenarios", "12. Acceptance-Test Scenarios"),
)


def render_design_markdown(
    content: dict[str, Any],
    story: dict[str, Any] | None = None,
    artefact_version: int | None = None,
) -> str:
    """Render one validated Design payload in stable section order.

    ``story`` is the source User Story's own validated content (as fetched
    by the caller, e.g. ``DesignAgentService`` — this function stays DB-free
    and never fetches it itself). When supplied, its human-readable
    ``story_id``/``title`` are rendered alongside the story's lineage UUID
    so a human reader can identify the source story without a separate
    lookup; the design's own ``source_story_id`` (the trusted lineage UUID)
    is always rendered regardless, since it is what the traceability chain
    is keyed on.

    ``artefact_version`` is the persisted ``Artefact.version`` (an
    orchestrator-assigned integer, distinct from the LLM-chosen
    human-readable ``design_id`` like "DS-001") — rendered in the header
    when supplied so a reader can tell which version of the design
    lineage this document is.
    """
    story_label = f"`{content['source_story_id']}`"
    if story is not None and story.get("story_id") and story.get("title"):
        story_label = (
            f"{_escape_inline(str(story['story_id']))}: {_escape_inline(str(story['title']))} "
            f"(`{content['source_story_id']}`)"
        )
    version_suffix = f" (v{artefact_version})" if artefact_version is not None else ""
    lines = [
        f"# Design {_escape_inline(content['design_id'])}{version_suffix}",
        "",
        f"- Source story: {story_label}",
        f"- Source story version: {content.get('source_story_version') or 'not provided'}",
        f"- Schema version: `{content.get('schema_version', 'design-v1')}`",
        "",
    ]
    for key, title in SECTION_TITLES:
        lines.extend([f"## {title}", ""])
        value = content[key]
        if key == "feature_overview":
            # feature_overview is a required, non-empty string (schema-enforced).
            lines.extend([_escape_inline(value), ""])
        elif key == "components":
            lines.extend(_render_components(value))
        elif key == "test_scenarios":
            lines.extend(_render_scenarios(value))
        else:
            lines.extend(_render_list(value))

    lines.extend(["## Assumptions and Limitations", ""])
    lines.extend(_render_list(content.get("assumptions", [])))
    lines.extend(_render_list(content.get("limitations", [])))
    if isinstance(content.get("ui_consistency"), dict):
        lines.extend(_render_ui_consistency(content["ui_consistency"]))
    return "\n".join(lines).rstrip() + "\n"


def _render_ui_consistency(section: dict[str, Any]) -> list[str]:
    """The design's fit with the existing UI, as an element-by-element build table."""
    lines = ["## UI Consistency (build every element exactly like this)", ""]
    reference = section.get("design_system_reference") or {}
    if reference.get("profile_id"):
        lines.extend(
            [
                f"Checked against repository profile `{reference['profile_id'][:8]}` at commit "
                f"`{str(reference.get('commit_sha', ''))[:12]}`.",
                "",
            ]
        )
    if section.get("reference_files"):
        lines.extend(["Reference files (build the change like these):", ""])
        lines.extend(
            f"- `{r['path']}`: {_escape_inline(str(r.get('why', '')))}"
            for r in section["reference_files"]
        )
        lines.append("")
    specs = section.get("element_specs") or []
    if specs:
        lines.extend(
            [
                "| Element | Screen | Build with | Classes | Tokens | Like |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
        )
        for spec in specs:
            cells = [
                str(spec.get("element", "")),
                str(spec.get("screen", "")),
                f"`{spec.get('build_with', '')}`",
                " ".join(f"`{c}`" for c in spec.get("classes") or []),
                ", ".join(str(t) for t in spec.get("tokens") or []),
                f"`{spec['reference']}`" if spec.get("reference") else "",
            ]
            lines.append("| " + " | ".join(_escape_cell(c) for c in cells) + " |")
        lines.append("")
    if section.get("components_reused"):
        names = ", ".join(f"{c['name']} (`{c['path']}`)" for c in section["components_reused"])
        lines.extend([f"Components reused: {names}", ""])
    for key, title in (
        ("new_components", "New component"),
        ("deviations", "Deviation from the style guide"),
    ):
        for item in section.get(key) or []:
            label = _escape_inline(str(item.get("name") or item.get("rule")))
            reason = _escape_inline(str(item.get("justification", "")))
            lines.append(f"- {title}: {label}: {reason}")
    if section.get("new_dependencies"):
        lines.append("- New dependencies: " + ", ".join(map(str, section["new_dependencies"])))
    return lines


def _escape_cell(value: str) -> str:
    return _escape_inline(value).replace("|", "\\|")


def _render_list(items: list[str]) -> list[str]:
    if not items:
        return ["Not applicable.", ""]
    return [*(f"- {_escape_inline(item)}" for item in items), ""]


def _render_components(components: list[dict[str, Any]]) -> list[str]:
    # components is a required, non-empty list (schema-enforced: min_length=1).
    lines: list[str] = []
    for component in components:
        lines.extend(
            [
                f"### {_escape_inline(component['name'])}",
                "",
                _escape_inline(component["purpose"]),
                "",
            ]
        )
        for field_name, label in (
            ("responsibilities", "Responsibilities"),
            ("inputs", "Inputs"),
            ("outputs", "Outputs"),
            ("data", "Data"),
            ("dependencies", "Dependencies"),
            ("implementation_requirements", "Implementation requirements"),
        ):
            lines.extend([f"**{label}**", "", *_render_list(component.get(field_name, []))])
    return lines


def _render_scenarios(scenarios: list[dict[str, Any]]) -> list[str]:
    # test_scenarios is a required, non-empty list (schema-enforced: min_length=1).
    lines: list[str] = []
    for scenario in scenarios:
        lines.extend(
            [
                f"### {_escape_inline(scenario['scenario_id'])}: "
                f"{_escape_inline(scenario['description'])}",
                "",
                f"- Acceptance criterion: {_escape_inline(scenario['acceptance_criteria_ref'])}",
                "- Preconditions:",
                *_render_list(scenario.get("preconditions", [])),
                "- Steps:",
                *_render_numbered(scenario["steps"]),
                f"- Expected result: {_escape_inline(scenario['expected_result'])}",
                "",
            ]
        )
    return lines


def _render_numbered(items: list[str]) -> list[str]:
    if not items:
        return ["  Not applicable.", ""]
    return [
        *(f"  {index}. {_escape_inline(item)}" for index, item in enumerate(items, start=1)),
        "",
    ]
