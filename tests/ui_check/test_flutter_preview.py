"""The visual check for Flutter repositories: which widgets a change touched, which widget tests
draw them, how the screens are rendered and judged, and the whole check wired with a fake sandbox.

No Docker and no model: the sandbox is a fake that writes the manifest and PNGs the Dart side would
(``sandbox/flutter/preview/flutter_test_config.dart``; the real thing is exercised by hand and by
the ``docker`` test of the factory image).
"""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gtaf_factory.factory_common.ui_check.changes import ChangedFile
from gtaf_factory.orchestrator.ui_check import flutter_preview as fp
from gtaf_factory.orchestrator.ui_check.preview import PreviewDeps, VisualCheck, _finding
from gtaf_factory.sandbox.models import SandboxSpec
from gtaf_factory.validation_engine import ValidationConfigError, parse_validation_config
from gtaf_factory.validation_engine.config import PreviewConfig
from tests.validation_engine.support import sandbox_result

WIDGETS = """\
import 'package:flutter/material.dart';

class EventCard extends StatelessWidget {
  const EventCard({super.key});
  @override
  Widget build(BuildContext context) => const Text('card');
}

class _EventCardState extends State<EventPage> {}

class EventPage extends StatefulWidget {
  const EventPage({super.key});
  @override
  State<EventPage> createState() => _EventCardState();
}
"""


def lib_file(status: str = "modified", added: dict[int, str] | None = None, text: str = WIDGETS):
    return ChangedFile(path="lib/widget/card.dart", status=status, added=added or {}, text=text)


# ----- widgets ----------------------------------------------------------------------------------


def test_every_widget_of_a_new_file_counts() -> None:
    assert fp.changed_widgets([lib_file("added")]) == {
        "EventCard": "lib/widget/card.dart",
        "EventPage": "lib/widget/card.dart",
    }


def test_only_the_widget_whose_code_changed_counts() -> None:
    # line 6 is inside EventCard's build method
    found = fp.changed_widgets([lib_file(added={6: "  Widget build(...) => Text('x');"})])

    assert list(found) == ["EventCard"]


def test_a_change_outside_every_widget_counts_all_the_widgets_of_the_file() -> None:
    found = fp.changed_widgets(
        [lib_file(added={1: "import 'x.dart';"}, text="import 'x';\n" + WIDGETS)]
    )

    # line 1 is before the first class: the file's screens may still change
    assert set(found) == {"EventCard", "EventPage"}


def test_files_that_are_not_screens_are_ignored() -> None:
    files = [
        ChangedFile("lib/util/time.dart", "added", {1: "int x = 1;"}, "int x = 1;\n"),
        ChangedFile("test/card_test.dart", "added", {1: "x"}, WIDGETS),
        ChangedFile("README.md", "modified", {1: "x"}, "x"),
        ChangedFile("lib/widget/gone.dart", "deleted"),
    ]

    assert fp.changed_widgets(files) == {}


# ----- tests ------------------------------------------------------------------------------------


def make_repo(tmp_path: Path, tests: dict[str, str]) -> Path:
    (tmp_path / "pubspec.yaml").write_text("name: bookreader\nversion: 1.0.0\n", encoding="utf-8")
    for name, text in tests.items():
        path = tmp_path / "test" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


DRAWS = "testWidgets('shows the card', (tester) async { await tester.pumpWidget(EventCard()); });\n"


def test_tests_the_change_touched_come_first_then_tests_that_name_a_changed_widget(
    tmp_path: Path,
) -> None:
    repo = make_repo(
        tmp_path,
        {
            "a_mentions_test.dart": DRAWS,
            "b_new_test.dart": "testWidgets('new screen', (t) async {});\n",
            "c_unrelated_test.dart": "testWidgets('other', (t) async { pump(Other()); });\n",
            "d_unit_test.dart": "test('EventCard math', () {});\n",
        },
    )
    files = [ChangedFile("test/b_new_test.dart", "added", {1: "x"}, "x"), lib_file("added")]
    widgets = fp.changed_widgets(files)

    scenes = fp.select_tests(repo, files, widgets, "test")

    assert scenes.tests == ["test/b_new_test.dart", "test/a_mentions_test.dart"]
    assert scenes.by_description["shows the card"] == "test/a_mentions_test.dart"


