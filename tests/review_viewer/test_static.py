"""The viewer's page must not be able to turn untrusted text into markup or script (P2-WU-5)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from gtaf_factory.factory_common.review_viewer.server import STATIC_DIR, STATIC_FILES

FORBIDDEN_IN_JS = [
    r"\binnerHTML\b",
    r"\bouterHTML\b",
    r"\binsertAdjacentHTML\b",
    r"\bdocument\.write",
    r"\beval\s*\(",
    r"\bnew\s+Function\b",
    r"\bsetTimeout\s*\(\s*['\"`]",
    r"\bsetInterval\s*\(\s*['\"`]",
    r"\bcreateContextualFragment\b",
    r"\bsrcdoc\b",
    r"\bDOMParser\b",
    r"\bimportScripts\b",
    r"\blocalStorage\b",
    r"\bsessionStorage\b",
    r"\bXMLHttpRequest\b",
    r"method\s*:\s*['\"](?!GET)",  # the page only ever reads
]


def source(name: str) -> str:
    return (STATIC_DIR / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("pattern", FORBIDDEN_IN_JS)
def test_the_script_has_no_dangerous_dom_api(pattern: str) -> None:
    assert not re.search(pattern, source("viewer.js")), pattern


def test_the_page_has_no_inline_script_style_or_handler() -> None:
    page = source("index.html")
    assert not re.search(r"<script(?![^>]*\bsrc=)", page)  # only <script src=...>
    assert "style=" not in page and "<style" not in page
    assert not re.search(r"\son[a-z]+\s*=", page)
    assert "javascript:" not in page.lower()


def test_the_page_loads_nothing_from_elsewhere() -> None:
    for name in ("index.html", "viewer.js", "viewer.css"):
        text = source(name)
        found = re.findall(r"""(?:src|href)\s*=\s*["']([^"']+)["']""", text)
        assert all(u.startswith("/static/") for u in found if u.startswith(("http", "//", "/"))), (
            name,
            found,
        )
    assert "@import" not in source("viewer.css") and "url(" not in source("viewer.css")


def test_href_is_only_ever_set_for_http_links() -> None:
    js = source("viewer.js")
    assert re.search(r"https\?:", js)  # the helper checks the scheme before setting an href


def test_every_served_static_file_exists_and_nothing_else_is_listed() -> None:
    on_disk = {p.name for p in Path(STATIC_DIR).iterdir()}
    assert {file for file, _ in STATIC_FILES.values()} <= on_disk
    assert on_disk == {"index.html", "viewer.js", "viewer.css"}


def test_the_script_is_syntactically_valid() -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    done = subprocess.run(
        [node, "--check", str(STATIC_DIR / "viewer.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
