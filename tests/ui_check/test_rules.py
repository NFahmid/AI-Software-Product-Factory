"""The UI consistency rules on real git changes to the Bookreader-like repository.

Each test commits the base repository, measures its look (as the pinned profile would), makes a
change in the working tree and checks what ``check`` reports. Blocking rules must catch what makes
UI look foreign; advisory ones must not block; what the base already had is never the change's.
"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from gtaf_factory.agents.repo_profile.style import collect_style_facts
from gtaf_factory.factory_common.ui_check.changes import collect_changes, parse_unified_diff
from gtaf_factory.factory_common.ui_check.cli import LAUNCHER
from gtaf_factory.factory_common.ui_check.core import Violation, check
from gtaf_factory.factory_common.ui_check.vocab import build_vocab
from tests.ui_check.support import git, make_repo, write

UI_CHECK_DIR = Path(__file__).resolve().parents[2] / "gtaf_factory" / "factory_common" / "ui_check"


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    root, base = make_repo(tmp_path / "repo")
    vocab = build_vocab(collect_style_facts(root).model_dump(), base=base)
    return root, vocab


def run(repo: tuple[Path, dict[str, Any]], design: dict[str, Any] | None = None) -> list[Violation]:
    root, vocab = repo
    return check(collect_changes(root, vocab["base"]), {**vocab, "design": design})


def rules(violations: list[Violation], *, blocking: bool | None = None) -> set[str]:
    return {v.rule for v in violations if blocking is None or v.blocking is blocking}


NEW_404 = """\
import React from 'react';
import Link from 'next/link';

const Custom404 = () => {
  return (
    <div className="flex flex-col items-center justify-center w-screen h-screen gap-4">
      <div className="text-4xl font-bold">404</div>
      <div className="text-md">This page could not be found.</div>
      <Link href="/" className="text-blue-600 underline rounded-sm">Go to Home</Link>
    </div>
  );
};

