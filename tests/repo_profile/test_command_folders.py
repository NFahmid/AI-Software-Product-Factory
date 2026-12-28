"""Reading a repository's check commands with the folder each runs in.

A repository with its code in ``backend/`` and ``frontend/`` says where each command runs in many
ways: a table with a folder column, a ``cd backend`` line in a code block, ``cd x && cmd``, a CI
job's ``before_script: [cd frontend]`` or GitHub's ``working-directory``. Development servers and
database admin commands are not checks, and a command the repository calls advisory never blocks.
"""

from __future__ import annotations

from pathlib import Path

from gtaf_factory.agents.engineer.context.models import InstructionFile
from gtaf_factory.agents.repo_profile.code_map import declared_validation_commands, find_lockfiles


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def doc(path: str, text: str) -> InstructionFile:
    return InstructionFile(path=path, text=text, size_bytes=len(text))


TWO_PARTS = {
    "backend/manage.py": "",
    "backend/requirements.txt": "django\n",
    "frontend/package.json": '{"name": "web"}',
    "frontend/package-lock.json": "{}",
}

AGENTS_TABLE = """# Agents

## Commands (run from the folder shown)

| Where | Command | What it does |
|---|---|---|
| `backend/` | `python -m pytest -q` | backend tests |
| `frontend/` | `npm ci` | install |
| `frontend/` | `npx jest` | frontend tests |
| `frontend/` | `npx eslint` | Lint. **Advisory:** many findings already |
"""

README_DEV = """# App

## Local development

```bash
cd frontend
npm run dev
yarn dev
```

```bash
python manage.py runserver    # Start development server
python manage.py migrate
```

## Testing

```bash
cd backend
python -m pytest -q --junitxml=report.xml
```

Run `cd frontend && npx tsc --noEmit` before pushing.
"""

GITLAB_CI = """
backend-tests:
  before_script:
    - cd backend
    - pip install -r requirements.txt
  script:
    - python manage.py check
frontend-lint:
  allow_failure: true
  before_script:
    - cd frontend
  script:
    - npx eslint .
"""

GITHUB_CI = """
jobs:
  web:
    defaults:
      run:
        working-directory: frontend
    steps:
      - run: npx jest --ci
      - run: npx tsc --noEmit
        working-directory: frontend
"""


def found(root: Path, docs: list[InstructionFile], ci: list[str]) -> list[tuple[str, str, str]]:
    return [
        (h.kind, h.directory, h.command) for h in declared_validation_commands(root, docs, ci, [])
    ]


def test_a_table_with_a_folder_column_gives_each_command_its_folder(tmp_path: Path) -> None:
    root = write(tmp_path, TWO_PARTS)

    hints = declared_validation_commands(root, [doc("AGENTS.md", AGENTS_TABLE)], [], [])

    assert [(h.kind, h.directory, h.command) for h in hints] == [
        ("test", "backend", "python -m pytest -q"),
        ("test", "frontend", "npx jest"),
        ("lint", "frontend", "npx eslint"),
    ]
    # The repository calls the lint advisory, so it is reported, never blocking.
    assert [h.advisory for h in hints] == [False, False, True]


def test_development_servers_and_database_commands_are_not_checks(tmp_path: Path) -> None:
    root = write(tmp_path, TWO_PARTS)

    commands = [c for _, _, c in found(root, [doc("README.md", README_DEV)], [])]

    for server in ("npm run dev", "yarn dev", "python manage.py runserver", "migrate"):
        assert not any(server in c for c in commands), server


def test_cd_lines_and_cd_prefixes_set_the_folder_and_report_files_are_not_written(
    tmp_path: Path,
) -> None:
    root = write(tmp_path, TWO_PARTS)

    assert found(root, [doc("README.md", README_DEV)], []) == [
        ("test", "backend", "python -m pytest -q"),
        ("typecheck", "frontend", "npx tsc --noEmit"),
    ]


def test_ci_jobs_say_their_folder_and_a_job_allowed_to_fail_is_advisory(tmp_path: Path) -> None:
    root = write(tmp_path, {**TWO_PARTS, ".gitlab-ci.yml": GITLAB_CI})

    hints = declared_validation_commands(root, [], [".gitlab-ci.yml"], [])

    assert [(h.directory, h.command, h.advisory) for h in hints] == [
        ("backend", "python manage.py check", False),
        ("frontend", "npx eslint .", True),
    ]


def test_github_working_directory_is_followed(tmp_path: Path) -> None:
    root = write(tmp_path, {**TWO_PARTS, ".github/workflows/ci.yml": GITHUB_CI})

    assert found(root, [], [".github/workflows/ci.yml"]) == [
        ("test", "frontend", "npx jest --ci"),
        ("typecheck", "frontend", "npx tsc --noEmit"),
    ]


def test_a_root_command_moves_to_the_only_folder_with_its_project(tmp_path: Path) -> None:
    root = write(tmp_path, TWO_PARTS)
    text = "## Tests\n\n`npx jest` and `python -m pytest`\n"

    assert found(root, [doc("README.md", text)], []) == [
        ("test", "frontend", "npx jest"),
        ("test", "backend", "python -m pytest"),
    ]


def test_a_root_command_with_several_possible_folders_is_dropped_not_guessed(
    tmp_path: Path,
) -> None:
    root = write(tmp_path, {**TWO_PARTS, "backend/package.json": '{"name": "tools"}'})
    text = "## Tests\n\n`npx jest`\n"

    assert found(root, [doc("README.md", text)], []) == []


def test_a_folder_that_does_not_exist_drops_the_command(tmp_path: Path) -> None:
    root = write(tmp_path, TWO_PARTS)
    text = "## Tests\n\n```\ncd mobile\nnpx jest\n```\n"

    assert found(root, [doc("README.md", text)], []) == []


def test_a_single_project_at_the_root_keeps_its_commands_at_the_root(tmp_path: Path) -> None:
    root = write(tmp_path, {"package.json": '{"name": "a"}'})
    text = "## Tests\n\n`npm test`\n"

    assert found(root, [doc("README.md", text)], []) == [("test", ".", "npm test")]


def test_lock_files_are_found_in_sub_folders(tmp_path: Path) -> None:
    root = write(
        tmp_path,
        {**TWO_PARTS, "frontend/node_modules/x/package-lock.json": "{}", "go.sum": ""},
    )

    assert find_lockfiles(root) == ["go.sum", "frontend/package-lock.json"]
