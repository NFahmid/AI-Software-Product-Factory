"""The v4 style facts: defined tokens, recipes, the page shell, compositions, the UI index.

All measured without a model on the small Bookreader-like repository in ``support``; every number
asserted here is one counted in those files.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from gtaf_factory.agents.repo_profile.design_tokens import (
    css_tokens,
    read_js_object,
    tailwind_tokens,
)
from gtaf_factory.agents.repo_profile.style import collect_style_facts
from gtaf_factory.agents.repo_profile.ui_structure import route_of
from gtaf_factory.factory_common.ui_check.jsx import page_shell, scan
from gtaf_factory.schemas.repo_profile import StyleFacts
from tests.ui_check.support import FILES, TAILWIND, write


@pytest.fixture
def style(tmp_path: Path) -> StyleFacts:
    return collect_style_facts(write(tmp_path, FILES))


def test_tailwind_tokens_are_read_from_nested_scales_without_running_the_config() -> None:
    tokens = {(t.theme_key, t.name): t for t in tailwind_tokens(TAILWIND, "tailwind.config.js")}

    assert tokens[("colors", "primary-6")].value == "#544738"
    assert tokens[("colors", "primary")].value == "hsl(var(--primary))"  # DEFAULT -> the scale
    assert tokens[("colors", "neutral")].value == "#ffffff"
    assert tokens[("borderRadius", "lg")].category == "radius"
    assert tokens[("boxShadow", "xl")].category == "shadow"
    assert not any(t.replaces_defaults for t in tokens.values())  # all under theme.extend


def test_tokens_pointing_at_undeclared_css_variables_are_broken(style: StyleFacts) -> None:
    tokens = {(t.theme_key, t.name): t for t in style.defined_tokens}

    assert tokens[("colors", "primary")].broken
    assert "--primary is never declared" in tokens[("colors", "primary")].broken_reason
    assert tokens[("borderRadius", "lg")].broken and tokens[("borderRadius", "sm")].broken
    assert not tokens[("colors", "primary-6")].broken
    # use counts: text-primary-6 (x3 pages) + hover:bg-primary-6 + the nav link
    assert tokens[("colors", "primary-6")].used >= 4


def test_css_variables_and_tailwind_v4_theme_blocks_are_tokens() -> None:
    css = """
    @theme { --color-brand-500: #0a84ff; --radius-card: 12px; --font-display: "Inter"; }
    :root { --radius: 0.5rem; --primary: 222 47% 11%; }
    .dark { --primary: 210 40% 98%; }
    $accent: #ff0000;
    """
    tokens = {(t.theme_key, t.name): t for t in css_tokens(css, "app.css")}

    assert tokens[("colors", "brand-500")].value == "#0a84ff"
    assert tokens[("borderRadius", "card")].category == "radius"
    assert tokens[("fontFamily", "display")].category == "typography"
    assert tokens[("", "--primary")].category == "color"  # the shadcn hsl triple
    assert tokens[("", "$accent")].category == "color"


def test_the_object_reader_survives_code_it_cannot_read() -> None:
    text = "module.exports = { theme: { colors: { a: '#fff', b: x(1), ...more, [k]: 2, c: ) } } }"
    started = time.monotonic()
    result = read_js_object(text, "theme")
    assert time.monotonic() - started < 1
    assert result is not None and result["colors"]["a"] == "#fff"  # type: ignore[index]


def test_vocabulary_counts_every_class_including_apply_in_stylesheets(style: StyleFacts) -> None:
    vocabulary = {u.name: u.count for u in style.class_vocabulary}

    assert vocabulary["text-primary-6"] == 4  # three pages + the nav link
    assert vocabulary["bg-primary-1"] == 2  # nav bar + `@apply` in globals.css
    assert {u.name for u in style.variants} >= {"md", "hover"}


def test_the_page_shell_is_what_most_pages_are_wrapped_in(style: StyleFacts) -> None:
    shell = style.page_shell
    assert shell is not None
    assert (shell.shell, shell.path) == ("Layout", "components/layout.jsx")
    # the bare <div> around books/[bookId] is a wrapper, not a shell; 404 is the exception
    assert (shell.pages_with_shell, shell.pages_total) == (3, 4)
    assert shell.exceptions == ["pages/404.jsx: div"]


def test_recipes_say_how_each_kind_of_element_is_styled(style: StyleFacts) -> None:
    recipes = {(r.element, r.classes): r for r in style.recipes}

    assert recipes[("h1", "py-4 text-xl font-semibold md:text-2xl")].count == 3
    container = recipes[("page-container", "w-full max-w-3xl px-4 py-2 m-auto text-primary-6")]
    assert container.count == 3  # only pages wrapped in the dominant shell count
    assert recipes[("Link", "text-primary-6 hover:underline")].example.startswith(
        "components/nav-bar.jsx:"
    )


def test_compositions_and_call_sites_show_how_controls_are_built(style: StyleFacts) -> None:
    pairs = {(c.parent, c.child) for c in style.compositions}
    assert ("Button", "a") in pairs

    sites = [s for s in style.call_sites if s.component == "Button"]
    assert sites and sites[0].component_path == "components/button.jsx"
    assert sites[0].snippet == "<Button>"
    usage = {u.element: u for u in style.element_usage}
    assert usage["button"].component == "Button" and usage["button"].raw_in_pages == 0


def test_the_ui_index_has_routes_headings_and_imports(style: StyleFacts) -> None:
    index = {e.path: e for e in style.ui_index}

    assert index["pages/books/[bookId].jsx"].route == "/books/[bookId]"
    assert index["pages/404.jsx"].route == "/404" and index["pages/index.jsx"].route == "/"
    assert index["pages/about.jsx"].headings == ["About the Bookreader"]
    assert index["pages/about.jsx"].imports == ["Layout"]
    assert index["components/layout.jsx"].kind == "layout"
    assert {s.path for s in style.ui_sources} >= {"pages/404.jsx", "components/button.jsx"}
    assert style.habits.quotes == "single" and style.habits.semicolons == "always"


def test_ui_sources_never_reach_an_agent_slice(style: StyleFacts) -> None:
    from gtaf_factory.schemas.repo_profile import ProfileAnalysis, ProfileFacts, RepoProfileContent

    content = RepoProfileContent(
        project_path="g/p",
        branch="main",
        commit_sha="a" * 40,
        facts=ProfileFacts(style=style),
        analysis=ProfileAnalysis(summary="x"),
    )
    engineer = content.slice_for("engineer")["style"]
    reviewer = content.slice_for("reviewer")["style"]
    assert "ui_sources" not in engineer and "ui_sources" not in reviewer  # type: ignore[operator]
    assert "recipes" in reviewer and "exemplars" not in reviewer  # type: ignore[operator]


@pytest.mark.parametrize(
    ("path", "route"),
    [
        ("pages/index.jsx", "/"),
        ("pages/books/[bookId]/index.jsx", "/books/[bookId]"),
        ("src/pages/about.tsx", "/about"),
        ("pages/_app.jsx", None),
        ("pages/api/hello.js", None),
        ("app/(shop)/cart/page.tsx", "/cart"),
        ("app/not-found.tsx", "/404"),
        ("components/button.jsx", None),
    ],
)
def test_routes_of_file_based_routers(path: str, route: str | None) -> None:
    assert route_of(path) == route


def test_the_jsx_scanner_unwraps_fragments_and_skips_seo_and_early_returns() -> None:
    text = """
    import Layout from './layout';
    const Page = ({ loading }) => {
      if (loading) return <Spinner />;
      return (
        <>
          <NextSeo title="x" />
          <Layout><main className="p-4"><h1>Hi</h1></main></Layout>
        </>
      );
    };
    export default Page;
    """
    assert page_shell(text) == "Layout"
    elements = scan(text)
    assert [e.tag for e in elements if e.classes] == ["main"]
    assert all(e.tag != "Spinner" or e.self_closing for e in elements)
