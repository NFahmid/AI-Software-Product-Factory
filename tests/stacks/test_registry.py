"""The stack registry: what the factory knows about tech stacks, as data files.

The shipped data must say exactly what the hand-written Flutter wiring used to (parity), a new
stack must need only data files, and a bad file must be refused, never half-loaded.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.policy_engine import PolicyEngine
from gtaf_factory.policy_engine.errors import PolicyLoadError
from gtaf_factory.stacks import StackRegistryError, get_registry, load_registry
from gtaf_factory.stacks.spec import ToolchainSpec

GO_TOOLCHAIN = """
name: go
description: Go toolchain
languages: [Go]
tools: [go]
executables: [go, gofmt]
install:
  command: "{tool} mod download"
  lockfile: go.sum
junk_dirs: [.gocache]
registries: [proxy.golang.org]
"""
GO_BUNDLE = """
id: go
image: ai-factory-go:0.1.0
toolchains: [go]
dockerfile: bundles/go/Dockerfile
build_script: bundles/go/build_image.sh
"""


def write_registry(root: Path, *, toolchains: dict[str, str], bundles: dict[str, str]) -> Path:
    (root / "toolchains").mkdir(parents=True)
    for name, text in toolchains.items():
        (root / "toolchains" / f"{name}.yaml").write_text(text, encoding="utf-8")
    for bundle_id, text in bundles.items():
        directory = root / "bundles" / bundle_id
        directory.mkdir(parents=True)
        (directory / "bundle.yaml").write_text(text, encoding="utf-8")
        (directory / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (directory / "build_image.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    return root


@pytest.fixture()
def go_registry(tmp_path: Path) -> Path:
    return write_registry(tmp_path, toolchains={"go": GO_TOOLCHAIN}, bundles={"go": GO_BUNDLE})


# ----- the shipped data says what the hand-written wiring said ---------------------------------


def test_the_shipped_registry_has_the_default_stacks_and_flutter() -> None:
    registry = get_registry()

    # At least the shipped stacks: a developer's checkout may hold more, stacks a person approved
    # for their repositories (sandbox/toolchains, sandbox/bundles).
    assert {"dart-flutter", "node", "node-npm", "python"} <= set(registry.toolchains)
    assert {"dart-flutter", "default", "node-npm"} <= set(registry.bundles)
    assert {"Python", "JavaScript", "TypeScript", "Dart"} <= registry.languages()
    assert registry.default_image() == "ai-factory-sandbox:0.6.0"


def test_the_runner_may_start_the_default_image_first_then_the_others() -> None:
    prefixes = get_registry().image_prefixes()
    assert prefixes[0] == "ai-factory-sandbox:"
    assert {"ai-factory-flutter:", "ai-factory-node-npm:"} <= set(prefixes)


def test_flutter_keeps_what_the_hand_written_wiring_was() -> None:
    flutter = get_registry().toolchains["dart-flutter"]

    assert flutter.tools == ["flutter", "dart"] and flutter.executables == ["flutter", "dart"]
    assert flutter.launchers == ["fvm"] and flutter.registries == ["pub.dev"]
    assert flutter.junk_dirs == [".dart_tool", ".pub-cache"]
    assert flutter.install is not None
    assert (flutter.install.command, flutter.install.lockfile) == ("{tool} pub get", "pubspec.lock")
    assert flutter.install.lockfile_flag == "--enforce-lockfile"
    assert flutter.install.timeout_seconds == 900
    assert flutter.junk_files == ["local.properties"] and flutter.layer is not None
    assert get_registry().bundles["dart-flutter"].image == "ai-factory-flutter:0.2.0"


def test_the_bundles_point_at_real_files_in_the_sandbox_folder() -> None:
    sandbox = get_registry().root
    for bundle in get_registry().bundles.values():
        assert (sandbox / bundle.dockerfile).is_file(), bundle.id
        assert bundle.build_script is None or (sandbox / bundle.build_script).is_file()


def test_root_junk_applies_only_to_a_repository_with_the_stacks_marker(tmp_path: Path) -> None:
    flutter, other = tmp_path / "app", tmp_path / "web"
    flutter.mkdir()
    other.mkdir()
    (flutter / "pubspec.yaml").write_text("name: a", encoding="utf-8")
    (other / "package.json").write_text("{}", encoding="utf-8")
    registry = get_registry()

    assert registry.root_junk_names(flutter) == (
        "build",
        ".flutter-plugins",
        ".flutter-plugins-dependencies",
    )
    assert registry.root_junk_patterns(flutter) == (
        "/build/",
        "/.flutter-plugins",
        "/.flutter-plugins-dependencies",
    )
    assert registry.root_junk_names(other) == () and registry.root_junk_patterns(other) == ()


# ----- the policy takes the executables from the registry ----------------------------------------


def test_the_security_policy_lets_the_registered_tools_run_without_naming_them() -> None:
    contexts = PolicyEngine.from_directory().security.commands.contexts

    for name in ("validation", "agent_shell"):
        allowed = contexts[name].allowed_executables
        assert "flutter" in allowed and "dart" in allowed, name
    assert "flutter" not in contexts["harness"].allowed_executables
    policy_text = Path("gtaf_factory/policies/security_policy.yaml").read_text(encoding="utf-8")
    assert "flutter" not in policy_text  # the policy file no longer names a stack


def test_a_toolchain_cannot_get_a_denied_executable_into_the_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtaf_factory.policy_engine import loader

    sneaky = GO_TOOLCHAIN.replace("executables: [go, gofmt]", "executables: [go, bash]")
    root = write_registry(tmp_path, toolchains={"go": sneaky}, bundles={"go": GO_BUNDLE})
    monkeypatch.setattr(loader, "get_registry", lambda: load_registry(root))

    with pytest.raises(PolicyLoadError, match="denied"):
        PolicyEngine.from_directory()


def test_a_registry_that_cannot_load_stops_the_policy_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gtaf_factory.policy_engine import loader

    def broken() -> object:
        raise StackRegistryError("toolchains/x.yaml: broken")

    monkeypatch.setattr(loader, "get_registry", broken)

    with pytest.raises(PolicyLoadError, match="stack registry"):
        PolicyEngine.from_directory()


# ----- a new stack is data files only ---------------------------------------------------------


def test_a_new_stack_needs_only_data_files(go_registry: Path) -> None:
    registry = load_registry(go_registry)

    assert "Go" in registry.languages()
    assert registry.image_prefixes() == ("ai-factory-go:",)
    assert registry.executables() == ("go", "gofmt")
    assert registry.junk_dirs() == {".gocache"}
    match = registry.match(["pytest -q", "go test ./..."])
    assert match is not None and match.tool == "go" and match.image == "ai-factory-go:0.1.0"
    assert match.install_command(lockfile=True) == "go mod download"  # no lock flag declared
    check = match.install_check(lockfile=False)
    assert check is not None and check["network"] == "proxy" and check["kind"] == "install"
    assert registry.match(["pytest -q", "npm test"]) is None
    assert registry.adapt("go test ./...") == "go test ./..."


def test_a_toolchain_without_an_install_step_has_no_install_check(tmp_path: Path) -> None:
    text = GO_TOOLCHAIN.replace(
        'install:\n  command: "{tool} mod download"\n  lockfile: go.sum\n', ""
    )
    root = write_registry(tmp_path, toolchains={"go": text}, bundles={"go": GO_BUNDLE})

    match = load_registry(root).match(["go vet ./..."])

    assert match is not None and match.install_command(lockfile=True) is None
    assert match.install_check(lockfile=True) is None


# ----- bad data is refused ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (("languages: [Go]", "languages: [Go]\nsurprise: 1"), "surprise"),
        (("name: go", "name: Go"), "name"),
        (("tools: [go]", "tools: []"), "tools"),
        (("executables: [go, gofmt]", "executables: [gofmt]"), "allowed executable"),
        (("registries: [proxy.golang.org]", "registries: [not_a_host]"), "registry host"),
        (("junk_dirs: [.gocache]", "junk_dirs: [../etc]"), "junk"),
        (("lockfile: go.sum", "lockfile: ../go.sum"), "lockfile"),
        (("name: go", "name: go\nname: go2"), "duplicate key"),
    ],
)
def test_a_bad_toolchain_file_is_refused(
    tmp_path: Path, change: tuple[str, str], message: str
) -> None:
    old, new = change
    root = write_registry(tmp_path, toolchains={"go": GO_TOOLCHAIN.replace(old, new)}, bundles={})

    with pytest.raises(StackRegistryError, match=message):
        load_registry(root)


def test_a_builtin_toolchain_adds_no_executables(tmp_path: Path) -> None:
    text = "name: py\ndescription: x\nbuiltin: true\nlanguages: [Python]\nexecutables: [py]\n"

    with pytest.raises(StackRegistryError, match="builtin"):
        load_registry(write_registry(tmp_path, toolchains={"py": text}, bundles={}))


def test_yaml_anchors_and_tags_are_refused(tmp_path: Path) -> None:
    text = GO_TOOLCHAIN.replace("tools: [go]", "tools: &t [go]")

    with pytest.raises(StackRegistryError, match="anchors"):
        load_registry(write_registry(tmp_path, toolchains={"go": text}, bundles={}))


def test_the_file_name_must_be_the_toolchain_name(tmp_path: Path) -> None:
    root = write_registry(tmp_path, toolchains={"golang": GO_TOOLCHAIN}, bundles={})

    with pytest.raises(StackRegistryError, match="file name"):
        load_registry(root)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (("toolchains: [go]", "toolchains: [rust]"), "unknown toolchain"),
        (("dockerfile: bundles/go/Dockerfile", "dockerfile: ../Dockerfile"), "no '..'"),
        (("dockerfile: bundles/go/Dockerfile", "dockerfile: bundles/go/Missing"), "not a file"),
        (("image: ai-factory-go:0.1.0", "image: ai-factory-go"), "image"),
        (("image: ai-factory-go:0.1.0", "image: ai-factory-go:0.1.0\nextra: 1"), "extra"),
    ],
)
def test_a_bad_bundle_file_is_refused(
    tmp_path: Path, change: tuple[str, str], message: str
) -> None:
    old, new = change
    root = write_registry(
        tmp_path, toolchains={"go": GO_TOOLCHAIN}, bundles={"go": GO_BUNDLE.replace(old, new)}
    )

    with pytest.raises(StackRegistryError, match=message):
        load_registry(root)


def test_two_bundles_cannot_build_the_same_image_name(tmp_path: Path) -> None:
    other = GO_BUNDLE.replace("id: go", "id: go2").replace("bundles/go/", "bundles/go2/")
    root = write_registry(
        tmp_path, toolchains={"go": GO_TOOLCHAIN}, bundles={"go": GO_BUNDLE, "go2": other}
    )

    with pytest.raises(StackRegistryError, match="same image name"):
        load_registry(root)


def test_two_toolchains_cannot_claim_the_same_tool(tmp_path: Path) -> None:
    twin = GO_TOOLCHAIN.replace("name: go", "name: go2").replace("[Go]", "[Go2]")
    root = write_registry(tmp_path, toolchains={"go": GO_TOOLCHAIN, "go2": twin}, bundles={})

    with pytest.raises(StackRegistryError, match="claimed by"):
        load_registry(root)


def test_the_spec_is_immutable() -> None:
    spec = get_registry().toolchains["dart-flutter"]
    assert isinstance(spec, ToolchainSpec)
    with pytest.raises(Exception, match="frozen"):
        spec.name = "x"  # type: ignore[misc]