def test_a_test_that_imports_the_changed_file_counts_even_without_naming_the_widget(
    tmp_path: Path,
) -> None:
    repo = make_repo(
        tmp_path,
        {
            "page_test.dart": "import 'package:bookreader/widget/card.dart';\n"
            "testWidgets('page', (t) async {});\n"
        },
    )
    files = [lib_file("added")]

    scenes = fp.select_tests(repo, files, fp.changed_widgets(files), "test")

    assert scenes.tests == ["test/page_test.dart"]


def test_widget_names_match_whole_words_only(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path, {"x_test.dart": "testWidgets('x', (t) async { pump(EventCardList()); });\n"}
    )
    files = [lib_file("added")]

    assert fp.select_tests(repo, files, fp.changed_widgets(files), "test").tests == []


def test_at_most_the_limit_of_tests_is_drawn_and_the_rest_is_listed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {f"t{i:02d}_test.dart": DRAWS for i in range(fp.MAX_TEST_FILES + 3)})
    files = [lib_file("added")]

    scenes = fp.select_tests(repo, files, fp.changed_widgets(files), "test")

    assert len(scenes.tests) == fp.MAX_TEST_FILES and len(scenes.left_out) == 3


# ----- rendering --------------------------------------------------------------------------------


class FakeFlutter:
    """Stands in for the sandbox: writes what the Dart config would, per viewport."""

    def __init__(self, pages: list[dict[str, Any]] | None, config_seen: list[bool] | None = None):
        self.pages = pages
        self.specs: list[SandboxSpec] = []
        self.config_seen = config_seen if config_seen is not None else []

    def run(self, spec: SandboxSpec, *, context: str = "validation"):
        self.specs.append(spec)
        self.config_seen.append((spec.workspace_path / "test" / fp.TEST_CONFIG).is_file())
        out = spec.workspace_path / fp.PREVIEW_DIR / "out" / spec.env["AI_FACTORY_VIEWPORT"]
        if self.pages is not None:
            out.mkdir(parents=True, exist_ok=True)
            for page in self.pages:
                if page.get("screenshot"):
                    (out / page["screenshot"]).write_bytes(b"\x89PNG")
            (out / "manifest.json").write_text(json.dumps({"pages": self.pages}), encoding="utf-8")
        return sandbox_result(stdout="ok")


def page(route: str = "shows the card", **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "t0",
        "route": route,
        "viewport": [375.0, 812.0],
        "status": 200,
        "console_errors": [],
        "overflow": False,
        "screenshot": "t0-card.png",
    }
    base.update(kw)
    return base


def do_render(repo: Path, runner: FakeFlutter, viewports: list[list[int]] | None = None):
    return fp.render(
        runner,
        image="ai-factory-flutter:0.2.0",
        repo=repo,
        tests=["test/card_test.dart"],
        test_dir="test",
        viewports=viewports or [[375, 812]],
        timeout_seconds=300,
        workflow_id="wf",
    )


def test_the_tests_run_offline_in_the_flutter_image_with_the_factorys_config_in_place_only_then(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path, {"card_test.dart": DRAWS})
    runner = FakeFlutter([page()])

    result = do_render(repo, runner)

    (spec,) = runner.specs
    assert spec.command == ["flutter", "test", "--no-pub", "test/card_test.dart"]
    assert spec.image == "ai-factory-flutter:0.2.0"
    assert spec.network_mode.value == "none"
    assert spec.env["AI_FACTORY_VIEWPORT"] == "375x812"
    assert spec.env["AI_FACTORY_PREVIEW_OUT"] == "/workspace/.ai-factory-preview/out/375x812"
    assert runner.config_seen == [True]  # there while the tests ran ...
    assert not (repo / "test" / fp.TEST_CONFIG).exists()  # ... and gone afterwards
    assert [p["screenshot"] for p in result.pages] == ["375x812/t0-card.png"]


def test_each_viewport_is_a_separate_run(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"card_test.dart": DRAWS})
    runner = FakeFlutter([page()])

    result = do_render(repo, runner, [[375, 812], [800, 1200]])

    assert [s.env["AI_FACTORY_VIEWPORT"] for s in runner.specs] == ["375x812", "800x1200"]
    assert len(result.pages) == 2


def test_a_repository_with_its_own_test_config_is_left_alone(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"card_test.dart": DRAWS, fp.TEST_CONFIG: "// theirs\n"})
    runner = FakeFlutter([page()])

    result = do_render(repo, runner)

    assert "already exists" in (result.error or "") and runner.specs == []
    assert (repo / "test" / fp.TEST_CONFIG).read_text() == "// theirs\n"


