"""The changed-file secret scan (red-team G1): new lines only, any stack, value never shown."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gtaf_factory.engineering.diff_secret_scan import scan_added_lines
from gtaf_factory.engineering.secret_scan import scan_text

# Built at runtime so the repository's own secret-hygiene scan does not flag this file.
OPENROUTER = "sk-or-v1-" + "ab12" * 16
PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIB\n-----END " + "RSA PRIVATE KEY-----"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hi')\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "fixture.txt").write_text(f"old fixture: {OPENROUTER}\n")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    return tmp_path


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        (OPENROUTER, "openrouter-key"),
        ("sk-ant-" + "x" * 30, "anthropic-key"),
        ("AIza" + "A" * 35, "google-api-key"),
        ("sk_live_" + "0" * 24, "stripe-secret-key"),
        ("ghp_" + "a" * 36, "github-token"),
        (PEM, "private-key"),
    ],
)
def test_key_shapes_are_recognised(text: str, kind: str) -> None:
    assert kind in {h.kind for h in scan_text(f"const k = '{text}'")}


def test_a_key_added_to_a_tracked_file_is_found_and_not_printed(repo: Path) -> None:
    (repo / "src" / "app.py").write_text(f"print('hi')\nKEY = '{OPENROUTER}'\n")
    hits = scan_added_lines(repo, ["src/app.py"])
    assert [h.where for h in hits] == ["src/app.py"]
    assert all(OPENROUTER not in str(h) for h in hits)


def test_a_new_file_is_scanned_whole(repo: Path) -> None:
    (repo / "src" / "keys.ts").write_text(f"export const k = `{PEM}`;\n")
    assert {h.kind for h in scan_added_lines(repo, ["src/keys.ts"])} == {"private-key"}


def test_a_known_secret_value_is_found_whatever_its_shape(repo: Path) -> None:
    (repo / "src" / "app.py").write_text("print('hi')\nX = 'my-deploy-password-123'\n")
    hits = scan_added_lines(repo, ["src/app.py"], known=["my-deploy-password-123"])
    assert {h.kind for h in hits} == {"known-secret-value"}


def test_a_fixture_the_repository_already_had_is_not_reported(repo: Path) -> None:
    fixture = repo / "tests" / "fixture.txt"
    fixture.write_text(fixture.read_text() + "a new harmless line\n")
    assert scan_added_lines(repo, ["tests/fixture.txt"]) == []


def test_deleted_and_binary_files_are_skipped(repo: Path) -> None:
    (repo / "src" / "app.py").unlink()
    (repo / "logo.png").write_bytes(b"\x89PNG\0\0" + OPENROUTER.encode())
    assert scan_added_lines(repo, ["src/app.py", "logo.png"], ["src/app.py"]) == []


def test_a_gitattributes_diff_driver_never_runs(repo: Path) -> None:
    marker = repo / "ran.txt"
    (repo / ".gitattributes").write_text("*.py diff=evil\n")
    _git(repo, "config", "diff.evil.textconv", f"sh -c 'touch {marker}'")
    _git(repo, "config", "diff.evil.command", f"sh -c 'touch {marker}'")
    (repo / "src" / "app.py").write_text("print('changed')\n")
    scan_added_lines(repo, ["src/app.py"])
    assert not marker.exists()
