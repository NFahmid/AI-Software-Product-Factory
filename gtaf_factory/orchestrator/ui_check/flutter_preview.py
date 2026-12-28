"""The visual check for Flutter repositories: draw the screens a change touched and judge them.

The web check starts the project's server and screenshots pages in a browser. A Flutter app cannot
be started that way in the sandbox: its ``main()`` initialises Firebase, notifications, background
fetch and a SQLite database, none of which exist headless. What does run there is the Flutter
SDK's own test engine, which draws real widgets (the app's theme, its fonts, its layout code) into
images. So the screens are drawn by the project's **widget tests**, which already build each screen
with the providers and sample data it needs:

1. **Widgets.** The widget classes defined in the changed ``lib/**.dart`` files, narrowed to the
   ones whose code the change touched (``changed_widgets``).
2. **Scenes.** The widget tests that draw them (``select_tests``): tests the change added or
   edited, then tests that mention a changed widget or import a changed file.
3. **Render.** ``flutter test`` on those files in the repository's Flutter image with no network.
   A ``flutter_test_config.dart`` that the factory writes into ``test/`` for the run (and removes)
   makes every ``testWidgets`` save a screenshot of its final frame at a phone-sized screen, with
   the SDK and app fonts loaded, and record framework errors such as ``RenderFlex overflowed``
   (``sandbox/flutter/preview/flutter_test_config.dart``).
4. **Judge** (``judge_screens``): a scene that could not be drawn (VIS-01, blocking), an overflow
   at the phone size (VIS-03, blocking) and other framework errors (VIS-02, advisory). The caller
   then asks a vision model whether the screens show what the story asks for and look sound.

Fail open, like the web check: no widget changed, no widget test draws a changed widget, or the
tests could not run at all, and the check is recorded as skipped with the reason.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gtaf_factory import sandbox
from gtaf_factory.factory_common.ui_check.changes import ChangedFile
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.sandbox.policies import NetworkMode

PREVIEW_DIR = ".ai-factory-preview"
TEST_CONFIG = "flutter_test_config.dart"
#: Widget test files rendered per change; the rest are listed, never silently dropped.
MAX_TEST_FILES = 8
MOBILE_MAX_WIDTH = 500

_WIDGET_CLASS = re.compile(
    r"^[ \t]*(?:abstract[ \t]+)?class[ \t]+(\w+)[ \t]+extends[ \t]+\w*Widget\b", re.M
)
_TEST_NAME = re.compile(r"""testWidgets\(\s*(['"])(.+?)\1""", re.S)
_PUBSPEC_NAME = re.compile(r"^name:\s*([A-Za-z0-9_]+)", re.M)


@dataclass
class Scenes:
    """What the change touched and the widget tests that draw it."""

    widgets: dict[str, str] = field(default_factory=dict)  # class name -> lib file
    tests: list[str] = field(default_factory=list)  # repo-relative, POSIX
    left_out: list[str] = field(default_factory=list)  # relevant tests beyond the cap
    by_description: dict[str, str] = field(default_factory=dict)  # testWidgets text -> test file


@dataclass
class Rendered:
    pages: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


# ----- which widgets, which tests ----------------------------------


def changed_widgets(files: Sequence[ChangedFile]) -> dict[str, str]:
    """Widget classes the change touched: ``{class name: lib file}``.

    A class counts when an added or changed line falls inside it (its span runs to the next class);
    in a new file every widget counts, and when the change touched no widget's code (a helper, a
    constant) every widget the file defines counts, because the file's screens may still change.
    """
    found: dict[str, str] = {}
    for changed in files:
        path = changed.path
        if changed.status == "deleted" or not path.startswith("lib/") or not path.endswith(".dart"):
            continue
        text = changed.text or ""
        matches = list(_WIDGET_CLASS.finditer(text))
        if not matches:
            continue
        all_classes = [
            m.start() for m in re.finditer(r"^[ \t]*(?:abstract[ \t]+)?class\s", text, re.M)
        ]
        touched: list[str] = []
        for match in matches:
            start = match.start()
            later = [p for p in all_classes if p > start]
            end = later[0] if later else len(text)
            first_line = text.count("\n", 0, start) + 1
            last_line = text.count("\n", 0, end) + 1
            if changed.status == "added" or any(
                first_line <= n <= last_line for n in changed.added
            ):
                touched.append(match.group(1))
        for name in touched or [m.group(1) for m in matches]:
            found.setdefault(name, path)
    return found


def package_name(repo: Path) -> str | None:
    try:
        match = _PUBSPEC_NAME.search((repo / "pubspec.yaml").read_text(encoding="utf-8"))
    except OSError:
        return None
    return match.group(1) if match else None


def _read(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 400_000:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def select_tests(
    repo: Path, files: Sequence[ChangedFile], widgets: Mapping[str, str], test_dir: str
) -> Scenes:
    """The widget tests that draw the changed widgets, tests the change touched first."""
    scenes = Scenes(widgets=dict(widgets))
    package = package_name(repo)
    changed_tests = {
        f.path
        for f in files
        if f.status != "deleted"
        and f.path.startswith(f"{test_dir}/")
        and f.path.endswith("_test.dart")
    }
    imports = {
        f"package:{package}/{f.path[len('lib/') :]}"
        for f in files
        if package and f.status != "deleted" and f.path.startswith("lib/")
    }
    names = [re.compile(rf"\b{re.escape(n)}\b") for n in widgets if not n.startswith("_")]
    first: list[str] = []
    second: list[str] = []
    root = repo / test_dir
    for path in sorted(root.rglob("*_test.dart")) if root.is_dir() else []:
        rel = path.relative_to(repo).as_posix()
        text = _read(path)
        if text is None or "testWidgets(" not in text:
            continue  # nothing in it draws a screen
        for match in _TEST_NAME.finditer(text):
            scenes.by_description.setdefault(match.group(2), rel)
        if rel in changed_tests:
            first.append(rel)
        elif any(n.search(text) for n in names) or any(i in text for i in imports):
            second.append(rel)
    ordered = [*first, *second]
    scenes.tests = ordered[:MAX_TEST_FILES]
    scenes.left_out = ordered[MAX_TEST_FILES:]
    return scenes


# ----- drawing ----------------------------------


def _config_source() -> str:
    return (Path(sandbox.__file__).parent / "flutter" / "preview" / TEST_CONFIG).read_text(
        encoding="utf-8"
    )


def render(
    runner: Any,
    *,
    image: str,
    repo: Path,
    tests: Sequence[str],
    test_dir: str,
    viewports: Sequence[Sequence[int]],
    timeout_seconds: int,
    workflow_id: str,
) -> Rendered:
    """Run ``flutter test`` on ``tests`` once per viewport and gather the screenshots.

    The factory's ``flutter_test_config.dart`` is written into the test folder for the run and
    removed after it. A repository that has its own is left alone and not previewed.
    """
    config_path = repo / test_dir / TEST_CONFIG
    if config_path.exists():
        return Rendered(
            error=f"{test_dir}/{TEST_CONFIG} already exists; the preview does not replace it"
        )
    out = repo / PREVIEW_DIR / "out"
    out.mkdir(parents=True, exist_ok=True)
    result = Rendered()
    config_path.write_text(_config_source(), encoding="utf-8")
    try:
        for width, height in viewports:
            tag = f"{width}x{height}"
            target = out / tag
            target.mkdir(parents=True, exist_ok=True)
            ran = runner.run(
                SandboxSpec(
                    workflow_id=workflow_id,
                    run_id=f"preview-flutter-{tag}-{uuid.uuid4().hex[:6]}",
                    workspace_path=repo,
                    command=["flutter", "test", "--no-pub", *tests],
                    image=image,
                    env={
                        "AI_FACTORY_PREVIEW_OUT": f"/workspace/{PREVIEW_DIR}/out/{tag}",
                        "AI_FACTORY_VIEWPORT": tag,
                    },
                    timeout_seconds=timeout_seconds,
                    memory="3g",
                    network_mode=NetworkMode.NONE,
                ),
                context="validation",
            )
            manifest = target / "manifest.json"
            if not manifest.is_file():
                tail = (ran.stderr or ran.stdout or "")[-300:].strip()
                result.error = f"the widget tests produced no screenshots: {tail}"
                continue
            for record in json.loads(manifest.read_text(encoding="utf-8")).get("pages") or []:
                shot = record.get("screenshot")
                record["screenshot"] = f"{tag}/{shot}" if shot else None
                result.pages.append(record)
    finally:
        config_path.unlink(missing_ok=True)
    if result.pages:
        result.error = None
    return result


# ----- judging ----------------------------------


def _viewport_name(record: Mapping[str, Any]) -> str:
    return "mobile" if int(record["viewport"][0]) <= MOBILE_MAX_WIDTH else "desktop"


def judge_screens(
    pages: Sequence[Mapping[str, Any]], scenes: Scenes, finding: Any
) -> list[dict[str, Any]]:
    """Deterministic findings from the drawn screens. ``finding`` builds one (see ``preview``)."""
    fallback = next(iter(scenes.widgets.values()), "")
    findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for record in pages:
        route = str(record.get("route"))
        where = scenes.by_description.get(route) or fallback
        vp = f"{int(record['viewport'][0])}x{int(record['viewport'][1])}"
        errors = [str(e) for e in record.get("console_errors") or []]
        if not record.get("screenshot"):
            message = errors[0] if errors else "the test failed before the screen was drawn"
            findings.append(
                finding(
                    "VIS-01",
                    True,
                    where,
                    f"'{route}' could not be drawn at {vp}: {message}",
                    "make the widget build with the data the test gives it; the failing test "
                    "shows where",
                )
            )
            continue
        for error in errors:
            key = (route, error[:80])
            if key in seen:
                continue
            seen.add(key)
            if "overflowed" in error:
                findings.append(
                    finding(
                        "VIS-03",
                        True,
                        where,
                        f"'{route}' overflows at {vp} ({_viewport_name(record)}): {error}",
                        "wrap the overflowing child in Expanded or Flexible, let the text wrap or "
                        "ellipsize, or make the area scrollable; then check it at this width",
                    )
                )
            else:
                findings.append(
                    finding("VIS-02", False, where, f"'{route}' at {vp}: {error}", "see the error")
                )
    return findings
