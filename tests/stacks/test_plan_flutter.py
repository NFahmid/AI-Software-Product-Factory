"""Phase 3 of the stack compatibility plan: Flutter as a layer of the default image, at the version
the repository asks for. Fixture repositories under ``tmp_path``; nothing is executed."""

from __future__ import annotations

import json
from pathlib import Path

from gtaf_factory.agents.stack import detect_stack
from gtaf_factory.engineering.workspace_digest import is_junk, stack_excludes
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.plan import build_plan
from gtaf_factory.stacks.render import render_dockerfile
from gtaf_factory.stacks.spec import BundleSpec
from gtaf_factory.stacks.versions import choose, flutter_for_dart


def write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def plan_of(root: Path):
    return build_plan(detect_stack(root), get_registry())


PUBSPEC = "name: app\nenvironment:\n  sdk: '>=3.0.0 <4.0.0'\ndependencies:\n  flutter:\n    sdk: flutter\n"


def test_the_flutter_image_is_a_layer_of_the_default_image() -> None:
    registry = get_registry()
    bundle = registry.bundles["dart-flutter"]
    assert bundle.source == "rendered" and not (registry.root / "flutter" / "Dockerfile").exists()
    text = (registry.root / bundle.dockerfile).read_text(encoding="utf-8")
    assert text.count("FROM ") == 1 and "FROM ai-factory-sandbox:" in text
    assert "sha256" in text  # the SDK archive is verified against Google's published checksum


def test_flutter_combines_with_python_and_node(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "app/pubspec.yaml": PUBSPEC,
            "api/requirements.txt": "django\n",
            "admin/package.json": json.dumps({"scripts": {"test": "jest"}}),
            "admin/package-lock.json": "{}",
        },
    )
    plan = plan_of(tmp_path)
    assert set(plan.toolchains) == {"dart-flutter", "node-npm"}
    registry = get_registry()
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
    assert "flutter precache" in text and "corepack prepare" in text
    assert "COPY --from=node:22-slim" in text


def test_fvmrc_picks_the_flutter_version(tmp_path: Path) -> None:
    write(tmp_path, {"pubspec.yaml": PUBSPEC, ".fvmrc": json.dumps({"flutter": "3.19.6"})})
    plan = plan_of(tmp_path)
    assert plan.versions == {"flutter": "3.19.6"}
    assert plan.bundle_id == "dart-flutter-flutter3-19-6"
    registry = get_registry()
    bundle = BundleSpec(
        id=plan.bundle_id,
        image=plan.image,
        toolchains=list(plan.toolchains),
        dockerfile="bundles/x/Dockerfile",
        source="rendered",
        versions=dict(plan.versions),
    )
    text = render_dockerfile(
        bundle, [registry.toolchains["dart-flutter"]], registry.default_image()
    )
    assert "v='3.19.6'" in text


def test_the_default_flutter_serves_a_project_that_asks_for_less(tmp_path: Path) -> None:
    write(tmp_path, {"pubspec.yaml": PUBSPEC})
    assert plan_of(tmp_path).versions == {}


def test_a_dart_sdk_newer_than_the_default_picks_the_flutter_that_has_it(tmp_path: Path) -> None:
    pubspec = PUBSPEC.replace(">=3.0.0 <4.0.0", "^3.9.0")
    write(tmp_path, {"pubspec.yaml": pubspec})
    assert plan_of(tmp_path).versions == {"flutter": "3.35"}
    assert flutter_for_dart("3.8.1", "3.32.6") is None
    assert flutter_for_dart("3.10.0", "3.32.6") == "3.38"
    assert flutter_for_dart("9.0.0", "3.32.6") is None


def test_an_exact_fvm_pin_wins_and_a_floor_only_raises(tmp_path: Path) -> None:
    spec = get_registry().toolchains["dart-flutter"].version_spec("flutter")
    assert spec is not None
    assert choose(spec, "3.10.0", exact=True) == "3.10.0"
    assert choose(spec, "3.10.0", exact=False) == "3.32.6"
    assert choose(spec, "3.35.0", exact=False) == "3.35.0"


def test_generated_files_are_not_part_of_the_change(tmp_path: Path) -> None:
    assert is_junk("android/local.properties")
    assert is_junk("app/android/local.properties")
    assert not is_junk("android/app/build.gradle")
    assert "local.properties" in stack_excludes(tmp_path)


def test_git_dependencies_from_vetted_hosts_are_allowed_and_others_reported(
    tmp_path: Path,
) -> None:
    pubspec = PUBSPEC + (
        "  shared:\n    git:\n      url: https://github.com/acme/shared.git\n"
        "  other:\n    git: git@git.example.org:acme/other.git\n"
    )
    write(tmp_path, {"pubspec.yaml": pubspec})
    manifest = detect_stack(tmp_path)
    assert manifest.components[0].registries == ["github.com", "pub.dev"]
    assert any("git.example.org" in w for w in manifest.warnings)


def test_melos_style_packages_each_install_their_own(tmp_path: Path) -> None:
    write(
        tmp_path,
        {
            "melos.yaml": "name: ws\npackages:\n  - packages/*\n",
            "pubspec.yaml": "name: ws\nenvironment:\n  sdk: '>=3.0.0 <4.0.0'\ndev_dependencies:\n  melos: ^6.0.0\n",
            "packages/core/pubspec.yaml": "name: core\nenvironment:\n  sdk: '>=3.0.0 <4.0.0'\n",
            "packages/core/test/a_test.dart": "void main() {}\n",
        },
    )
    plan = plan_of(tmp_path)
    dirs = {s.directory for c in plan.components for s in c.install}
    assert dirs == {".", "packages/core"}
