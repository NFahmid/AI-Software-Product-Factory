"""What a repository needs against what the sandbox has: covered, compose, draft or blocked."""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType

from gtaf_factory.agents.stack.detect import detect_stack
from gtaf_factory.schemas.stack import StackComponent, StackManifest
from gtaf_factory.stacks import get_registry, load_registry
from gtaf_factory.stacks.coverage import bundle_id_for, plan_coverage
from gtaf_factory.stacks.registry import Registry
from tests.stacks.test_proposal import go_bundle, go_toolchain


def manifest(*toolchains: str, device: bool = False) -> StackManifest:
    languages = {
        "node": ("javascript", "npm"),
        "python": ("python", "pip"),
        "go": ("go", "go"),
        "rust": ("rust", "cargo"),
        "dart-flutter": ("dart", "pub"),
    }
    components = [
        StackComponent(
            path=f"part-{i}",
            language=languages[t][0],
            toolchain=t,
            package_manager=languages[t][1],
            needs_device_sdk=device and t == "dart-flutter",
        )
        for i, t in enumerate(toolchains)
    ]
    return StackManifest(components=components, toolchains=sorted(set(toolchains)))


def registry_with_go(tmp_path: Path):  # type: ignore[no-untyped-def]
    """The shipped registry plus the generated Go bundle."""
    import shutil

    from gtaf_factory.stacks.proposal import apply_files, build_files

    root = tmp_path / "sandbox"
    real = get_registry().root
    shutil.copytree(real / "toolchains", root / "toolchains")
    shutil.copytree(real / "bundles", root / "bundles")
    shutil.copytree(real / "flutter", root / "flutter")
    for name in ("Dockerfile", "build_image.sh"):
        shutil.copy(real / name, root / name)
    apply_files(root, build_files(go_bundle(), [go_toolchain()], "ai-factory-sandbox:0.6.0"))
    return load_registry(root)


def test_python_and_node_are_in_the_default_image_so_nothing_is_added() -> None:
    plan = plan_coverage(manifest("node", "python"), get_registry())

    assert plan.status == "covered" and plan.needed == ()
    assert plan.bundle is not None and plan.bundle.id == "default"
    assert not plan.needs_new_files


def test_flutter_is_covered_by_its_own_image() -> None:
    plan = plan_coverage(manifest("dart-flutter", "python"), get_registry())

    assert plan.status == "covered" and plan.bundle is not None
    assert plan.bundle.id == "dart-flutter" and plan.needed == ("dart-flutter",)


def test_an_unknown_toolchain_must_be_drafted_and_gets_its_own_bundle() -> None:
    plan = plan_coverage(manifest("go", "node"), get_registry())

    assert plan.status == "draft" and plan.missing == ("go",)
    assert plan.new_bundle_id == "go" and plan.new_image == "ai-factory-go:0.1.0"
    assert plan.needs_new_files and plan.bundle is None


def test_known_toolchains_that_no_single_image_has_are_composed_without_a_model(
    tmp_path: Path,
) -> None:
    registry = registry_with_go(tmp_path)

    plan = plan_coverage(manifest("go", "node"), registry)
    assert plan.status == "covered" and plan.bundle is not None and plan.bundle.id == "go"

    # Go with a second generated toolchain that has a layer: compose them.
    rust = go_toolchain(
        name="rust",
        languages=["Rust"],
        tools=["cargo"],
        executables=["cargo"],
        install=None,
        registries=[],
        junk_dirs=[],
    )
    assert rust.layer is not None
    from gtaf_factory.stacks.proposal import apply_files, build_files
    from gtaf_factory.stacks.spec import BundleSpec

    bundle = BundleSpec.model_validate(
        {
            "id": "rust",
            "image": "ai-factory-rust:0.1.0",
            "toolchains": ["rust"],
            "dockerfile": "bundles/rust/Dockerfile",
            "build_script": "bundles/rust/build_image.sh",
            "source": "rendered",
        }
    )
    apply_files(registry.root, build_files(bundle, [rust], "ai-factory-sandbox:0.6.0"))
    registry = load_registry(registry.root)

    plan = plan_coverage(manifest("go", "rust"), registry)

    assert plan.status == "compose" and plan.missing == ()
    assert plan.new_bundle_id == "go-rust" and plan.new_image == "ai-factory-go-rust:0.1.0"


def test_a_hand_maintained_toolchain_cannot_be_combined_with_another() -> None:
    registry = get_registry()
    by_hand = registry.toolchains["dart-flutter"].model_copy(update={"layer": None, "versions": []})
    patched = Registry(
        registry.root,
        MappingProxyType({**registry.toolchains, "dart-flutter": by_hand}),
        registry.bundles,
    )
    plan = plan_coverage(manifest("dart-flutter", "go"), patched)

    assert plan.status == "blocked" and plan.missing == ("go",)
    assert any("dart-flutter is maintained by hand" in n for n in plan.notes)
    assert plan.new_bundle_id is None


def test_a_component_that_needs_a_device_sdk_is_noted() -> None:
    plan = plan_coverage(manifest("dart-flutter", device=True), get_registry())

    assert plan.status == "covered"
    assert any("device or platform SDK" in n for n in plan.notes)


def test_bundle_ids_are_stable_and_bounded() -> None:
    assert bundle_id_for(["rust", "go"]) == "go-rust"
    assert bundle_id_for(["go"]) == "go"
    long = bundle_id_for([f"toolchain-number-{i}" for i in range(5)])
    assert long.startswith("stack-") and len(long) <= 40
    assert long == bundle_id_for([f"toolchain-number-{i}" for i in reversed(range(5))])


def test_a_real_repository_is_planned_from_its_detected_manifest(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text(
        '{"name": "web", "dependencies": {"react": "18.0.0"}}', encoding="utf-8"
    )
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "go.mod").write_text(
        "module example.com/api\n\ngo 1.23\n", encoding="utf-8"
    )

    plan = plan_coverage(detect_stack(tmp_path), get_registry())

    assert plan.status == "draft" and plan.missing == ("go",)
    assert plan.needed == ("go", "node-npm")  # the React frontend needs npm
