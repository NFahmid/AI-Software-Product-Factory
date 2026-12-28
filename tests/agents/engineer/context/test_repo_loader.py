from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from gtaf_factory.agents.engineer.context import ContextStrategy, load_repository_context
from tests.agents.engineer.context.conftest import SECRET, budget, run_git, write_files


def test_finds_instruction_files_in_priority_order(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r",
        {
            "README.md": "readme",
            "CONTRIBUTING.md": "contributing",
            "AGENTS.md": "agents",
            "notes.md": "not on the allowlist",
        },
    )
    context = load_repository_context(repo, budget=budget())
    assert [f.path for f in context.instruction_files] == [
        "AGENTS.md",
        "CONTRIBUTING.md",
        "README.md",
    ]
    assert all("not on the allowlist" not in f.text for f in context.instruction_files)


def test_matches_file_names_case_insensitively(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {"readme.md": "lowercase readme"})
    context = load_repository_context(repo, budget=budget())
    assert [f.path for f in context.instruction_files] == ["readme.md"]


def test_per_file_cap_truncates_visibly(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {"README.md": "x" * 20_000})
    context = load_repository_context(repo, budget=budget(repo_instruction_file_max_chars=1_000))
    (readme,) = context.instruction_files
    assert len(readme.text) <= 1_000
    assert readme.text.rstrip().endswith("bytes omitted]")
    assert "[truncated: " in readme.text
    assert readme.truncated and readme.omitted_bytes > 18_000
    assert readme.size_bytes == 20_000


def test_total_cap_shrinks_then_skips_later_files_visibly(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r",
        {"AGENTS.md": "a" * 4_000, "CONTRIBUTING.md": "c" * 4_000, "README.md": "r" * 4_000},
    )
    context = load_repository_context(
        repo,
        budget=budget(repo_instruction_file_max_chars=6_000, repo_instructions_max_chars=6_000),
    )
    by_path = {f.path: f for f in context.instruction_files}
    assert not by_path["AGENTS.md"].truncated
    assert by_path["CONTRIBUTING.md"].truncated  # only ~2000 chars of budget were left
    assert "README.md" not in by_path
    assert any("README.md" in note and "not loaded" in note for note in context.skipped_files)
    assert sum(len(f.text) for f in context.instruction_files) <= 6_000


def test_denied_files_are_never_read_or_listed(tmp_path: Path) -> None:
    secrets = {
        ".env": "TOKEN_IN_ENV=hunter2hunter2",
        ".env.production": "DB_PASSWORD=hunter2hunter2",
        # Assembled so the repository-wide secret scan sees no key header in this file.
        "server.pem": "-----BEGIN " + "PRIVATE KEY-----",
        "id_rsa": "private",
        "credentials.json": '{"k": "v"}',
        "app.py": "print('hi')",
    }
    repo = write_files(tmp_path / "r", secrets)
    # Even if a strategy named them as instruction files, they must not be read.
    strategy = ContextStrategy(instruction_files=(".env", ".env.production", "id_rsa", "README.md"))
    context = load_repository_context(repo, budget=budget(), strategy=strategy)
    assert context.instruction_files == []
    assert sum("denied file name" in note for note in context.skipped_files) == 3
    assert context.file_tree == ["app.py"]
    assert "hunter2" not in context.model_dump_json()


def test_symlink_leaving_the_workspace_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("OUTSIDE SECRET CONTENT", encoding="utf-8")
    repo = write_files(tmp_path / "r", {"app.py": "x"})
    try:
        os.symlink(outside, repo / "README.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform/user")
    context = load_repository_context(repo, budget=budget())
    assert context.instruction_files == []
    assert any("outside the workspace" in note for note in context.skipped_files)
    assert "OUTSIDE SECRET" not in context.model_dump_json()


