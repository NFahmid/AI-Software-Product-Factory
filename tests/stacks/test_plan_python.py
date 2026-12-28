"""Phase 2 of the stack compatibility plan: Python (Django, FastAPI) on every package manager.
Fixture repositories under ``tmp_path``; nothing is executed and no image is built."""

from __future__ import annotations

import json
from pathlib import Path

from gtaf_factory.agents.stack import detect_stack
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.plan import build_plan


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def plan_of(root: Path):
    return build_plan(detect_stack(root), get_registry())


def commands(plan) -> list[tuple[str, str, bool]]:
    return [(s.directory, s.command, s.tolerant) for c in plan.components for s in c.install]


POETRY = (
    "[tool.poetry]\nname='app'\nversion='0.1.0'\n"
    "[tool.poetry.dependencies]\npython='^3.11'\nfastapi='*'\n"
    "[tool.poetry.group.dev.dependencies]\npytest='*'\nhttpx='*'\n"
)


def test_poetry_exports_every_group_then_pip_installs(tmp_path: Path) -> None:
    write(tmp_path, {"pyproject.toml": POETRY, "poetry.lock": "# lock\n"})
    plan = plan_of(tmp_path)
    steps = commands(plan)
    assert steps[0][1].startswith("poetry export --all-groups")
    assert steps[1][1] == "pip install --user --no-compile -r .pydeps/poetry-requirements.txt"
    assert steps[2] == (".", "pip install --user --no-compile --no-deps -e .", True)
    assert "python-poetry" in plan.toolchains
    assert all(not tolerant for _, _, tolerant in steps[:2])


def test_uv_with_and_without_a_lock_file(tmp_path: Path) -> None:
    project = "[project]\nname='app'\nversion='0.1'\ndependencies=['fastapi']\n[tool.uv]\n"
    locked = write(tmp_path / "a", {"pyproject.toml": project, "uv.lock": "version = 1\n"})
    unlocked = write(tmp_path / "b", {"pyproject.toml": project})
    assert commands(plan_of(locked))[0][1].startswith("uv export --frozen --all-groups")
    assert commands(plan_of(unlocked))[0][1].startswith("uv pip compile pyproject.toml")
    assert "python-uv" in plan_of(locked).toolchains


def test_pipenv_and_pdm(tmp_path: Path) -> None:
    pipenv = write(tmp_path / "a", {"Pipfile": "[packages]\ndjango='*'\n", "Pipfile.lock": "{}"})
    pdm = write(
        tmp_path / "b",
        {"pyproject.toml": "[project]\nname='x'\nversion='1'\n[tool.pdm]\n", "pdm.lock": "x"},
    )
    assert commands(plan_of(pipenv))[0][1] == "pipenv sync --dev --system"
    assert commands(plan_of(pdm))[0][1].startswith("pdm export -f requirements")


def test_plain_pip_project_installs_extras_and_the_project_itself(tmp_path: Path) -> None:
    write(
        tmp_path, {"pyproject.toml": "[project]\nname='x'\nversion='1'\ndependencies=['flask']\n"}
    )
    steps = commands(plan_of(tmp_path))
    assert steps[0][1] == "pip install --user --no-compile -e .[dev,test,tests,testing]"
    assert [t for _, _, t in steps[1:]] == [True, True]  # dependency groups: optional


def test_python_pin_builds_that_version(tmp_path: Path) -> None:
    write(tmp_path, {"requirements.txt": "flask\n", ".python-version": "3.10.14\n"})
    plan = plan_of(tmp_path)
    assert plan.versions == {"python": "3.10"}
    assert plan.bundle_id == "python-python3-10"


def test_a_floor_constraint_keeps_the_default_python(tmp_path: Path) -> None:
    write(
        tmp_path,
        {"pyproject.toml": "[project]\nname='x'\nversion='1'\nrequires-python='>=3.9'\n"},
    )
    assert plan_of(tmp_path).versions == {}


def test_source_built_packages_add_the_compiler_layer(tmp_path: Path) -> None:
    write(tmp_path, {"requirements.txt": "psycopg2==2.9.9\ndjango\n"})
    component = detect_stack(tmp_path).components[0]
    assert component.native_build is True
    assert component.services == ["postgres"]
    plan = plan_of(tmp_path)
    assert "python-native" in plan.toolchains
    assert any("postgres" in note for note in plan.notes)


def test_binary_wheels_need_no_compiler(tmp_path: Path) -> None:
    write(tmp_path, {"requirements.txt": "psycopg2-binary\n"})
    component = detect_stack(tmp_path).components[0]
    assert component.native_build is False
    assert "python-native" not in plan_of(tmp_path).toolchains


def test_services_come_from_the_example_env_file(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "requirements.txt": "fastapi\n",
            ".env.example": "DATABASE_URL=postgresql+asyncpg://u:p@db/app\nREDIS_URL=redis://r\n",
        },
    )
    assert detect_stack(tmp_path).components[0].services == ["postgres", "redis"]


def test_django_gets_a_system_check_as_an_advisory_typecheck(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "requirements.txt": "django\npytest-django\n",
            "manage.py": "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'cfg.settings')\n",
        },
    )
    component = detect_stack(tmp_path).components[0]
    assert component.typecheck_command == "python manage.py check"
    assert component.test_command == "pytest"


def test_every_python_toolchain_is_a_valid_layer() -> None:
    from gtaf_factory.stacks.validate import check_toolchain, has_errors

    for name in (
        "python",
        "python-poetry",
        "python-uv",
        "python-pdm",
        "python-pipenv",
        "python-native",
    ):
        spec = get_registry().toolchains[name]
        assert not has_errors(check_toolchain(spec)), name


def test_backend_three_folders_deep_with_a_root_package_json(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "package.json": json.dumps({"devDependencies": {"husky": "9"}}),
            "services/core/api/requirements/dev.txt": "fastapi\npytest\n",
        },
    )
    plan = plan_of(tmp_path)
    assert (
        "services/core/api",
        "pip install --user --no-compile -r requirements/dev.txt",
        False,
    ) in commands(plan)


def test_environment_names_come_from_settings_classes_and_decouple(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "requirements.txt": "fastapi\npydantic-settings\n",
            "app/config.py": (
                "from pydantic_settings import BaseSettings\n"
                "class Settings(BaseSettings):\n"
                "    model_config = SettingsConfigDict(env_prefix='SVC_')\n"
                "    database_url: str\n"
                "    debug: bool = False\n"
                "SECRET = config('JWT_KEY')\n"
            ),
        },
    )
    env = detect_stack(tmp_path).components[0].env
    assert "SVC_DATABASE_URL" in env and "SVC_DEBUG" not in env
    assert "JWT_KEY" in env
