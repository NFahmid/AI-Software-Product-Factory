"""Phase 1 of the stack compatibility plan: JavaScript / TypeScript on every package manager.
Fixture repositories under ``tmp_path``; nothing is executed and no image is built."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gtaf_factory.agents.stack import detect_stack
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.plan import build_plan
from gtaf_factory.stacks.render import render_dockerfile


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def plan_of(root: Path):
    return build_plan(detect_stack(root), get_registry())


def installs(plan) -> list[tuple[str, str]]:
    return [(s.directory, s.command) for c in plan.components for s in c.install]


PKG = json.dumps({"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^2"}})


@pytest.mark.parametrize(
    ("lock", "expected"),
    [
        ("package-lock.json", "npm ci --no-audit --no-fund --ignore-scripts"),
        ("pnpm-lock.yaml", "pnpm install --frozen-lockfile --ignore-scripts"),
        ("yarn.lock", "yarn install --frozen-lockfile --ignore-scripts"),
        ("bun.lock", "bun install --frozen-lockfile --ignore-scripts"),
    ],
)
def test_each_package_manager_gets_its_own_locked_install(
    tmp_path: Path, lock: str, expected: str
) -> None:
    write(tmp_path, {"package.json": PKG, lock: "x\n"})
    plan = plan_of(tmp_path)
    assert installs(plan) == [(".", expected)]
    assert plan.toolchains == ("node-npm",)
    assert plan.versions == {}  # the default image versions do


@pytest.mark.parametrize(
    ("manager", "expected"),
    [
        ("pnpm", "pnpm install --no-frozen-lockfile --ignore-scripts"),
        ("yarn", "yarn install --no-lockfile --ignore-scripts"),
    ],
)
def test_no_lock_file_means_a_plain_install(tmp_path: Path, manager: str, expected: str) -> None:
    package = {"scripts": {"test": "jest"}, "packageManager": f"{manager}@1.22.22"}
    write(tmp_path, {"package.json": json.dumps(package)})
    assert installs(plan_of(tmp_path)) == [(".", expected)]


def test_yarn_berry_is_told_apart_by_its_pinned_release(tmp_path: Path) -> None:
    package = {"scripts": {"test": "jest"}, "packageManager": "yarn@4.5.0"}
    write(
        tmp_path, {"package.json": json.dumps(package), "yarn.lock": "__metadata:\n  version: 8\n"}
    )
    plan = plan_of(tmp_path)
    assert installs(plan) == [(".", "yarn install --immutable --mode=skip-build")]
    assert plan.versions["yarn"] == "4.5.0"  # the repository's exact release is prepared


def test_yarn_berry_without_a_package_manager_field(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "package.json": PKG,
            "yarn.lock": "__metadata:\n  version: 6\n",
            ".yarnrc.yml": "nodeLinker: node-modules\n",
        },
    )
    plan = plan_of(tmp_path)
    assert installs(plan) == [(".", "yarn install --immutable --mode=skip-build")]
    assert plan.versions["yarn"].startswith("4.")


def test_pinned_package_manager_is_exact_but_engines_are_a_floor(tmp_path: Path) -> None:
    package = {
        "scripts": {"test": "jest"},
        "packageManager": "pnpm@8.15.4",
        "engines": {"node": ">=18"},
    }
    write(tmp_path, {"package.json": json.dumps(package), "pnpm-lock.yaml": "x\n"})
    plan = plan_of(tmp_path)
    assert plan.versions == {"pnpm": "8.15.4"}  # node >=18 is satisfied by the default 22


def test_node_pin_from_nvmrc_builds_that_major(tmp_path: Path) -> None:
    write(tmp_path, {"package.json": PKG, "package-lock.json": "{}", ".nvmrc": "v18.19.0\n"})
    plan = plan_of(tmp_path)
    assert plan.versions == {"node": "18"}
    assert plan.bundle_id == "node-npm-node18"
    registry = get_registry()
    from gtaf_factory.stacks.spec import BundleSpec

    bundle = BundleSpec(
        id=plan.bundle_id,
        image=plan.image,
        toolchains=list(plan.toolchains),
        dockerfile="bundles/x/Dockerfile",
        source="rendered",
        versions=dict(plan.versions),
    )
    text = render_dockerfile(
        bundle, [registry.toolchains[n] for n in plan.toolchains], registry.default_image()
    )
    assert "COPY --from=node:18-slim /usr/local/bin/node" in text
    assert "node:22-slim" not in text


def test_pnpm_workspace_installs_once_at_the_root(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "package.json": json.dumps({"private": True, "packageManager": "pnpm@9.1.0"}),
            "pnpm-workspace.yaml": "packages:\n  - 'apps/*'\n  - 'packages/*'\n",
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            "apps/web/package.json": json.dumps(
                {"name": "web", "scripts": {"test": "vitest run", "lint": "eslint ."}}
            ),
            "packages/ui/package.json": json.dumps(
                {"name": "ui", "scripts": {"test": "vitest run"}}
            ),
        },
    )
    plan = plan_of(tmp_path)
    assert installs(plan) == [(".", "pnpm install --frozen-lockfile --ignore-scripts")]
    checks = {c.path: [s.command for s in c.checks] for c in plan.components}
    assert "pnpm test" in checks["apps/web"]
    assert "pnpm run lint" in checks["apps/web"]


def test_app_under_a_tooling_package_json_is_not_hidden(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "package.json": json.dumps({"private": True, "devDependencies": {"prettier": "3"}}),
            "apps/web/package.json": json.dumps(
                {"dependencies": {"next": "14", "react": "18"}, "scripts": {"test": "jest"}}
            ),
            "apps/web/package-lock.json": "{}",
        },
    )
    plan = plan_of(tmp_path)
    assert ("apps/web", "npm ci --no-audit --no-fund --ignore-scripts") in installs(plan)
    web = next(c for c in plan.components if c.path == "apps/web")
    assert web.framework == "next"
    assert web.env["NEXT_TELEMETRY_DISABLED"] == "1"


def test_typescript_without_a_script_gets_tsc_and_prisma_is_generated(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "package.json": json.dumps(
                {
                    "dependencies": {"@prisma/client": "5"},
                    "devDependencies": {"typescript": "5", "prisma": "5"},
                    "scripts": {"test": "jest"},
                }
            ),
            "pnpm-lock.yaml": "x\n",
            "tsconfig.json": "{}",
            "prisma/schema.prisma": "generator client {}\n",
        },
    )
    component = plan_of(tmp_path).components[0]
    assert [s.command for s in component.checks if s.kind == "typecheck"] == [
        "pnpm exec tsc --noEmit"
    ]
    assert [s.command for s in component.prepare] == ["pnpm exec prisma generate"]


def test_node_toolchain_allows_every_package_manager_to_run() -> None:
    registry = get_registry()
    for tool in ("npm", "pnpm", "yarn", "bun", "bunx", "npx"):
        assert tool in registry.executables()


def test_the_node_image_renders_with_every_manager_prepared() -> None:
    registry = get_registry()
    bundle = registry.bundles["node-npm"]
    text = (registry.root / bundle.dockerfile).read_text(encoding="utf-8")
    for needle in ("corepack prepare pnpm@", "corepack prepare yarn@", "bun@", 'CI="true"'):
        assert needle in text