def _link_dir(link: Path, target: Path) -> None:
    """A directory symlink, or a junction on Windows accounts that cannot symlink."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        if sys.platform != "win32":
            pytest.skip("symlinks are not available for this user")
        done = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True
        )
        if done.returncode != 0:
            pytest.skip("neither symlinks nor junctions are available")


def test_directory_link_leaving_the_workspace_is_not_followed(tmp_path: Path) -> None:
    outside = write_files(tmp_path / "outside", {"CONTRIBUTING.md": "OUTSIDE SECRET CONTENT"})
    repo = write_files(tmp_path / "r", {"app.py": "x"})
    _link_dir(repo / ".github", outside)
    write_files(outside, {"leaked.txt": "x"})
    context = load_repository_context(repo, budget=budget())
    assert context.instruction_files == []
    assert any("outside the workspace" in note for note in context.skipped_files)
    assert "OUTSIDE SECRET" not in context.model_dump_json()
    assert "leaked.txt" not in " ".join(context.file_tree)  # nor listed (non-git walk)


def test_symlink_to_a_file_inside_the_workspace_is_allowed(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {"docs/guide.md": "inside guide"})
    try:
        os.symlink(repo / "docs" / "guide.md", repo / "README.md")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform/user")
    context = load_repository_context(repo, budget=budget())
    assert [f.text for f in context.instruction_files] == ["inside guide"]


def test_works_in_a_non_git_directory(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "plain",
        {"README.md": "hi", "src/app.py": "x", "node_modules/dep/index.js": "x"},
    )
    context = load_repository_context(repo, budget=budget())
    assert context.tree_source == "walk"
    assert "src/app.py" in context.file_tree
    assert not any(entry.startswith("node_modules") for entry in context.file_tree)


def test_key_like_strings_are_masked(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r",
        {"README.md": f"Use key {SECRET} or\nOPENROUTER_API_KEY=hunter2hunter2\nthen run it.\n"},
    )
    (readme,) = load_repository_context(repo, budget=budget()).instruction_files
    assert "0123456789abcdef" not in readme.text and "hunter2" not in readme.text
    assert "[REDACTED]" in readme.text
    assert "then run it." in readme.text


def test_secret_split_by_the_size_cap_is_still_masked(tmp_path: Path) -> None:
    text = "a" * 100 + " " + SECRET + " tail"
    repo = write_files(tmp_path / "r", {"README.md": text})
    (readme,) = load_repository_context(
        repo, budget=budget(repo_instruction_file_max_chars=120)
    ).instruction_files
    assert "0123456789" not in readme.text


def test_binary_instruction_file_is_skipped(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {"app.py": "x"})
    (repo / "README.md").write_bytes(b"\x00\x01\x02binary")
    context = load_repository_context(repo, budget=budget())
    assert context.instruction_files == []
    assert any("binary" in note for note in context.skipped_files)


def test_file_tree_respects_gitignore_in_a_git_repo(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r",
        {
            ".gitignore": "ignored.txt\nbuild/\n",
            "app.py": "x",
            "untracked.txt": "x",
            "ignored.txt": "x",
            "build/out.bin": "x",
        },
    )
    run_git(repo, "init", "-q")
    run_git(repo, "add", ".gitignore", "app.py")
    run_git(repo, "commit", "-q", "-m", "init")
    context = load_repository_context(repo, budget=budget())
    assert context.tree_source == "git"
    assert set(context.file_tree) == {".gitignore", "app.py", "untracked.txt"}


def test_file_tree_entry_and_depth_limits(tmp_path: Path) -> None:
    files = {f"pkg/file{i:02d}.py": "x" for i in range(30)}
    files["a/b/c/d/deep.txt"] = "x"
    repo = write_files(tmp_path / "r", files)
    context = load_repository_context(repo, budget=budget(file_tree_max_entries=10))
    assert len(context.file_tree) == 10
    assert context.tree_omitted_entries == 21  # 30 files + the collapsed a/b/c/ entry

    shallow = load_repository_context(repo, budget=budget(file_tree_max_depth=2))
    assert "a/b/" in shallow.file_tree and "a/b/c/d/deep.txt" not in shallow.file_tree


def test_file_tree_character_cap(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {f"file_{i:03d}.py": "x" for i in range(100)})
    context = load_repository_context(repo, budget=budget(file_tree_max_chars=100))
    assert sum(len(e) + 1 for e in context.file_tree) <= 100
    assert context.tree_omitted_entries == 100 - len(context.file_tree)


def test_detects_languages_from_marker_files(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r", {"pyproject.toml": "", "package.json": "{}", "tsconfig.json": "{}"}
    )
    context = load_repository_context(repo, budget=budget(), repo_name="owner/demo")
    assert context.metadata.languages == ["Python", "TypeScript"]
    assert context.marker_files == ["pyproject.toml", "package.json", "tsconfig.json"]
    assert context.metadata.name == "owner/demo"


def test_strategy_can_switch_repository_material_off(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {"README.md": "hi", "app.py": "x"})
    strategy = ContextStrategy(include_repo_instructions=False, include_file_tree=False)
    context = load_repository_context(repo, budget=budget(), strategy=strategy)
    assert context.instruction_files == [] and context.file_tree == []


def test_missing_workspace_raises(tmp_path: Path) -> None:
    with pytest.raises(NotADirectoryError):
        load_repository_context(tmp_path / "nope", budget=budget())


def test_loading_does_not_modify_the_repository(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {"README.md": "hi", "app.py": "x"})
    run_git(repo, "init", "-q")
    before = sorted(p.name for p in repo.rglob("*") if ".git" not in p.parts)
    load_repository_context(repo, budget=budget())
    assert sorted(p.name for p in repo.rglob("*") if ".git" not in p.parts) == before


# ----- marker files below the root ---------------------------------------------------------------


def test_markers_in_the_root_win_and_the_subfolders_are_not_searched(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {"pyproject.toml": "", "frontend/package.json": "{}"})

    context = load_repository_context(repo, budget=budget())

    assert context.marker_files == ["pyproject.toml"]
    assert context.metadata.languages == ["Python"]


def test_without_a_root_marker_the_folders_one_level_down_are_searched(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r",
        {
            "README.md": "x",
            "backend/requirements.txt": "",
            "backend/manage.py": "x",
            "frontend/package.json": "{}",
            "frontend/tsconfig.json": "{}",
        },
    )

    context = load_repository_context(repo, budget=budget())

    assert context.marker_files == [
        "backend/requirements.txt",
        "frontend/package.json",
        "frontend/tsconfig.json",
    ]
    assert context.metadata.languages == ["Python", "TypeScript"]


def test_deeper_levels_count_only_when_the_levels_above_have_no_marker(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r",
        {
            "apps/api/pyproject.toml": "",
            "apps/web/package.json": "{}",
            "tools/scripts/legacy/go.mod": "",  # one level deeper: not used
        },
    )

    context = load_repository_context(repo, budget=budget())

    assert context.marker_files == ["apps/api/pyproject.toml", "apps/web/package.json"]
    assert context.metadata.languages == ["Python", "JavaScript"]


def test_the_search_goes_down_six_levels_and_no_further(tmp_path: Path) -> None:
    six = "a/b/c/d/e/f"
    found = load_repository_context(
        write_files(tmp_path / "six", {f"{six}/pyproject.toml": ""}), budget=budget()
    )
    missed = load_repository_context(
        write_files(tmp_path / "seven", {f"{six}/g/pyproject.toml": ""}), budget=budget()
    )

    assert found.marker_files == [f"{six}/pyproject.toml"]
    assert found.metadata.languages == ["Python"]
    assert missed.marker_files == [] and missed.metadata.languages == []


def test_dependency_build_and_hidden_folders_are_not_searched(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r",
        {
            "node_modules/dep/package.json": "{}",
            "venv/lib/requirements.txt": "",
            "build/pyproject.toml": "",
            ".tools/Cargo.toml": "",
            "src/app.py": "x",
        },
    )

    context = load_repository_context(repo, budget=budget())

    assert context.marker_files == [] and context.metadata.languages == []


def test_folders_that_gitignore_excludes_are_not_searched(tmp_path: Path) -> None:
    repo = write_files(
        tmp_path / "r",
        {
            ".gitignore": "vendored/\n",
            "vendored/package.json": "{}",
            "app/pyproject.toml": "",
        },
    )
    run_git(repo, "init", "-q")
    run_git(repo, "add", ".gitignore", "app/pyproject.toml")
    run_git(repo, "commit", "-q", "-m", "init")

    context = load_repository_context(repo, budget=budget())

    assert context.tree_source == "git"
    assert context.marker_files == ["app/pyproject.toml"]


def test_a_typescript_folder_is_not_also_javascript_but_a_plain_javascript_folder_is(
    tmp_path: Path,
) -> None:
    repo = write_files(
        tmp_path / "r",
        {"a/package.json": "{}", "a/tsconfig.json": "{}", "b/package.json": "{}"},
    )

    context = load_repository_context(repo, budget=budget())

    assert context.metadata.languages == ["TypeScript", "JavaScript"]


def test_marker_names_below_the_root_match_without_regard_to_case(tmp_path: Path) -> None:
    repo = write_files(tmp_path / "r", {"api/Requirements.TXT": ""})

    context = load_repository_context(repo, budget=budget())

    assert context.marker_files == ["api/Requirements.TXT"]
    assert context.metadata.languages == ["Python"]


def test_the_file_tree_is_complete_when_the_markers_were_searched_below_the_root(
    tmp_path: Path,
) -> None:
    repo = write_files(
        tmp_path / "r", {"backend/requirements.txt": "", "backend/manage.py": "x", "README.md": "x"}
    )

    context = load_repository_context(repo, budget=budget())

    assert context.tree_source == "walk"
    assert set(context.file_tree) == {"backend/requirements.txt", "backend/manage.py", "README.md"}
