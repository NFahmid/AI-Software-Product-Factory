"""Reference files for a story, and the design's ui_consistency checked against the profile."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.agents.common.ui_references import (
    profile_reader,
    render_references,
    select_references,
    story_text,
)
from gtaf_factory.agents.repo_profile.style import collect_style_facts
from gtaf_factory.orchestrator.design.markdown import render_design_markdown
from gtaf_factory.orchestrator.validation.design_ui_validator import validate_design_ui
from gtaf_factory.schemas.design import DesignArtefact
from tests.ui_check.support import FILES, write

STORY_404 = {
    "title": "Add a way back home from the 404 page",
    "i_want": "a link on the not found page that takes me to the home page",
    "so_that": "I am not stuck",
    "acceptance_criteria": ["When the 404 page shows, I see a Go to Home link"],
}


@pytest.fixture
def style(tmp_path: Path) -> dict[str, Any]:
    return collect_style_facts(write(tmp_path, FILES)).model_dump()


def test_the_404_story_gets_its_page_the_shell_and_how_links_are_built(style) -> None:
    choices = select_references(style, story_text(STORY_404))
    paths = [c.path for c in choices]

    assert paths[0] == "pages/404.jsx"  # the file the story is about
    assert "components/nav-bar.jsx" in paths  # builds a link as Button > a
    assert "components/button.jsx" in paths
    assert "components/layout.jsx" in paths  # the shell most pages use
    assert any(p in paths for p in ("pages/index.jsx", "pages/about.jsx"))  # a native page
    assert len(paths) <= 5


def test_the_design_choice_comes_first_and_files_are_read_from_the_profile(style) -> None:
    choices = select_references(style, story_text(STORY_404), chosen=["pages/about.jsx"])
    assert choices[0].path == "pages/about.jsx" and choices[0].reason == "chosen by the design"

    text = render_references(choices[:2], profile_reader(style), 4_000)
    assert "--- begin pages/about.jsx ---" in text and "About the Bookreader" in text
    assert len(text) <= 4_000


VALID = {
    "reference_files": [{"path": "pages/about.jsx", "why": "page shell and container"}],
    "element_specs": [
        {"element": "page", "build_with": "components/layout.jsx"},
        {
            "element": "container",
            "build_with": "recipe:page-container",
            "classes": ["w-full", "max-w-3xl", "px-4", "py-2", "m-auto", "text-primary-6"],
        },
        {
            "element": "Go to Home link",
            "build_with": "recipe:Link",
            "classes": ["text-primary-6", "hover:underline"],
            "tokens": ["primary-6"],
            "reference": "components/nav-bar.jsx:8",
        },
    ],
    "components_reused": [{"name": "Layout", "path": "components/layout.jsx"}],
}


def test_a_design_built_from_the_project_passes(style) -> None:
    assert validate_design_ui({"ui_consistency": VALID}, style).valid


def test_every_unknown_path_class_and_token_is_an_error_with_the_alternative(style) -> None:
    bad = {
        "reference_files": [{"path": "src/pages/Home.tsx", "why": "x"}],
        "element_specs": [
            {
                "element": "link",
                "build_with": "components/Link.jsx",
                "classes": ["text-blue-600", "rounded-sm", "p-[13px]", "xl:px-8"],
                "tokens": ["primary", "brand-500"],
            },
            {"element": "card", "build_with": "recipe:card"},
            {"element": "hero", "build_with": "new:Hero"},
        ],
        "components_reused": [{"name": "Card", "path": "components/card.jsx"}],
    }
    errors = validate_design_ui({"ui_consistency": bad}, style).errors
    messages = " | ".join(f"{e.path}: {e.message}" for e in errors)

    assert "src/pages/Home.tsx" in messages and "components/Link.jsx" in messages
    assert "'text-blue-600': the project neither uses nor defines it" in messages
    assert "text-primary-6" in messages  # the alternative the project uses
    assert "'rounded-sm': it draws on a broken token" in messages
    assert "'p-[13px]': arbitrary values" in messages
    assert "variant 'xl:'" in messages
    assert "token 'primary' is broken" in messages and "'brand-500' is not defined" in messages
    assert "no measured recipe for 'card'" in messages
    assert "'new:Hero' is not declared" in messages
    assert "components/card.jsx" in messages
    assert all(e.code.value == "ui_inconsistent" for e in errors)


def _classes_and_tokens(classes: list[str], tokens: list[str] | None = None) -> dict[str, Any]:
    spec = {"element": "button", "build_with": "components/button.jsx", "classes": classes}
    return {"ui_consistency": {"element_specs": [spec | {"tokens": tokens or []}]}}


@pytest.mark.parametrize(
    "name",
    ["w-10", "h-11", "mt-1", "-mt-1", "gap-x-3", "w-1/3", "max-w-md", "min-h-screen", "right-6"],
)
def test_a_standard_tailwind_size_the_project_never_used_is_accepted(style, name) -> None:
    assert name not in {u["name"] for u in style["class_vocabulary"]}
    assert validate_design_ui(_classes_and_tokens([name], [name]), style).valid


@pytest.mark.parametrize(
    "name",
    ["w-13", "w-[40px]", "-w-10", "-p-2", "p-auto", "w-banana", "mt-1x", "text-blue-600", "z-99"],
)
def test_anything_off_the_default_size_scale_is_still_an_error(style, name) -> None:
    assert not validate_design_ui(_classes_and_tokens([name]), style).valid


def test_default_sizes_need_tailwind_with_its_own_spacing_scale(style) -> None:
    design = _classes_and_tokens(["w-10"])
    assert not validate_design_ui(design, style | {"uses_tailwind": False}).valid

    own = {"theme_key": "spacing", "name": "18", "value": "4.5rem", "replaces_defaults": True}
    replaced = style | {"defined_tokens": [*style["defined_tokens"], own]}
    assert not validate_design_ui(design, replaced).valid

    extended = style | {
        "defined_tokens": [*style["defined_tokens"], own | {"replaces_defaults": False}]
    }
    assert validate_design_ui(design, extended).valid


def test_the_section_is_required_only_when_the_repository_has_a_ui(style) -> None:
    missing = validate_design_ui({}, style)
    assert not missing.valid and missing.errors[0].path == "ui_consistency"
    assert validate_design_ui({}, None).valid  # no profile
    assert validate_design_ui({}, {"ui_index": [], "class_vocabulary": []}).valid  # no UI


def test_design_v1_content_still_validates_and_v2_renders_a_build_table() -> None:
    base = {
        "design_id": "DS-001",
        "feature_overview": "x",
        "user_journey": ["a"],
        "components": [{"name": "Page", "purpose": "p"}],
        "states": ["s"],
        "interactions": ["i"],
        "error_handling": ["Not applicable: none"],
        "empty_states": ["Not applicable: none"],
        "loading_states": ["Not applicable: none"],
        "accessibility_requirements": ["a"],
        "edge_cases": ["e"],
        "technical_constraints": ["t"],
        "test_scenarios": [
            {
                "scenario_id": "TS-001",
                "description": "d",
                "acceptance_criteria_ref": "c",
                "steps": ["s"],
                "expected_result": "r",
            }
        ],
        "source_story_id": "00000000-0000-0000-0000-000000000001",
    }
    assert (
        DesignArtefact.model_validate({**base, "schema_version": "design-v1"}).ui_consistency
        is None
    )

    v2 = DesignArtefact.model_validate(
        {**base, "schema_version": "design-v2", "ui_consistency": VALID}
    )
    markdown = render_design_markdown(v2.model_dump(mode="json"))
    assert "## UI Consistency (build every element exactly like this)" in markdown
    assert "| Go to Home link |  | `recipe:Link` | `text-primary-6` `hover:underline` |" in markdown
    assert "Components reused: Layout (`components/layout.jsx`)" in markdown
