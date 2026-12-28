"""Phase 0 of the stack compatibility plan: one reader (the stack detector), one plan, the check
list drafted from it. Fixture repositories under ``tmp_path``; nothing is executed."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from gtaf_factory.agents.stack import detect_stack
from gtaf_factory.agents.stack.ecosystems import placeholder_value
from gtaf_factory.orchestrator.validation_configs.service import draft_yaml, is_setup_check
from gtaf_factory.policy_engine.credentials import PLACEHOLDER_VALUE
from gtaf_factory.sandbox.models import SandboxStatus
from gtaf_factory.schemas.repo_profile import CommandHint
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.plan import build_plan, bundle_id_for, find_bundle
from gtaf_factory.stacks.spec import VersionSpec
from gtaf_factory.stacks.versions import VersionError, choose, fill, is_exact_source
from gtaf_factory.validation_engine.loader import parse_validation_config


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def by_path(root: Path) -> dict:
    return {c.path: c for c in detect_stack(root).components}


# ----- detection ------------------------------------------------------------------------------


def test_requirements_in_a_subfolder_are_found_and_ordered_base_first(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "frontend/package.json": json.dumps({"scripts": {"test": "jest"}}),
            "server/api/manage.py": (
                "import os\nos.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')\n"
            ),
            "server/api/requirements/base.txt": "Django==5.0\n",
            "server/api/requirements/dev.txt": "-r base.txt\npytest-django\n",
            "server/api/requirements/production.txt": "-r base.txt\ngunicorn\n",
            "server/api/.env.example": "SECRET_KEY=abc\nDATABASE_URL=postgres://real\nDEBUG=1\n",
        },
    )
    api = by_path(tmp_path)["server/api"]
    assert api.framework == "django"
    assert api.install_files == [
        "server/api/requirements/base.txt",
        "server/api/requirements/dev.txt",
    ]
    assert api.test_command == "pytest"  # pytest-django is in the dev requirements
    assert api.env["DJANGO_SETTINGS_MODULE"] == "config.settings"
    # Names only: the example's values (possibly real secrets) are never copied.
    assert api.env["SECRET_KEY"] == PLACEHOLDER_VALUE
    # DATABASE_* is a name the sandbox always refuses: setting it would get the check rejected.
    assert "DATABASE_URL" not in api.env
    assert "abc" not in json.dumps(api.env) and "postgres://real" not in json.dumps(api.env)


def test_django_without_pytest_uses_the_django_test_runner(tmp_path: Path) -> None:
    write(tmp_path, {"requirements.txt": "django\n", "manage.py": "# django\n"})
    component = by_path(tmp_path)["."]
    assert component.test_command == "python manage.py test"


def test_pnpm_workspace_members_install_at_the_root(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "package.json": json.dumps({"private": True, "scripts": {"lint": "turbo lint"}}),
            "pnpm-workspace.yaml": "packages:\n  - 'apps/*'\n",
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            "apps/web/package.json": json.dumps(
                {
                    "scripts": {"test": "vitest run"},
                    "dependencies": {"next": "15", "@prisma/client": "5"},
                    "devDependencies": {"typescript": "5", "prisma": "5"},
                }
            ),
            "apps/web/tsconfig.json": "{}",
            "apps/web/prisma/schema.prisma": "// schema\n",
        },
    )
    components = by_path(tmp_path)
    web = components["apps/web"]
    assert web.toolchain == "node-npm"
    assert web.package_manager == "pnpm"
    assert web.install_root == "."
    assert web.install_command is None
    assert web.typecheck_command == "pnpm exec tsc --noEmit"
    assert web.prepare_commands == ["pnpm exec prisma generate"]
    assert web.env["NEXT_TELEMETRY_DISABLED"] == "1"
    assert components["."].install_command == "pnpm install --frozen-lockfile --ignore-scripts"


def test_android_compile_sdk_is_pinned_from_the_app_module(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "settings.gradle.kts": 'include(":app")\n',
            "build.gradle.kts": 'plugins { id("com.android.application") apply false }\n',
            "app/build.gradle.kts": (
                'plugins { id("com.android.application")\n kotlin("android") }\n'
                'android { compileSdk = 34\n buildToolsVersion = "34.0.0" }\n'
            ),
            "gradlew": "#!/bin/sh\n",
        },
    )
    root = by_path(tmp_path)["."]
    assert root.framework == "android"
    assert root.version_pins["android-platform"] == "34"
    assert root.version_pins["android-build-tools"] == "34.0.0"
    assert root.test_command == "./gradlew testDebugUnitTest"


def test_flutter_code_generation_runs_when_generated_files_are_not_committed(
    tmp_path: Path,
) -> None:
    write(
        tmp_path,
        {
            "pubspec.yaml": yaml.safe_dump(
                {
                    "name": "app",
                    "dependencies": {"flutter": {"sdk": "flutter"}},
                    "dev_dependencies": {"build_runner": "^2.4.0", "freezed": "^2.5.0"},
                    "flutter": {"generate": True},
                }
            ),
            "l10n.yaml": "arb-dir: lib/l10n\n",
            "lib/main.dart": "void main() {}\n",
        },
    )
    app = by_path(tmp_path)["."]
    assert app.prepare_commands == [
        "flutter gen-l10n",
        "dart run build_runner build --delete-conflicting-outputs",
    ]


def test_committed_generated_dart_code_needs_no_build_runner(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "pubspec.yaml": "name: app\ndev_dependencies:\n  build_runner: ^2.4.0\n",
            "lib/model.g.dart": "// generated\n",
        },
    )
    assert by_path(tmp_path)["."].prepare_commands == []


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("DEBUG", "true"),
        ("DATABASE_URL", "sqlite:///factory-test.sqlite3"),
        ("REDIS_URL", "redis://localhost:6379/0"),
        ("STRIPE_API_KEY", PLACEHOLDER_VALUE),
        ("ALLOWED_HOSTS", "localhost,127.0.0.1,testserver"),
        ("PORT", "8000"),
    ],
)
def test_placeholder_values_come_from_the_name_alone(name: str, expected: str) -> None:
    assert placeholder_value(name) == expected


# ----- versions -------------------------------------------------------------------------------


NODE = VersionSpec(pin="node", default="22.23.4", allowed=["18", "20", "22.23.4", "24"])


@pytest.mark.parametrize(
    ("pin", "exact", "expected"),
    [
        (None, False, "22.23.4"),
        ("20.11.1", True, "20"),  # .nvmrc: the project runs on 20
        ("18", False, "22.23.4"),  # engines >=18: the default is new enough
        ("23", False, "24"),  # engines >=23: the oldest allowed that is new enough
        ("16", True, "18"),  # not allowed any more: the oldest allowed above it
    ],
)
def test_a_pin_becomes_an_allowed_version(pin: str | None, exact: bool, expected: str) -> None:
    assert choose(NODE, pin, exact=exact) == expected


def test_open_versions_take_an_exact_pin_as_it_is() -> None:
    flutter = VersionSpec(pin="flutter", default="3.32.6", match="exact")
    assert choose(flutter, "3.24.5", exact=True) == "3.24.5"
    assert choose(flutter, "3.10.0", exact=False) == "3.32.6"


def test_version_files_are_exact_and_manifests_are_floors() -> None:
    assert is_exact_source("web/.nvmrc")
    assert is_exact_source("gradle/wrapper/gradle-wrapper.properties")
    assert not is_exact_source("package.json")


def test_a_placeholder_without_a_version_is_refused() -> None:
    assert fill("node:{{node}}-slim", {"node": "20"}) == "node:20-slim"
    with pytest.raises(VersionError):
        fill("node:{{node}}-slim", {})


# ----- the plan ---------------------------------------------------------------------------------


def test_plan_installs_every_requirements_file_and_uses_the_default_image(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "backend/requirements/base.txt": "fastapi\n",
            "backend/requirements/dev.txt": "pytest\n",
            "backend/tests/test_x.py": "def test_x(): pass\n",
        },
    )
    plan = build_plan(detect_stack(tmp_path), get_registry())
    assert [s.command for s in plan.install_steps()] == [
        "pip install --user --no-compile -r requirements/base.txt",
        "pip install --user --no-compile -r requirements/dev.txt",
    ]
    assert {s.directory for s in plan.install_steps()} == {"backend"}
    assert plan.toolchains == ()
    assert plan.bundle is not None and plan.bundle.builtin


def test_plan_finds_the_bundle_carrying_every_toolchain(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "web/package.json": json.dumps({"scripts": {"test": "jest"}}),
            "web/package-lock.json": "{}",
            "api/requirements.txt": "django\n",
        },
    )
    plan = build_plan(detect_stack(tmp_path), get_registry())
    assert plan.toolchains == ("node-npm",)
    assert plan.exists and plan.bundle is not None and plan.bundle.id == "node-npm"
    web = plan.component_at("web/src")
    assert web is not None and web.path == "web"
    assert [s.command for s in web.install] == ["npm ci --no-audit --no-fund --ignore-scripts"]


def test_a_toolchain_the_registry_lacks_is_a_note_and_no_bundle(tmp_path: Path) -> None:
    write(tmp_path, {"go.mod": "module x\n\ngo 1.22\n"})
    plan = build_plan(detect_stack(tmp_path), get_registry())
    assert any("go" in note for note in plan.notes)


def test_bundle_ids_name_the_versions() -> None:
    assert bundle_id_for(["node-npm"], {}) == "node-npm"
    assert bundle_id_for(["node-npm", "python"], {"python": "3.11"}) == "node-npm-python-python3-11"
    assert find_bundle(get_registry(), ["node-npm"], {"node": "20"}) is None


# ----- drafting from the plan ---------------------------------------------------------------


def test_check_list_drafted_from_the_plan_has_installs_prepare_and_env(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "web/package.json": json.dumps(
                {"scripts": {"test": "jest"}, "dependencies": {"@prisma/client": "5"}}
            ),
            "web/package-lock.json": "{}",
            "web/schema.prisma": "// schema\n",
            "api/requirements.txt": "django\npytest-django\n",
            "api/manage.py": "os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'api.settings')\n",
            "api/.env.example": "SECRET_KEY=\n",
        },
    )
    plan = build_plan(detect_stack(tmp_path), get_registry())
    hints = [
        CommandHint(kind="test", command="npm test", source="x", directory="web"),
        CommandHint(kind="test", command="pytest", source="x", directory="api"),
    ]
    text = draft_yaml("group/app", hints, plan=plan)
    assert text is not None
    config = parse_validation_config(text, source="test")
    names = [c.name for c in config.checks]
    assert names[:3] == ["api-install", "web-install", "web-prepare"]
    install = config.checks[1]
    assert install.network == "proxy" and install.working_directory == "web"
    prepare = config.checks[2]
    assert prepare.network == "none" and is_setup_check(prepare)
    assert prepare.command == "npx prisma generate"
    api_test = next(c for c in config.checks if c.name == "api-test")
    assert api_test.env["DJANGO_SETTINGS_MODULE"] == "api.settings"
    assert api_test.env["SECRET_KEY"] == PLACEHOLDER_VALUE
    assert config.image == get_registry().bundles["node-npm"].image


def test_a_check_may_not_replace_the_sandbox_environment() -> None:
    from gtaf_factory.validation_engine.errors import ValidationConfigError

    bad = "version: 1\nchecks:\n  - name: test\n    command: pytest\n    env: {PATH: /evil}\n"
    with pytest.raises(ValidationConfigError):
        parse_validation_config(bad, source="test")


# ----- running the check list once ---------------------------------------------------------


CHECKS = """version: 1
image: ai-factory-node-npm:0.2.0
checks:
  - {name: web-install, command: npm ci, kind: install, network: proxy, stop_on_failure: true,
     working_directory: web}
  - {name: web-test, command: npm test, kind: test, working_directory: web,
     env: {NEXT_TELEMETRY_DISABLED: "1"}}
  - {name: web-lint, command: npx eslint ., kind: lint, required: false, working_directory: web}