export default Custom404;
"""


def test_the_outsider_404_link_is_blocked_with_fixes_from_the_project(repo) -> None:
    root, _ = repo
    write(root, {"pages/404.jsx": NEW_404})

    found = run(repo)
    by_snippet = {v.snippet: v for v in found}

    blue = by_snippet["text-blue-600"]
    assert blue.rule == "UI-01" and blue.blocking
    assert "Tailwind default the project never chose" in blue.message
    assert "text-primary-6" in blue.fix  # the colour the project uses for text
    radius = by_snippet["rounded-sm"]
    assert (
        radius.rule == "UI-01"
        and radius.blocking
        and "--radius is never declared" in radius.message
    )
    assert "rounded-full" in radius.fix and "rounded-lg" not in radius.fix  # never a broken one
    # the pre-existing classes of the page (text-4xl, text-md ...) are not the change's doing
    assert "text-4xl" not in by_snippet
    # the 404 page was an exception before: the missing shell is advisory, not blocking
    shell = next(v for v in found if v.rule == "UI-04")
    assert not shell.blocking and "Layout" in shell.fix


def test_the_missing_shell_blocks_when_the_design_says_to_build_with_it(repo) -> None:
    root, _ = repo
    write(
        root,
        {"pages/404.jsx": NEW_404.replace("text-blue-600 underline rounded-sm", "text-primary-6")},
    )
    design = {"element_specs": [{"element": "page", "build_with": "components/layout.jsx"}]}

    found = run(repo, design)

    assert {v.rule for v in found if v.blocking} == {"UI-04", "UI-08"}


PLAIN_404 = NEW_404.replace("text-blue-600 underline rounded-sm", "text-primary-6")


def _shell_spec(screen: str) -> dict[str, Any]:
    return {
        "element_specs": [
            {"screen": screen, "element": "Main content", "build_with": "components/layout.jsx"}
        ]
    }


def test_a_spec_for_the_shell_component_does_not_force_the_shell_on_an_exception_page(
    repo,
) -> None:
    # The design changes a container *inside* Layout (screen "Layout"); the 404 page, which the
    # project keeps outside Layout, is touched too. Blocking it would contradict the reviewer and
    # the repo profile ("all pages except 404 wrap content in Layout").
    root, _ = repo
    write(root, {"pages/404.jsx": PLAIN_404})

    found = run(repo, _shell_spec("Layout"))

    shell = next(v for v in found if v.rule == "UI-04")
    assert not shell.blocking, shell.as_line()
    assert "UI-04" not in rules(found, blocking=True)


@pytest.mark.parametrize("screen", ["Custom404", "404 page", "All pages"])
def test_a_spec_that_names_the_page_still_blocks_the_missing_shell(repo, screen) -> None:
    root, _ = repo
    write(root, {"pages/404.jsx": PLAIN_404})

    found = run(repo, _shell_spec(screen))

    assert "UI-04" in rules(found, blocking=True)


def test_a_native_change_passes(repo) -> None:
    root, _ = repo
    native = NEW_404.replace(
        '    <div className="flex flex-col items-center justify-center w-screen h-screen gap-4">',
        '    <Layout>\n    <div className="w-full max-w-3xl px-4 py-2 m-auto text-primary-6">',
    ).replace("    </div>\n  );", "    </div>\n    </Layout>\n  );")
    native = native.replace(
        "import Link from 'next/link';",
        "import Link from 'next/link';\nimport Layout from '@/components/layout';",
    ).replace(
        'className="text-blue-600 underline rounded-sm"',
        'className="text-primary-6 hover:underline"',
    )
    write(root, {"pages/404.jsx": native})

    found = run(repo)

    assert rules(found, blocking=True) == set(), [v.as_line() for v in found]


def test_a_new_page_without_the_shell_blocks(repo) -> None:
    root, _ = repo
    write(root, {"pages/contact.jsx": NEW_404.replace("Custom404", "Contact")})

    found = run(repo)

    shell = next(v for v in found if v.rule == "UI-04")
    assert shell.blocking and "a new page" in shell.message


def test_arbitrary_values_and_literal_colours_block_where_the_project_has_none(repo) -> None:
    root, _ = repo
    page = (
        (root / "pages/about.jsx")
        .read_text(encoding="utf-8")
        .replace(
            '<p className="text-sm">',
            '<p className="text-[#123456] p-[13px]" style={{ color: "#ff0000" }}>',
        )
    )
    write(root, {"pages/about.jsx": page})

    found = run(repo)
    blocking = {(v.rule, v.snippet[:12]) for v in found if v.blocking}

    assert ("UI-02", "text-[#12345") in blocking
    assert any(rule == "UI-03" for rule, _ in blocking)  # the literal colour in style={{...}}
    assert any(v.rule == "UI-02" and v.snippet == "p-[13px]" and not v.blocking for v in found)


def test_a_raw_button_in_a_page_blocks_where_the_project_uses_a_component(repo) -> None:
    root, _ = repo
    page = (
        (root / "pages/about.jsx")
        .read_text(encoding="utf-8")
        .replace(
            '<p className="text-sm">The life of the Prophet.</p>',
            '<p className="text-sm">The life of the Prophet.</p>\n'
            '        <button type="button">More</button>',
        )
    )
    write(root, {"pages/about.jsx": page})

    found = run(repo)

    raw = next(v for v in found if v.rule == "UI-05")
    assert raw.blocking and "Button from components/button.jsx" in raw.fix


def test_new_dependencies_stylesheets_and_duplicate_components_block(repo) -> None:
    root, _ = repo
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    package["dependencies"]["styled-components"] = "6"
    write(
        root,
        {
            "package.json": json.dumps(package, indent=2) + "\n",
            "styles/home.css": ".hero { color: #000; }\n",
            "components/primary-button.jsx": (
                "export default function PrimaryButton() { return <button />; }\n"
            ),
        },
    )

    found = run(repo)
    blocking = {(v.rule, v.path) for v in found if v.blocking}

    assert ("UI-06", "package.json") in blocking
    assert ("UI-06", "styles/home.css") in blocking
    assert ("UI-07", "components/primary-button.jsx") in blocking
    # what the design declares is allowed
    design = {
        "new_dependencies": ["styled-components"],
        "new_components": [{"name": "PrimaryButton", "justification": "x"}],
        "deviations": [{"rule": "styles/home.css", "justification": "x"}],
    }
    assert rules(run(repo, design), blocking=True) <= {"UI-03"}


def test_advisory_findings_never_block(repo) -> None:
    root, _ = repo
    page = (
        (root / "pages/about.jsx")
        .read_text(encoding="utf-8")
        .replace(
            "import Layout from '@/components/layout';", 'import Layout from "@/components/layout";'
        )
        .replace('className="text-sm"', 'className="text-sm mt-7 xl:mt-9"')
    )
    write(root, {"pages/about.jsx": page})

    found = run(repo)

    assert found and not any(v.blocking for v in found)
    assert {"UI-09"} <= rules(found)


def test_a_change_that_only_moves_existing_markup_adds_nothing(repo) -> None:
    root, _ = repo
    page = (root / "pages/about.jsx").read_text(encoding="utf-8")
    write(root, {"pages/about.jsx": page.replace("<h1 className", "<h1  className")})

    assert run(repo) == []


def test_the_unified_diff_parser_numbers_added_lines() -> None:
    diff = (
        "diff --git a/x.jsx b/x.jsx\n--- a/x.jsx\n+++ b/x.jsx\n@@ -1,0 +2,2 @@\n+one\n+two\n"
        "diff --git a/gone.js b/gone.js\n--- a/gone.js\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n"
    )
    [changed] = parse_unified_diff(diff)
    assert changed.path == "x.jsx" and changed.added == {2: "one", 3: "two"}


def test_the_checker_is_standard_library_only() -> None:
    allowed = set(sys.stdlib_module_names)
    for source in UI_CHECK_DIR.glob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # relative: inside the package
                    continue
                names = [(node.module or "").split(".")[0]]
            else:
                continue
            assert all(n in allowed or n == "__future__" for n in names), (source.name, names)


def test_the_sandbox_launcher_runs_isolated_and_stays_out_of_the_change(repo) -> None:
    root, vocab = repo
    write(root, {"pages/404.jsx": NEW_404})
    target = root / ".git" / "ai-factory"
    shutil.copytree(
        UI_CHECK_DIR, target / "lib" / "ui_check", ignore=shutil.ignore_patterns("__pycache__")
    )
    (target / "ui_check.py").write_text(LAUNCHER, encoding="utf-8")
    (target / "ui-vocab.json").write_text(json.dumps(vocab), encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-I", ".git/ai-factory/ui_check.py"],
        cwd=root,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1, result.stderr
    assert "UI-01 [BLOCKING] pages/404.jsx" in result.stdout
    assert git(root, "status", "--short") == "M pages/404.jsx"
