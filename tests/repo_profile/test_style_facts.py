"""Deterministic style facts: what a repository's UI code and configuration show, no model.

A small Next.js + Tailwind project is written to a temporary directory (no git: the collector falls
back to walking the tree), so every number asserted here is one counted in these files.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gtaf_factory.agents.repo_profile.style import collect_style_facts, utility_family

TAILWIND = """\
module.exports = {
  theme: { extend: { colors: { primary: { 1: '#fcf4ea', 6: '#6b4f2a' }, neutral: '#ffffff' } } },
};
"""
GLOBALS_CSS = (
    "@tailwind base;\n@tailwind components;\n@tailwind utilities;\n:root { --radius: 0.5rem; }\n"
)
BUTTON = """\
import clsx from 'clsx';

const Button = ({ children, onClick = null, className }) => {
  return (
    <button
      type="button"
      onClick={onClick}
      className={clsx(
        'px-4 py-2 rounded-lg bg-primary-6 text-neutral hover:bg-primary-1 md:px-6',
        className
      )}
    >
      {children}
    </button>
  );
};

export default Button;
"""
LAYOUT = """\
import NavBar from './nav-bar';

const Layout = ({ children }) => {
  return (
    <div className="flex flex-col h-screen text-primary-6">
      <NavBar />
      <div className="flex-1 overflow-y-auto md:px-4">{children}</div>
    </div>
  );
};

export default Layout;
"""
NAV_BAR = """\
import Button from '@/components/button';

const NavBar = () => (
  <nav className="flex items-center justify-between bg-primary-1 px-4 py-2 shadow">
    <Button>Donate</Button>
  </nav>
);

export default NavBar;
"""
INDEX_PAGE = """\
import Layout from '@/components/layout';
import Button from '@/components/button';

const Home = () => {
  return (
    <Layout>
      <h1 className="py-4 text-2xl font-semibold text-primary-6">Home</h1>
      <Button>Go</Button>
    </Layout>
  );
};

export default Home;
"""
NOT_FOUND = """\
import Layout from '@/components/layout';

const Custom404 = () => {
  return (
    <Layout>
      <div className="flex items-center justify-center gap-4 text-primary-6">
        <div className="text-4xl font-bold">404</div>
        <div className="text-md">This page could not be found.</div>
      </div>
    </Layout>
  );
};