"""


def _verify(main, install, present=True):  # type: ignore[no-untyped-def]
    from gtaf_factory.orchestrator.stacks.verify import verify_check_list
    from tests.stacks.test_verify import FakeDocker

    return verify_check_list(
        config_text=CHECKS,
        workspace=Path("."),
        docker=FakeDocker(present),
        runner=main,
        install_runner=install,
    )


def test_a_check_list_whose_tests_fail_on_their_own_still_works() -> None:
    from tests.validation_engine.support import FakeSandbox, sandbox_result

    main = FakeSandbox({"npm test": sandbox_result(SandboxStatus.FAILED, 1, stdout="1 failed")})
    install = FakeSandbox()
    outcome = _verify(main, install)
    assert outcome.ok
    assert outcome.repository_failures == ("npm test",)
    assert install.commands == ["npm ci"]
    test_spec = next(s for s in main.specs if s.command == ["npm", "test"])
    assert test_spec.env == {"NEXT_TELEMETRY_DISABLED": "1"}


def test_a_required_check_that_cannot_run_fails_the_check_list() -> None:
    from gtaf_factory.orchestrator.stacks.verify import TOOLCHAIN_MISSING
    from tests.validation_engine.support import FakeSandbox, sandbox_result

    main = FakeSandbox(
        {"npm test": sandbox_result(SandboxStatus.FAILED, 127, stderr="npm: not found")}
    )
    outcome = _verify(main, FakeSandbox())
    assert not outcome.ok and outcome.fault == TOOLCHAIN_MISSING


def test_an_advisory_check_that_cannot_run_does_not_fail_it() -> None:
    from tests.validation_engine.support import FakeSandbox, sandbox_result

    main = FakeSandbox({"npx eslint .": sandbox_result(SandboxStatus.FAILED, 127)})
    assert _verify(main, FakeSandbox()).ok


def test_a_missing_image_is_said_before_anything_runs() -> None:
    from gtaf_factory.orchestrator.stacks.verify import IMAGE_MISSING
    from tests.validation_engine.support import FakeSandbox

    main = FakeSandbox()
    outcome = _verify(main, FakeSandbox(), present=False)
    assert outcome.fault == IMAGE_MISSING and main.specs == []


def test_placeholder_values_pass_the_sandbox_credential_check_and_real_names_do_not() -> None:
    from gtaf_factory.policy_engine import load_policy
    from gtaf_factory.policy_engine.credentials import evaluate_sandbox_environment

    policy = load_policy().security.credentials
    assert evaluate_sandbox_environment(["SECRET_KEY"], policy)  # refused as it is
    assert not evaluate_sandbox_environment(["SECRET_KEY"], policy, placeholders=["SECRET_KEY"])


def test_a_build_check_on_the_proxy_is_not_a_setup_step() -> None:
    config = parse_validation_config(
        "checks:\n"
        "  - {name: install, command: npm ci, kind: install, network: proxy}\n"
        "  - {name: build, command: npm run build, kind: build, network: proxy}\n"
    )
    install, build = config.checks

    assert is_setup_check(install) and not is_setup_check(build)


def test_placeholders_never_name_a_variable_the_sandbox_refuses() -> None:
    from gtaf_factory.agents.stack.ecosystems import env_placeholders
    from gtaf_factory.policy_engine.credentials import sandbox_always_denied

    class _Ctx:
        def find_up(self, filename: str) -> tuple[str, str] | None:
            if filename != ".env.example":
                return None
            return (
                ".env.example",
                "DATABASE_URL=x\nDB_HOST=x\nPGPASSWORD=x\nGITLAB_TOKEN=x\nSECRET_KEY=x\nDEBUG=1\n",
            )

    env = env_placeholders(_Ctx())  # type: ignore[arg-type]
    assert set(env) == {"SECRET_KEY", "DEBUG"}
    assert not any(sandbox_always_denied(name) for name in env)


def test_a_check_list_drafted_from_an_older_plan_drops_refused_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile read before the sandbox refused DATABASE_* may still carry it in its plan."""
    from gtaf_factory.stacks.plan import EnvironmentPlan

    write(tmp_path, {"api/requirements.txt": "django\npytest-django\n"})
    plan = build_plan(detect_stack(tmp_path), get_registry())
    monkeypatch.setattr(
        EnvironmentPlan,
        "env_for",
        lambda self, directory: {"DATABASE_URL": "sqlite:///x", "SECRET_KEY": PLACEHOLDER_VALUE},
    )
    hints = [CommandHint(kind="test", command="pytest", source="x", directory="api")]
    text = draft_yaml("group/app", hints, plan=plan)
    assert text is not None
    config = parse_validation_config(text, source="test")
    for check in config.checks:
        assert "DATABASE_URL" not in check.env
    test = next(c for c in config.checks if c.kind == "test")
    assert test.env["SECRET_KEY"] == PLACEHOLDER_VALUE
