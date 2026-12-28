"""A Flutter repository is understood, not refused: its language, its checks, its symbols."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from gtaf_factory.agents.repo_profile.code_map import _accept, _kind
from gtaf_factory.agents.repo_profile.facts import SANDBOX_LANGUAGES, collect_facts, dart_commands
from gtaf_factory.orchestrator.validation_configs.service import draft_yaml
from gtaf_factory.schemas.repo_profile import CommandHint
from gtaf_factory.validation_engine import parse_validation_config

PUBSPEC = """\
name: bookreader
description: demo
environment:
  sdk: '>=3.7.0 <4.0.0'
dependencies:
  flutter:
    sdk: flutter
  provider: ^6.1.5
dev_dependencies:
  flutter_test:
    sdk: flutter
"""

MODEL = """\
import 'dart:convert';

class Event {
  final int id;
  Event(this.id);
}

abstract class Repo<T> {
  Future<T> load(int id);
}

class HomeState extends State<Home> with ChangeNotifier {}

enum Era { makkan, madinan }
mixin Reader on Object {}
extension Names on String {}
"""

CI = """\
build-apk:
  script:
    - flutter build apk
test:
  script:
    - flutter test
    - flutter analyze
"""


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture()
def flutter_repo(tmp_path: Path) -> Path:
    return write(
        tmp_path,
        {
            "pubspec.yaml": PUBSPEC,
            "pubspec.lock": "# lock\n",
            "lib/main.dart": "void main() {}\nclass RootApp extends StatefulWidget {}\n",
            "lib/model/Event.dart": MODEL,
            "test/widget_test.dart": "void main() {}\n",
        },
    )


def test_dart_is_a_language_the_factory_can_build_and_test() -> None:
    assert "Dart" in SANDBOX_LANGUAGES


def test_a_flutter_repository_is_detected_and_not_unsupported(flutter_repo: Path) -> None:
    facts = collect_facts(flutter_repo).facts

    assert facts.languages == ["Dart"]
    assert facts.unsupported_languages == []
    assert "pubspec.yaml" in facts.marker_files


def test_its_conventional_checks_block_on_errors_only(flutter_repo: Path) -> None:
    commands = dart_commands(flutter_repo)

    assert commands == [
        ("lint", "flutter analyze --no-fatal-infos --no-fatal-warnings"),
        ("test", "flutter test"),
    ]


def test_a_dart_package_without_flutter_gets_the_dart_tools(tmp_path: Path) -> None:
    write(
        tmp_path,
        {"pubspec.yaml": "name: lib\ndependencies:\n  path: ^1.9.0\n", "test/a_test.dart": ""},
    )

    assert dart_commands(tmp_path) == [
        ("lint", "dart analyze --no-fatal-infos --no-fatal-warnings"),
        ("test", "dart test"),
    ]


def test_no_test_folder_means_no_test_check(tmp_path: Path) -> None:
    write(tmp_path, {"pubspec.yaml": PUBSPEC})

    assert [kind for kind, _ in dart_commands(tmp_path)] == ["lint"]


def test_a_broken_pubspec_gives_no_commands(tmp_path: Path) -> None:
    write(tmp_path, {"pubspec.yaml": "name: [unclosed"})

    assert dart_commands(tmp_path) == []


def test_dart_symbols_are_outlined(flutter_repo: Path) -> None:
    outline = {e.path: e.symbols for e in collect_facts(flutter_repo).facts.source_outline}

    symbols = outline["lib/model/Event.dart"]
    assert "Event" in symbols and "Era" in symbols and "Reader on Object" in symbols
    assert any(s.startswith("HomeState extends State<Home> with ChangeNotifier") for s in symbols)
    assert outline["lib/main.dart"][0].startswith("RootApp extends StatefulWidget")


@pytest.mark.parametrize(
    ("command", "accepted"),
    [
        ("flutter test", True),
        ("flutter analyze", True),
        ("dart analyze lib", True),
        ("flutter build apk", False),  # needs the Android SDK
        ("flutter run -d chrome", False),  # needs a device
        ("flutter pub get", False),  # the install step's job
        ("dart pub get", False),
        ("flutter clean", False),
    ],
)
def test_which_flutter_commands_become_checks(command: str, accepted: bool) -> None:
    assert _accept(command) is accepted


def test_analysis_is_a_lint_check_not_a_test() -> None:
    assert _kind("flutter analyze") == "lint"
    assert _kind("dart analyze") == "lint"
    assert _kind("flutter test") == "test"


def test_the_ci_file_gives_the_checks_and_leaves_the_build_out(flutter_repo: Path) -> None:
    write(flutter_repo, {".gitlab-ci.yml": CI})

    found = [h.command for h in collect_facts(flutter_repo).facts.validation_commands]

    assert found == ["flutter test", "flutter analyze"]


# ----- the drafted check list -------------------------------------------------------------------


def hints() -> list[CommandHint]:
    return [
        CommandHint(kind="lint", command="flutter analyze --no-fatal-infos", source="pubspec.yaml"),
        CommandHint(kind="test", command="flutter test", source="pubspec.yaml"),
    ]


def test_the_draft_starts_with_the_install_names_the_image_and_reads_packages_offline() -> None:
    text = draft_yaml("g/flutter-app", hints(), lockfile=True)

    assert text is not None
    document = yaml.safe_load(text)
    assert document["image"] == "ai-factory-flutter:0.2.0"
    install, analyze, test = document["checks"]
    assert install["name"] == "install" and install["network"] == "proxy"
    assert install["command"] == "flutter pub get --enforce-lockfile"
    assert analyze["command"] == "flutter analyze --no-pub --no-fatal-infos"
    assert test["command"] == "flutter test --no-pub" and test["required"] is True
    parse_validation_config(text)  # and it is a valid config


def test_without_a_lock_file_the_install_does_not_enforce_one() -> None:
    document = yaml.safe_load(draft_yaml("g/p", hints(), lockfile=False) or "")

    assert document["checks"][0]["command"] == "flutter pub get"


def test_a_repository_of_another_stack_gets_no_image_and_no_install() -> None:
    text = draft_yaml("g/p", [CommandHint(kind="test", command="pytest -q", source="x")])

    document = yaml.safe_load(text or "")
    assert "image" not in document
    assert [c["name"] for c in document["checks"]] == ["test"]
    assert all(c.get("network", "none") == "none" for c in document["checks"])


def test_a_flutter_repository_with_nothing_else_to_check_gets_no_draft() -> None:
    assert draft_yaml("g/p", [CommandHint(kind="run", command="flutter run", source="x")]) is None


BOOKREADER_LIKE_MODEL = """\
import 'dart:convert';

class Event {
  int id;
  String title;
  int? year;
  late List<String> tags = [];
  static const String table = 'event';

  Event({required this.id, required this.title, this.year});

  String label() {
    final local = title;
    return local;
  }
}
"""


def test_dart_fields_are_outlined_with_their_types(tmp_path: Path) -> None:
    """The outline used to keep only class names, so the profile never saw ``Event.year: int?``
    (audit of six Flutter merge requests, where a design invented a String "year")."""
    root = write(tmp_path, {"pubspec.yaml": PUBSPEC, "lib/model/Event.dart": BOOKREADER_LIKE_MODEL})
    outline = {e.path: e.symbols for e in collect_facts(root).facts.source_outline}
    symbols = outline["lib/model/Event.dart"]
    assert symbols[0] == "Event"
    assert {
        "Event.id: int",
        "Event.title: String",
        "Event.year: int?",
        "Event.tags: List<String>",
        "Event.table: String",
    } <= set(symbols)
    assert not any("local" in s or "label" in s for s in symbols)