export default Custom404;
"""


def write(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def web(tmp_path: Path) -> Path:
    return write(
        tmp_path,
        {
            "package.json": json.dumps(
                {
                    "dependencies": {"next": "13", "react": "18", "clsx": "2", "left-pad": "1"},
                    "devDependencies": {"tailwindcss": "3", "eslint-plugin-x": "1"},
                }
            ),
            "tailwind.config.js": TAILWIND,
            "styles/globals.css": GLOBALS_CSS,
            ".prettierrc": json.dumps({"singleQuote": True, "printWidth": 100, "semi": True}),
            "jsconfig.json": json.dumps({"compilerOptions": {"paths": {"@/*": ["./*"]}}}),
            "components/button.jsx": BUTTON,
            "components/layout.jsx": LAYOUT,
            "components/nav-bar.jsx": NAV_BAR,
            "pages/index.jsx": INDEX_PAGE,
            "pages/404.jsx": NOT_FOUND,
            "utils/format.js": "export const f = (x) => x;\n",
            # Never read: a denied name, and code that is not part of the product.
            ".env": "NEXT_PUBLIC_API_TOKEN=do-not-leak-me-123\n",
            "node_modules/pkg/index.jsx": '<div className="mt-99 text-red-500" />',
            "components/button.test.jsx": '<div className="mt-98" />',
        },
    )


def test_tooling_and_libraries_are_read_from_the_manifest_and_config(web: Path) -> None:
    style = collect_style_facts(web)

    assert style.uses_tailwind
    assert style.ui_dependencies == [
        "next",
        "react",
        "clsx",
        "tailwindcss",
    ]  # no left-pad, no eslint
    assert "tailwind.config.js" in style.config_files and "styles/globals.css" in style.config_files
    assert any(
        s.startswith("prettier (.prettierrc):") and "singleQuote=true" in s
        for s in style.tool_settings
    )
    assert style.import_aliases == ["@/* -> ./*"]


def test_utility_usage_is_counted_by_kind_and_ignores_tests_and_vendored_code(web: Path) -> None:
    style = collect_style_facts(web)
    by_family = {f.family: {u.name: u.count for u in f.top} for f in style.class_usage}

    assert by_family["color"]["text-primary-6"] == 3
    assert by_family["color"]["bg-primary-6"] == 1 and by_family["color"]["bg-primary-1"] == 2
    assert by_family["radius"] == {"rounded-lg": 1}
    assert by_family["spacing"]["px-4"] == 3
    assert (
        by_family["typography"]["font-semibold"] == 1 and by_family["typography"]["text-2xl"] == 1
    )
    # the template-literal-free clsx() call is read like a className attribute
    assert "mt-99" not in json.dumps(by_family) and "mt-98" not in json.dumps(by_family)
    assert {u.name: u.count for u in style.breakpoints} == {"md": 2}
    assert {u.name: u.count for u in style.states} == {"hover": 1}


def test_components_report_who_imports_them_and_their_props(web: Path) -> None:
    style = collect_style_facts(web)
    by_path = {c.path: c for c in style.components}

    assert by_path["components/button.jsx"].imported_by == 2  # nav-bar (alias) and the home page
    assert by_path["components/button.jsx"].name == "Button"
    assert by_path["components/button.jsx"].props == ["children", "onClick", "className"]
    assert by_path["components/layout.jsx"].imported_by == 2  # home and 404
    assert by_path["components/nav-bar.jsx"].imported_by == 1  # relative import from layout
    assert style.components[0].imported_by >= style.components[-1].imported_by


def test_habits_are_measured_not_assumed(web: Path) -> None:
    style = collect_style_facts(web)

    assert any(line.startswith("indentation: 2 spaces") for line in style.formatting)
    assert any(line.startswith("string quotes in imports: single") for line in style.formatting)
    assert "semicolons on imports: always" in style.formatting
    # button and layout are single lowercase words; nav-bar makes the convention kebab-case
    assert any(
        line.startswith("UI component files: kebab-case in 3 of 3")
        and "e.g. components/nav-bar.jsx" in line
        for line in style.naming
    ), style.naming
    assert any("default export in 3 of 3" in line for line in style.naming)
    assert any("arrow function 3, function declaration 0" in line for line in style.naming)


def test_style_files_and_examples_are_shown_verbatim_and_pick_styled_files(web: Path) -> None:
    style = collect_style_facts(web)

    sources = {s.path: s for s in style.style_sources}
    assert "primary: { 1: '#fcf4ea', 6: '#6b4f2a' }" in sources["tailwind.config.js"].text
    assert "styles/globals.css" in sources and ".prettierrc" in sources
    paths = [e.path for e in style.exemplars]
    assert {"components/button.jsx", "components/layout.jsx"} <= set(paths)  # most imported, styled
    assert "pages/404.jsx" in paths or "pages/index.jsx" in paths  # a page, to copy the structure
    assert all(not e.truncated for e in style.exemplars)


def test_denied_and_vendored_files_are_never_read(web: Path) -> None:
    style = collect_style_facts(web)
    everything = style.model_dump_json()

    assert "do-not-leak-me-123" not in everything
    assert ".env" not in style.config_files
    assert not any("node_modules" in e.path for e in style.exemplars + style.style_sources)


def test_secrets_in_example_files_are_redacted(tmp_path: Path) -> None:
    secret = "glpat-" + "abcdefghijklmnopqrstuvwxyz"  # built, so the repo scanner finds none
    write(
        tmp_path,
        {
            "package.json": "{}",
            "components/card.jsx": (
                "const Card = ({ title }) => {\n"
                f"  const note = '{secret}';\n"
                '  return <div className="flex gap-2 p-4 rounded-lg">{title}</div>;\n'
                "};\nexport default Card;\n"
            ),
            "pages/index.jsx": "import Card from '@/components/card';\n" + "x\n" * 10,
        },
    )
    style = collect_style_facts(tmp_path)

    assert secret not in style.model_dump_json()
    assert any(e.path == "components/card.jsx" for e in style.exemplars)


def test_a_repository_without_a_ui_has_empty_ui_facts_but_keeps_tool_settings(
    tmp_path: Path,
) -> None:
    write(
        tmp_path,
        {
            "pyproject.toml": "[tool.ruff]\nline-length = 100\n",
            "src/app.py": (
                "def run():\n    return 1\n\n\nclass A:\n    def go(self):\n        return 2\n"
            ),
        },
    )
    style = collect_style_facts(tmp_path)

    assert style.ui_files_scanned == 0 and style.class_usage == [] and style.components == []
    assert style.exemplars == [] and not style.uses_tailwind
    assert "ruff (pyproject.toml): line-length=100" in style.tool_settings
    assert any(line.startswith("indentation: 4 spaces") for line in style.formatting)
    assert not style.empty


def test_an_empty_repository_has_empty_style_facts(tmp_path: Path) -> None:
    assert collect_style_facts(tmp_path).empty


@pytest.mark.parametrize(
    ("utility", "family"),
    [
        ("text-primary-6", "color"),
        ("bg-neutral", "color"),
        ("border-primary-6", "color"),
        ("ring-primary-6", "color"),
        ("text-sm", "typography"),
        ("text-xl", "typography"),
        ("text-3xl", "typography"),
        ("font-semibold", "typography"),
        ("text-center", "typography"),
        ("px-4", "spacing"),
        ("-mt-2", "spacing"),
        ("gap-x-4", "spacing"),
        ("w-full", "sizing"),
        ("max-w-5xl", "sizing"),
        ("rounded-lg", "radius"),
        ("shadow-md", "shadow"),
        ("border-b-2", "border"),
        ("flex", "layout"),
        ("items-center", "layout"),
        ("transition-all", "motion"),
        ("duration-200", "motion"),
        ("markdown", "other"),
    ],
)
def test_utility_classes_are_sorted_into_kinds(utility: str, family: str) -> None:
    assert utility_family(utility) == family