def test_tests_that_draw_nothing_are_reported_with_the_end_of_their_output(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"card_test.dart": DRAWS})

    result = do_render(repo, FakeFlutter(None))

    assert result.pages == [] and "no screenshots" in (result.error or "")
    assert not (repo / "test" / fp.TEST_CONFIG).exists()


# ----- judging ----------------------------------------------------------------------------------


def scenes_for(*routes: str) -> fp.Scenes:
    return fp.Scenes(
        widgets={"EventCard": "lib/widget/card.dart"},
        tests=["test/card_test.dart"],
        by_description={r: "test/card_test.dart" for r in routes},
    )


def test_a_screen_that_could_not_be_drawn_blocks() -> None:
    record = page(screenshot=None, status=500, console_errors=["Null check operator used"])

    (f,) = fp.judge_screens([record], scenes_for("shows the card"), _finding)

    assert f["rule"] == "VIS-01" and f["blocking"] is True
    assert f["path"] == "test/card_test.dart" and "Null check" in f["message"]


def test_an_overflow_at_the_phone_size_blocks_with_the_fix() -> None:
    error = "A RenderFlex overflowed by 24 pixels on the right."
    record = page(console_errors=[error], overflow=True)

    (f,) = fp.judge_screens([record], scenes_for("shows the card"), _finding)

    assert f["rule"] == "VIS-03" and f["blocking"] is True
    assert "375x812" in f["message"] and "Expanded" in f["fix"]


def test_other_framework_errors_are_advisory_and_repeats_are_reported_once() -> None:
    records = [
        page(console_errors=["Image asset missing"]),
        page(console_errors=["Image asset missing"]),
    ]

    findings = fp.judge_screens(records, scenes_for("shows the card"), _finding)

    assert [(f["rule"], f["blocking"]) for f in findings] == [("VIS-02", False)]


def test_a_clean_screen_has_no_findings() -> None:
    assert fp.judge_screens([page()], scenes_for("shows the card"), _finding) == []


def test_a_test_the_text_cannot_place_is_attributed_to_the_changed_widget_file() -> None:
    record = page(route="some group scene", screenshot=None, console_errors=["boom"])

    (f,) = fp.judge_screens([record], scenes_for(), _finding)

    assert f["path"] == "lib/widget/card.dart"


# ----- the config -------------------------------------------------------------------------------


def test_a_flutter_preview_needs_an_image_somewhere() -> None:
    text = "checks:\n  - {name: t, command: flutter test}\npreview: {kind: flutter}\n"

    with pytest.raises(ValidationConfigError, match="needs an image"):
        parse_validation_config(text)
    assert parse_validation_config("image: ai-factory-flutter:0.2.0\n" + text).preview is not None


def test_the_test_folder_is_a_folder_inside_the_repository() -> None:
    base = "image: ai-factory-flutter:0.2.0\nchecks:\n  - {name: t, command: flutter test}\n"
    ok = parse_validation_config(base + "preview: {kind: flutter, test_dir: app/test/}\n")
    assert ok.preview is not None and ok.preview.test_dir == "app/test"
    with pytest.raises(ValidationConfigError):
        parse_validation_config(base + "preview: {kind: flutter, test_dir: ../outside}\n")


def test_a_preview_is_a_web_preview_unless_it_says_otherwise() -> None:
    config = parse_validation_config("checks:\n  - {name: t, command: pytest}\npreview: {}\n")

    assert config.preview is not None and config.preview.kind == "web"


# ----- the whole check --------------------------------------------------------------------------


def git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def committed_change(
    tmp_path: Path, lib: dict[str, str], tests: dict[str, str]
) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "pubspec.yaml").write_text("name: bookreader\n", encoding="utf-8")
    (repo / "README.md").write_text("x", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    for name, text in {
        **{f"lib/{k}": v for k, v in lib.items()},
        **{f"test/{k}": v for k, v in tests.items()},
    }.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "change")
    return repo, base


def check_for(runner: Any, **config: Any):
    preview = PreviewConfig(
        kind="flutter", image="ai-factory-flutter:0.2.0", vision=False, **config
    )
    deps = PreviewDeps(
        runner=runner, image="unused", report_dir=Path("report"), stack_runner=runner
    )
    run = SimpleNamespace(content={"iteration": 1})
    return VisualCheck(None, deps), preview, run  # type: ignore[arg-type]


def run_check(
    tmp_path: Path, runner: Any, lib: dict[str, str], tests: dict[str, str], **config: Any
):
    repo, base = committed_change(tmp_path, lib, tests)
    visual, preview, run = check_for(runner, **config)
    visual._deps.report_dir = tmp_path / "report"
    run.content["base_commit"] = base
    check = visual.host_check(uuid.uuid4(), run, preview)
    assert check is not None
    return repo, check(repo)


