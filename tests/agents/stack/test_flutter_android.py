"""A Flutter app's ``android/`` folder is built by Flutter: no bare Gradle checks are drafted.

Bookreader (Flutter + ``android/``) was given ``gradle dependencies``, ``lintDebug``, ``test`` and
``assembleDebug`` in ``android/``. They run bare ``gradle`` (no wrapper is committed) in a project
that applies the Flutter Gradle plugin, so none of them could ever pass.
"""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.agents.stack import detect_stack
from tests.agents.stack.test_detect import by_path, write

FLUTTER = {
    "pubspec.yaml": (
        "name: app\ndependencies:\n  flutter:\n    sdk: flutter\n"
        "environment:\n  sdk: '>=3.7.0 <4.0.0'\n"
    ),
    "test/a_test.dart": "void main() {}\n",
    "android/settings.gradle": "include ':app'\n",
    "android/build.gradle": "buildscript {}\n",
    "android/app/build.gradle": (
        "plugins { id 'com.android.application'\n id 'dev.flutter.flutter-gradle-plugin' }\n"
        "android { compileSdk 36\n flavorDimensions 'f'\n productFlavors { dev {} } }\n"
    ),
}
COMMANDS = ("install_command", "lint_command", "test_command", "typecheck_command")


def test_the_flutter_android_folder_drafts_no_gradle_commands(tmp_path: Path) -> None:
    manifest = detect_stack(write(tmp_path, FLUTTER))
    components = by_path(manifest)

    android = components["android"]
    assert [getattr(android, name) for name in COMMANDS] == [None] * 4
    assert any("built by Flutter" in w for w in manifest.warnings)


def test_its_toolchain_and_android_sdk_need_are_kept(tmp_path: Path) -> None:
    manifest = detect_stack(write(tmp_path, FLUTTER))

    assert manifest.toolchains == ["dart-flutter", "java-gradle"]
    assert by_path(manifest)["android"].needs_device_sdk is True


def test_the_flutter_checks_are_untouched(tmp_path: Path) -> None:
    flutter = by_path(detect_stack(write(tmp_path, FLUTTER)))["."]

    assert flutter.install_command == "flutter pub get"
    assert flutter.lint_command and flutter.lint_command.startswith("flutter analyze")
    assert flutter.test_command == "flutter test"


def test_jvm_unit_tests_in_the_android_folder_keep_their_checks(tmp_path: Path) -> None:
    files = {**FLUTTER, "android/app/src/test/kotlin/FooTest.kt": "class FooTest\n"}
    android = by_path(detect_stack(write(tmp_path, files)))["android"]

    assert android.test_command and "test" in android.test_command


def test_a_native_android_project_is_not_affected(tmp_path: Path) -> None:
    files = {
        "settings.gradle": "include ':app'\n",
        "build.gradle": "buildscript {}\n",
        "app/build.gradle": "plugins { id 'com.android.application' }\nandroid { compileSdk 35 }\n",
    }
    manifest = detect_stack(write(tmp_path, files))
    gradle = [c for c in manifest.components if c.toolchain == "java-gradle"]

    assert gradle and gradle[0].test_command
    assert not any("built by Flutter" in w for w in manifest.warnings)
