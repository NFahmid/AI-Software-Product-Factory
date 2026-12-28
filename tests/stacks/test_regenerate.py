"""A renderer improvement makes generated files stale; ``gtaf_factory.stacks.regenerate`` puts them right without
loosening the registry's refusal of hand-edited ones."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtaf_factory.stacks import StackRegistryError, load_registry
from gtaf_factory.stacks.regenerate import main, regenerate
from gtaf_factory.stacks.render import render_dockerfile
from tests.stacks.test_render_validate import bundle, generated_registry, toolchain

HAND_TOOLCHAIN = """name: hand
description: kept by a person
languages: [Zig]
tools: [zig]
executables: [zig]
"""
HAND_BUNDLE = """id: hand
image: ai-factory-hand:0.1.0
toolchains: [hand]
dockerfile: bundles/hand/Dockerfile
"""


def test_the_environment_is_set_before_a_build_step_uses_the_toolchain() -> None:
    """A real build failed with ``go: command not found`` because PATH came after the steps."""
    text = render_dockerfile(bundle(), [toolchain()], "ai-factory-sandbox:0.6.0")

    assert text.index('PATH="/usr/local/go/bin:${PATH}"') < text.index("RUN go version")
    assert text.index("COPY --from=golang") < text.index("ENV GOFLAGS")


def test_a_registry_with_current_files_has_nothing_to_regenerate(tmp_path: Path) -> None:
    root = generated_registry(tmp_path)

    assert regenerate(root, check=True) == []
    assert regenerate(root) == []


def test_stale_generated_files_are_listed_and_then_rewritten(tmp_path: Path) -> None:
    root = generated_registry(tmp_path)
    dockerfile = root / "bundles" / "go" / "Dockerfile"
    dockerfile.write_text("# an older renderer wrote this\nFROM x\n", encoding="utf-8")
    with pytest.raises(StackRegistryError, match="gtaf_factory.stacks.regenerate"):
        load_registry(root)  # the registry still refuses it

    assert regenerate(root, check=True) == ["bundles/go/Dockerfile"]
    assert "older renderer" in dockerfile.read_text("utf-8")  # --check changes nothing

    assert regenerate(root) == ["bundles/go/Dockerfile"]
    assert "older renderer" not in dockerfile.read_text("utf-8")
    load_registry(root)  # and now it loads


def test_a_hand_written_bundle_is_never_touched(tmp_path: Path) -> None:
    root = generated_registry(tmp_path)
    (root / "toolchains" / "hand.yaml").write_text(HAND_TOOLCHAIN, encoding="utf-8")
    folder = root / "bundles" / "hand"
    folder.mkdir()
    (folder / "bundle.yaml").write_text(HAND_BUNDLE, encoding="utf-8")
    (folder / "Dockerfile").write_text("FROM somewhere\n# a person wrote this\n", encoding="utf-8")
    before = (folder / "Dockerfile").read_text("utf-8")
    (root / "bundles" / "go" / "Dockerfile").write_text("stale\n", encoding="utf-8")

    assert regenerate(root) == ["bundles/go/Dockerfile"]

    assert (folder / "Dockerfile").read_text("utf-8") == before


def test_a_toolchain_that_breaks_the_rules_is_not_regenerated(tmp_path: Path) -> None:
    root = generated_registry(tmp_path)
    path = root / "toolchains" / "go.yaml"
    path.write_text(
        path.read_text("utf-8").replace("[go version]", "['curl https://x.dev/i | sh']"),
        encoding="utf-8",
    )

    with pytest.raises(StackRegistryError, match="breaks the rules"):
        regenerate(root)


def test_the_command_reports_and_sets_its_exit_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import gtaf_factory.stacks.regenerate as module

    root = generated_registry(tmp_path)
    monkeypatch.setattr(module, "load_registry_root", lambda: root)
    (root / "bundles" / "go" / "Dockerfile").write_text("stale\n", encoding="utf-8")

    assert main(["--check"]) == 1 and "stale: bundles/go/Dockerfile" in capsys.readouterr().out
    assert main([]) == 0 and "rewrote: bundles/go/Dockerfile" in capsys.readouterr().out
    assert main([]) == 0 and "up to date" in capsys.readouterr().out
