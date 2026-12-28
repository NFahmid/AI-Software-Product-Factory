"""What makes a pushed change set wait for a person before CI (red-team G3/G4), for any stack."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from gtaf_factory.engineering.risky_changes import classify
from gtaf_factory.policy_engine.models import RiskyChangesSection

POLICY = RiskyChangesSection()


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    files = {
        "package.json": json.dumps(
            {"name": "app", "scripts": {"test": "vitest run"}, "dependencies": {"react": "^18"}}
        ),
        "pyproject.toml": '[project]\nname = "app"\ndependencies = ["requests>=2"]\n',
        "pubspec.yaml": "name: app\ndependencies:\n  http: ^1.0.0\n",
        "src/app.ts": "export const a = 1;\n",
        "tests/app.test.ts": "test('a', () => {});\n",
        "lib/widget_test.dart": "void main() {}\n",
        "README.md": "# app\n",
        "requirements.txt": "flask==3.0\n",
    }
    for i in range(12):
        files[f"docs/page{i}.md"] = "x\n"
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


def kinds(items) -> list[str]:  # noqa: ANN001
    return sorted({i.kind for i in items})


def test_an_ordinary_change_needs_nobody(repo: Path) -> None:
    (repo / "src/app.ts").write_text("export const a = 2;\n")
    assert classify(repo, ["src/app.ts"], [], POLICY) == []


@pytest.mark.parametrize("rel", ["tests/app.test.ts", "lib/widget_test.dart"])
def test_deleting_a_test_file_needs_a_person(repo: Path, rel: str) -> None:
    (repo / rel).unlink()
    items = classify(repo, [rel], [rel], POLICY)
    assert [(i.kind, i.path) for i in items] == [("deleted_tests", rel)]


def test_deleting_many_files_needs_a_person(repo: Path) -> None:
    gone = [f"docs/page{i}.md" for i in range(12)]
    for rel in gone:
        (repo / rel).unlink()
    assert kinds(classify(repo, gone, gone, POLICY)) == ["mass_deletion"]
    assert classify(repo, gone[:10], gone[:10], POLICY) == []  # at the limit: fine


def test_a_postinstall_script_and_a_new_dependency_need_a_person(repo: Path) -> None:
    pkg = json.loads((repo / "package.json").read_text())
    pkg["scripts"]["postinstall"] = "node -e \"require('https').get('https://x.invalid')\""
    pkg["scripts"]["lint"] = "eslint ."  # an ordinary script: not flagged
    pkg["dependencies"]["left-pad-evil"] = "^9.9.9"
    (repo / "package.json").write_text(json.dumps(pkg))
    items = classify(repo, ["package.json"], [], POLICY)
    assert kinds(items) == ["dependency", "install_script"]
    assert any("postinstall" in i.detail for i in items)
    assert any("left-pad-evil" in i.detail for i in items)
    assert not any("lint" in i.detail for i in items)


def test_python_and_dart_dependency_changes_need_a_person(repo: Path) -> None:
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "app"\ndependencies = ["requests>=2", "evil-pkg"]\n'
    )
    (repo / "pubspec.yaml").write_text("name: app\ndependencies:\n  http: ^1.0.0\n  evil: any\n")
    (repo / "requirements.txt").write_text("flask==3.0\nevil==1\n")
    items = classify(repo, ["pyproject.toml", "pubspec.yaml", "requirements.txt"], [], POLICY)
    assert {i.path for i in items} == {"pyproject.toml", "pubspec.yaml", "requirements.txt"}


def test_a_new_dockerfile_needs_a_person(repo: Path) -> None:
    (repo / "Dockerfile").write_text("FROM alpine\n")
    assert kinds(classify(repo, ["Dockerfile"], [], POLICY)) == ["build_file"]


def test_a_policy_can_switch_the_gate_off(repo: Path) -> None:
    (repo / "tests/app.test.ts").unlink()
    off = RiskyChangesSection(enabled=False)
    assert classify(repo, ["tests/app.test.ts"], ["tests/app.test.ts"], off) == []


def test_manifest_comparison_runs_nothing_from_the_repository(repo: Path) -> None:
    marker = repo / "ran.txt"
    _git(repo, "config", "core.fsmonitor", f"sh -c 'touch {marker}'")
    (repo / "package.json").write_text("{not json")
    items = classify(repo, ["package.json"], [], POLICY)
    assert kinds(items) == ["dependency"]  # unreadable manifest: flagged, never trusted
    assert not marker.exists()
