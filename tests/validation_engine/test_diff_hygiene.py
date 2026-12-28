"""The diff hygiene host check (validation_engine/checks/diff_hygiene.py), on real git repos."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from gtaf_factory.schemas.ci_result import CheckStatus
from gtaf_factory.validation_engine.checks.diff_hygiene import (
    RULE_NOISE,
    RULE_SWALLOW,
    RULE_TESTS_REMOVED,
    analyse,
    diff_hygiene_check,
    is_test_path,
)
from gtaf_factory.validation_engine.checks.gates import (
    DiffHygieneSettings,
    GateMode,
    QualityGatesError,
    load_diff_hygiene,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(tmp_path: Path, files: dict[str, str]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _write(repo: Path, files: dict[str, str | None]) -> None:
    for path, text in files.items():
        target = repo / path
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")


def _change(repo: Path, files: dict[str, str | None]) -> None:
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")


def _rules(findings) -> list[tuple[str, str]]:
    return [(f.rule, f.path) for f in findings]


# -- DH-01 diff noise ---------------------------------------------------------------------------

BODY = "".join(f"  line{i}();\n" for i in range(40))


def test_a_reindented_file_is_noise(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/view.dart": "void f() {\n" + BODY + "}\n"})
    reindented = BODY.replace("  ", "    ")
    _change(repo, {"lib/view.dart": "void f() {\n" + reindented + "  extra();\n}\n"})
    findings = analyse(repo, base)
    assert _rules(findings) == [(RULE_NOISE, "lib/view.dart")]
    # 40 lines removed and 40 re-added with new indentation, plus one real line.
    assert "80 of the 81 changed lines" in findings[0].message


def test_a_real_change_is_not_noise(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"app.py": "x = 1\n"})
    _change(repo, {"app.py": "x = 1\n" + "".join(f"y{i} = {i}\n" for i in range(50))})
    assert analyse(repo, base) == []


def test_thresholds_come_from_settings(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"a.ts": "if (x) {\n" + BODY + "}\n"})
    _change(repo, {"a.ts": "if (x) {\n" + BODY.replace("  ", "   ") + "}\n"})
    strict = DiffHygieneSettings(whitespace_min_lines=100)
    assert analyse(repo, base, strict) == []


# -- DH-02 error swallowing ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "before", "after"),
    [
        (
            "lib/provider.dart",
            "init() async {\n  await repo.init();\n}\n",
            "init() async {\n  try {\n    await repo.init();\n  } catch (e) {\n"
            "    print(e.toString());\n  }\n}\n",
        ),
        ("lib/a.dart", "f() {}\n", "f() {\n  try { g(); } catch (_) {}\n}\n"),
        (
            "src/app.py",
            "def f():\n    g()\n",
            "def f():\n    try:\n        g()\n    except Exception:\n        pass\n",
        ),
        ("src/app.ts", "f();\n", "try {\n  f();\n} catch (e) {\n  console.error(e);\n}\n"),
        ("src/app.js", "load();\n", "load().catch(() => {});\n"),
        (
            "src/A.java",
            "class A {}\n",
            "class A { void f() { try { g(); } catch (Exception e) { e.printStackTrace(); } } }\n",
        ),
        (
            "main.go",
            "package main\n",
            "package main\nfunc f() {\n\terr := g()\n\tif err != nil {\n\t}\n}\n",
        ),
    ],
)
def test_new_handlers_that_hide_the_error_are_found(
    tmp_path: Path, path: str, before: str, after: str
) -> None:
    repo, base = _repo(tmp_path, {path: before})
    _change(repo, {path: after})
    assert _rules(analyse(repo, base)) == [(RULE_SWALLOW, path)]


@pytest.mark.parametrize(
    ("path", "after"),
    [
        ("lib/a.dart", "f() {\n  try { g(); } catch (e) {\n    rethrow;\n  }\n}\n"),
        ("lib/a.dart", "f() {\n  try { g(); } catch (e) {\n    showError(e);\n  }\n}\n"),
        (
            "src/app.py",
            "def f():\n    try:\n        g()\n    except Exception:\n"
            "        logger.exception('x')\n        raise\n",
        ),
        ("src/app.py", "def f():\n    try:\n        g()\n    except ValueError:\n        pass\n"),
        ("src/app.ts", "try {\n  f();\n} catch (e) {\n  throw new AppError(e);\n}\n"),
        ("lib/a.dart", "f() {\n  // try { g(); } catch (_) {}\n}\n"),
    ],
)
def test_handlers_that_do_something_are_not_flagged(tmp_path: Path, path: str, after: str) -> None:
    repo, base = _repo(tmp_path, {path: "\n"})
    _change(repo, {path: after})
    assert analyse(repo, base) == []


def test_a_handler_in_a_test_file_is_not_flagged(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"test/a_test.dart": "\n"})
    _change(repo, {"test/a_test.dart": "f() {\n  try { g(); } catch (_) {}\n}\n"})
    assert analyse(repo, base) == []


def test_the_line_points_at_the_handler(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/a.dart": "a();\nb();\n"})
    _change(
        repo, {"lib/a.dart": "a();\nb();\nc();\ntry {\n  d();\n} catch (e) {\n  print(e);\n}\n"}
    )
    (finding,) = analyse(repo, base)
    assert finding.line == 6
    assert finding.snippet.startswith("catch (e)")


# -- DH-03 tests removed ------------------------------------------------------------------------


def test_a_deleted_test_file_is_reported(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"tests/test_app.py": "def test_x():\n    assert 1\n"})
    _change(repo, {"tests/test_app.py": None})
    assert _rules(analyse(repo, base)) == [(RULE_TESTS_REMOVED, "tests/test_app.py")]


def test_a_removed_test_case_is_reported_but_a_renamed_one_is_not(tmp_path: Path) -> None:
    before = "void main() {\n  test('keeps the year', () {});\n  test('shows BCE', () {});\n}\n"
    repo, base = _repo(tmp_path, {"test/year_test.dart": before})
    _change(repo, {"test/year_test.dart": "void main() {\n  test('shows BCE', () {});\n}\n"})
    (finding,) = analyse(repo, base)
    assert finding.rule == RULE_TESTS_REMOVED and "'keeps the year'" in finding.message

    repo2, base2 = _repo(tmp_path / "two", {"test/year_test.dart": before})
    _change(
        repo2,
        {"test/year_test.dart": before.replace("test('shows BCE'", "testWidgets('shows BCE'")},
    )
    assert analyse(repo2, base2) == []


def test_test_path_detection_covers_common_layouts() -> None:
    for path in [
        "test/a_test.dart",
        "tests/test_app.py",
        "src/__tests__/a.ts",
        "src/a.test.ts",
        "src/a.spec.js",
        "pkg/a_test.go",
        "app/src/androidTest/X.kt",
        "src/test/java/AppTest.java",
    ]:
        assert is_test_path(path), path
    for path in ["lib/main.dart", "src/app.py", "src/contest.ts", "lib/latest.dart"]:
        assert not is_test_path(path), path


# -- the host check and its gate mode -----------------------------------------------------------


def test_advisory_mode_reports_without_blocking(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/a.dart": "f() {}\n"})
    _change(repo, {"lib/a.dart": "f() {\n  try { g(); } catch (_) {}\n}\n"})
    check = diff_hygiene_check(base_branch=None, base_candidates=[base])
    assert check is not None
    result, findings = check(repo)
    assert result.status is CheckStatus.FAILED
    assert result.required is False
    assert "advisory" in (result.failure_reason or "")
    assert [f["rule"] for f in findings] == [RULE_SWALLOW]
    assert findings[0]["blocking"] is False


def test_blocking_mode_is_a_required_check(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"lib/a.dart": "f() {}\n"})
    _change(repo, {"lib/a.dart": "f() {\n  try { g(); } catch (_) {}\n}\n"})
    check = diff_hygiene_check(
        base_branch=None,
        base_candidates=[base],
        settings=DiffHygieneSettings(mode=GateMode.BLOCKING),
    )
    assert check is not None
    result, findings = check(repo)
    assert (result.status, result.required) == (CheckStatus.FAILED, True)
    assert findings[0]["blocking"] is True


def test_a_clean_change_passes_and_off_mode_does_not_run(tmp_path: Path) -> None:
    repo, base = _repo(tmp_path, {"a.py": "x = 1\n"})
    _change(repo, {"a.py": "x = 2\n"})
    check = diff_hygiene_check(base_branch=None, base_candidates=[base])
    assert check is not None
    result, findings = check(repo)
    assert (result.status, findings) == (CheckStatus.PASSED, [])
    off = diff_hygiene_check(base_branch=None, settings=DiffHygieneSettings(mode=GateMode.OFF))
    assert off is None


def test_without_the_base_commit_the_check_is_skipped(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path, {"a.py": "x = 1\n"})
    check = diff_hygiene_check(base_branch=None, base_candidates=["0" * 40])
    assert check is not None
    result, _ = check(repo)
    assert (result.status, result.required) == (CheckStatus.SKIPPED, False)


def test_the_shipped_policy_is_advisory_and_a_bad_mode_is_refused(tmp_path: Path) -> None:
    assert load_diff_hygiene().mode is GateMode.ADVISORY
    bad = tmp_path / "gates.yaml"
    bad.write_text("version: 1\ngates:\n  diff_hygiene:\n    mode: sometimes\n", encoding="utf-8")
    with pytest.raises(QualityGatesError):
        load_diff_hygiene(bad)


# -- DH-04 files the change ledger does not explain (WS3) -------------------------------------


def test_files_the_ledger_does_not_explain_are_reported(tmp_path: Path) -> None:
    from gtaf_factory.validation_engine.checks.diff_hygiene import RULE_UNEXPLAINED

    repo, base = _repo(tmp_path, {"a.py": "x = 1\n", "b.py": "y = 1\n"})
    _change(repo, {"a.py": "x = 2\n", "b.py": "y = 2\n"})
    ledger = {"status": "ok", "files": [{"path": "a.py", "reason": "the story"}]}
    assert _rules(analyse(repo, base, ledger=ledger)) == [(RULE_UNEXPLAINED, "b.py")]
    assert analyse(repo, base, ledger={"status": "missing"}) == []


# -- DH-05 checklist rows that point at nothing ---------------------------------------------------


def test_a_checklist_row_that_points_at_nothing_is_reported(tmp_path: Path) -> None:
    from gtaf_factory.validation_engine.checks.diff_hygiene import RULE_CHECKLIST

    repo, base = _repo(tmp_path, {"lib/a.dart": "one\ntwo\n"})
    _change(repo, {"lib/a.dart": "one\ntwo\nthree\n"})
    ledger = {
        "status": "ok",
        "files": [{"path": "lib/a.dart", "reason": "AC1"}],
        "checklist": [
            {"id": "AC1", "evidence": "lib/a.dart:3"},
            {"id": "AC2", "evidence": "", "gap": ""},
            {"id": "AC3", "evidence": "lib/gone.dart:1"},
        ],
    }

    findings = [
        f for f in analyse(repo, base, DiffHygieneSettings(), ledger) if f.rule == RULE_CHECKLIST
    ]

    assert sorted(f.message for f in findings) == [
        "checklist row AC2 has neither evidence nor a stated gap",
        "checklist row AC3 evidence 'lib/gone.dart:1' names a file that does not exist",
    ]
    assert not any(f.blocking for f in findings)
