"""The visual check's deterministic parts: routes to render, and judging what was rendered.

The rendering itself runs in the preview image (docker); these tests feed ``judge`` the manifest
``sandbox/preview/capture.py`` writes, and check that it blocks only what the change caused.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.agents.repo_profile.style import collect_style_facts
from gtaf_factory.factory_common.ui_check.changes import ChangedFile
from gtaf_factory.orchestrator.ui_check.preview import (
    _Target,
    fill_route,
    judge,
    palette,
    pick_targets,
)
from tests.ui_check.support import FILES, write

PALETTE = {(84, 71, 56), (252, 243, 233), (255, 255, 255), (0, 0, 0)}


@pytest.fixture
def style(tmp_path: Path) -> dict[str, Any]:
    return collect_style_facts(write(tmp_path, FILES)).model_dump()


def page(
    pid: str, width: int, *, status: int = 200, overflow: bool = False, **extra: Any
) -> dict[str, Any]:
    return {
        "id": pid,
        "route": "/x",
        "viewport": [width, 800],
        "status": status,
        "overflow_x": overflow,
        "text_chars": 40,
        "elements": extra.get("elements", []),
        "console_errors": extra.get("errors", []),
        "screenshot": f"{pid}-{width}.png",
    }


TARGETS = [
    _Target(
        route="/404",
        path="pages/404.jsx",
        reference_route="/about",
        reference_path="pages/about.jsx",
    )
]


def test_routes_fill_dynamic_segments_or_are_skipped() -> None:
    assert fill_route("/books/[bookId]", {"bookId": "1"}) == "/books/1"
    assert fill_route("/books/[bookId]", {}) is None
    assert fill_route("/404", {}) == "/404"


def test_changed_pages_get_a_reference_page_to_compare_with(style) -> None:
    files = [ChangedFile(path="pages/404.jsx", status="modified", added={1: "x"})]
    [target] = pick_targets(files, style, None, {"title": "404 page link"}, {})

    assert (target.route, target.path) == ("/404", "pages/404.jsx")
    assert target.reference_path in ("pages/index.jsx", "pages/about.jsx")


def test_a_changed_component_brings_the_pages_that_use_it(style) -> None:
    files = [ChangedFile(path="components/layout.jsx", status="modified", added={1: "x"})]
    routes = {t.route for t in pick_targets(files, style, None, None, {"bookId": "7"})}
    assert routes <= {"/", "/about", "/books/7"} and len(routes) == 3


def test_a_page_that_does_not_render_blocks_only_when_the_reference_does() -> None:
    broken = {"pages": [page("c0", 375, status=500), page("r0", 375)]}
    found = judge(broken, TARGETS, PALETTE)
    assert [f["rule"] for f in found.findings] == ["VIS-01"] and found.findings[0]["blocking"]

    environment = {"pages": [page("c0", 375, status=500), page("r0", 375, status=500)]}
    skipped = judge(environment, TARGETS, PALETTE)
    assert skipped.skipped and not skipped.findings  # the environment, not the change


def test_mobile_overflow_and_new_console_errors_are_reported() -> None:
    manifest = {
        "pages": [
            page("c0", 375, overflow=True, errors=["console: boom"]),
            page("r0", 375),
            page("c0", 1280, overflow=True),
            page("r0", 1280),
        ]
    }
    found = {(f["rule"], f["blocking"]) for f in judge(manifest, TARGETS, PALETTE).findings}
    assert found == {("VIS-03", True), ("VIS-02", False)}  # desktop overflow is not judged


def test_colours_outside_the_palette_and_the_reference_page_are_advisory() -> None:
    blue = {
        "selector": "a",
        "text": "Go to Home",
        "color": "rgb(37, 99, 235)",
        "background": "rgba(0, 0, 0, 0)",
    }
    brown = {
        "selector": "a",
        "text": "Home",
        "color": "rgb(84, 71, 56)",
        "background": "rgba(0, 0, 0, 0)",
    }
    manifest = {"pages": [page("c0", 1280, elements=[blue, brown]), page("r0", 1280)]}

    [finding] = judge(manifest, TARGETS, PALETTE).findings
    assert finding["rule"] == "VIS-04" and not finding["blocking"]
    assert "rgb(37, 99, 235)" in finding["message"] and "Go to Home" in finding["message"]


def test_a_server_that_never_starts_skips_the_check() -> None:
    outcome = judge(
        {"error": "the server did not answer within 240 s", "pages": []}, TARGETS, PALETTE
    )
    assert outcome.skipped and "could not be rendered" in outcome.skipped


def test_the_palette_is_the_working_colour_tokens(style) -> None:
    colours = palette(style)
    assert (84, 71, 56) in colours  # primary-6 #544738
    assert len(colours) == 2 + 4  # black, white + primary-1/4/6, neutral-3 (#ffffff is white)