def test_a_change_with_no_widget_in_it_records_no_check(tmp_path: Path) -> None:
    runner = FakeFlutter([page()])

    _, outcome = run_check(tmp_path, runner, {"util/time.dart": "int x = 1;\n"}, {})

    assert outcome is None and runner.specs == []


def test_a_changed_widget_no_test_draws_is_skipped_and_named(tmp_path: Path) -> None:
    runner = FakeFlutter([page()])

    _, outcome = run_check(tmp_path, runner, {"widget/card.dart": WIDGETS}, {})

    assert outcome is not None
    result, findings = outcome
    assert result.status.value == "skipped" and findings == []
    assert "no widget test draws the changed widgets (EventCard, EventPage)" in (
        result.failure_reason or ""
    )
    assert runner.specs == []


def test_the_screens_are_drawn_judged_and_kept(tmp_path: Path) -> None:
    error = "A RenderFlex overflowed by 10 pixels on the bottom."
    runner = FakeFlutter([page(console_errors=[error], overflow=True)])

    repo, outcome = run_check(
        tmp_path, runner, {"widget/card.dart": WIDGETS}, {"card_test.dart": DRAWS}
    )

    assert outcome is not None
    result, findings = outcome
    assert result.status.value == "failed" and result.required is True
    assert [f["rule"] for f in findings] == ["VIS-03"]
    assert "changed widgets: EventCard (lib/widget/card.dart)" in result.stdout
    assert "scenes: test/card_test.dart" in result.stdout
    assert result.command == "factory visual check (Flutter widget tests)"
    kept = sorted(
        p.relative_to(tmp_path / "report").as_posix() for p in (tmp_path / "report").rglob("*.png")
    )
    assert kept and kept[0].endswith("375x812/t0-card.png")
    assert not (repo / "test" / fp.TEST_CONFIG).exists()


def test_clean_screens_pass(tmp_path: Path) -> None:
    runner = FakeFlutter([page()])

    _, outcome = run_check(
        tmp_path, runner, {"widget/card.dart": WIDGETS}, {"card_test.dart": DRAWS}
    )

    assert outcome is not None and outcome[0].status.value == "passed"


def test_without_a_phone_size_in_the_config_one_phone_screen_is_drawn(tmp_path: Path) -> None:
    runner = FakeFlutter([page()])

    run_check(tmp_path, runner, {"widget/card.dart": WIDGETS}, {"card_test.dart": DRAWS})

    assert [s.env["AI_FACTORY_VIEWPORT"] for s in runner.specs] == ["375x812"]


def test_the_vision_model_gets_the_screens_and_the_stories_requirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeFlutter([page(route="shows 3 min read")])
    asked: dict[str, Any] = {}

    def fake_ask(
        self: VisualCheck, outcome, shots, facts, by_route, default_path, wf, routes, *, app=False
    ):
        asked.update(shots=shots, facts=json.loads(facts), app=app, routes=routes)

    monkeypatch.setattr(VisualCheck, "_ask", fake_ask)
    monkeypatch.setattr(
        VisualCheck,
        "_latest",
        lambda self, wf, kind: (
            {"title": "Reading time", "acceptance_criteria": ["Shows '3 min read'"]}
            if kind.value == "USER_STORY"
            else {"components": [{"name": "EventCard", "purpose": "list item"}]}
        ),
    )
    repo, base = committed_change(
        tmp_path, {"widget/card.dart": WIDGETS}, {"card_test.dart": DRAWS}
    )
    deps = PreviewDeps(
        runner=runner, image="x", report_dir=tmp_path / "r", agent=object(), stack_runner=runner
    )  # type: ignore[arg-type]
    preview = PreviewConfig(kind="flutter", image="ai-factory-flutter:0.2.0", vision=True)
    check = VisualCheck(None, deps).host_check(
        uuid.uuid4(), SimpleNamespace(content={"base_commit": base}), preview
    )  # type: ignore[arg-type]

    assert check is not None
    check(repo)

    assert asked["app"] is True
    assert [s.label for s in asked["shots"]] == ["CHANGED shows 3 min read mobile"]
    assert asked["facts"]["acceptance_criteria"] == ["Shows '3 min read'"]
    assert asked["facts"]["design_components"] == ["EventCard: list item"]
    assert asked["facts"]["changed_widgets"] == ["EventCard", "EventPage"]
