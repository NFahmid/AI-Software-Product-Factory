"""Working out and running the build of a sandbox image, for any stack in the registry.

Real: the registry types and the planner. Fake: Docker (a stand-in process object); nothing here
builds an image.
"""

from __future__ import annotations

import io
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from gtaf_factory.orchestrator.stacks.images import (
    ImageBuild,
    ImageNotBuildableError,
    build_image,
    plan_builds,
)
from gtaf_factory.stacks import get_registry
from gtaf_factory.stacks.registry import Registry
from gtaf_factory.stacks.spec import BundleSpec

DEFAULT = "ai-factory-sandbox:0.6.0"
GO = "ai-factory-go:0.1.0"


def _bundle(bundle_id: str, image: str, dockerfile: str, *, builtin: bool = False) -> BundleSpec:
    return BundleSpec(
        id=bundle_id,
        image=image,
        toolchains=["x"],
        builtin=builtin,
        dockerfile=dockerfile,
    )


@pytest.fixture()
def registry(tmp_path: Path) -> Registry:
    """The default image, a hand-written bundle and a generated one layered on the default."""
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-slim\n", encoding="utf-8")
    (tmp_path / "flutter").mkdir()
    (tmp_path / "flutter" / "Dockerfile").write_text("FROM debian:bookworm\n", encoding="utf-8")
    (tmp_path / "bundles" / "go").mkdir(parents=True)
    (tmp_path / "bundles" / "go" / "Dockerfile").write_text(
        f"FROM {DEFAULT}\nRUN true\n", encoding="utf-8"
    )
    bundles = {
        "default": _bundle("default", DEFAULT, "Dockerfile", builtin=True),
        "dart-flutter": _bundle("dart-flutter", "ai-factory-flutter:0.2.0", "flutter/Dockerfile"),
        "go": _bundle("go", GO, "bundles/go/Dockerfile"),
    }
    return Registry(tmp_path, MappingProxyType({}), MappingProxyType(bundles))


def test_an_image_that_exists_needs_no_build(registry: Registry) -> None:
    assert plan_builds(GO, registry, lambda image: True) == []


def test_a_missing_hand_written_image_builds_alone(registry: Registry) -> None:
    plan = plan_builds("ai-factory-flutter:0.2.0", registry, lambda image: False)

    assert [b.image for b in plan] == ["ai-factory-flutter:0.2.0"]
    assert plan[0].context == registry.root / "flutter"  # only the Dockerfile's folder


def test_a_generated_image_builds_the_default_image_it_is_layered_on_first(
    registry: Registry,
) -> None:
    plan = plan_builds(GO, registry, lambda image: False)

    assert [b.image for b in plan] == [DEFAULT, GO]


def test_only_the_missing_part_of_the_chain_is_built(registry: Registry) -> None:
    plan = plan_builds(GO, registry, lambda image: image == DEFAULT)

    assert [b.image for b in plan] == [GO]


def test_another_tag_of_a_known_image_uses_that_bundle(registry: Registry) -> None:
    plan = plan_builds("ai-factory-go:0.2.0", registry, lambda image: image == DEFAULT)

    assert plan[0].image == "ai-factory-go:0.2.0" and plan[0].bundle_id == "go"
    assert "SANDBOX_VERSION=0.2.0" in plan[0].command()


def test_an_image_no_bundle_builds_is_refused_with_a_reason(registry: Registry) -> None:
    with pytest.raises(ImageNotBuildableError) as raised:
        plan_builds("someone/else:1", registry, lambda image: False)

    assert "not an image this tool knows how to build" in raised.value.reason


def test_a_bundle_whose_dockerfile_is_gone_is_refused(registry: Registry) -> None:
    (registry.root / "bundles" / "go" / "Dockerfile").unlink()

    with pytest.raises(ImageNotBuildableError, match="Dockerfile of bundle 'go' is missing"):
        plan_builds(GO, registry, lambda image: image == DEFAULT)


def test_the_build_command_is_an_argument_list_like_the_build_script(registry: Registry) -> None:
    build = plan_builds(GO, registry, lambda image: image == DEFAULT)[0]

    command = build.command("docker")

    assert command[:2] == ["docker", "build"]
    assert command[command.index("--tag") + 1] == GO
    assert command[command.index("--file") + 1] == str(build.dockerfile)
    assert command[-1] == str(build.context)


def test_every_bundle_the_factory_ships_can_be_planned() -> None:
    """The real registry: each shipped image resolves to a Dockerfile that exists."""
    registry = get_registry()
    for bundle in registry.bundles.values():
        plan = plan_builds(bundle.image, registry, lambda image: False)
        assert plan[-1].image == bundle.image and plan[-1].dockerfile.is_file()


class FakeProcess:
    def __init__(self, lines: list[str], returncode: int) -> None:
        self.stdout = io.StringIO("".join(f"{line}\n" for line in lines))
        self._returncode = returncode
        self.killed = False

    def wait(self) -> int:
        return self._returncode

    def kill(self) -> None:
        self.killed = True


def _build() -> ImageBuild:
    return ImageBuild(GO, "go", Path("/s/Dockerfile"), Path("/s"))


def test_output_is_streamed_and_a_successful_build_is_ok() -> None:
    seen: list[str] = []

    def run(command: list[str], **kwargs: Any) -> FakeProcess:
        assert kwargs["stdin"] is not None
        return FakeProcess(["#1 step", "", "#2 done"], 0)

    outcome = build_image(_build(), on_line=seen.append, run=run)  # type: ignore[arg-type]

    assert outcome.ok and seen == ["#1 step", "#2 done"]


def test_a_failed_build_reports_the_end_of_its_output() -> None:
    lines = [f"line {i}" for i in range(100)]

    outcome = build_image(_build(), run=lambda c, **k: FakeProcess(lines, 1))  # type: ignore[arg-type]

    assert not outcome.ok and outcome.returncode == 1
    assert outcome.tail[-1] == "line 99" and len(outcome.tail) == 40


def test_docker_missing_is_an_outcome_not_an_exception() -> None:
    def run(command: list[str], **kwargs: Any) -> FakeProcess:
        raise FileNotFoundError("docker")

    outcome = build_image(_build(), run=run)  # type: ignore[arg-type]

    assert not outcome.ok and "could not start docker" in outcome.tail[0]


def test_an_interrupt_stops_the_build_and_propagates() -> None:
    process = FakeProcess(["x"], 0)

    def on_line(line: str) -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        build_image(_build(), on_line=on_line, run=lambda c, **k: process)  # type: ignore[arg-type]

    assert process.killed


# ----- the package-cache volume ----------------------------------------------------------------

CACHE_INFO = {"Config": {"Labels": {"ai-factory.sandbox.cache": "pub:/cache/pub:PUB_CACHE"}}}


class Recorder:
    def __init__(self, returncode: int = 0, stderr: str = "") -> None:
        self.commands: list[list[str]] = []
        self._result = (returncode, stderr)

    def __call__(self, command: list[str], **kwargs: Any) -> Any:
        from types import SimpleNamespace

        self.commands.append(command)
        return SimpleNamespace(returncode=self._result[0], stderr=self._result[1], stdout="")


def test_the_cache_is_opened_when_the_runner_uses_the_host_uid() -> None:
    from gtaf_factory.orchestrator.stacks.images import prepare_cache_volume

    run = Recorder()

    problem = prepare_cache_volume("img:1", CACHE_INFO, (1000, 1000), run=run)  # type: ignore[arg-type]

    assert problem is None and len(run.commands) == 1
    command = run.commands[0]
    assert command[command.index("--user") + 1] == "10001:10001"  # the volume's owner, not root
    assert "source=ai-factory-cache-pub,target=/cache/pub" in command[command.index("--mount") + 1]
    assert command[-2:] == ["1777", "/cache/pub"] and "--network" in command


@pytest.mark.parametrize("run_ids", [(10001, 10001)])
def test_nothing_is_done_where_the_runner_already_uses_the_images_user(
    run_ids: tuple[int, int],
) -> None:
    """Windows (and root) start containers as 10001: that setup is left exactly as it was."""
    from gtaf_factory.orchestrator.stacks.images import prepare_cache_volume

    run = Recorder()

    assert prepare_cache_volume("img:1", CACHE_INFO, run_ids, run=run) is None  # type: ignore[arg-type]
    assert run.commands == []


def test_an_image_without_a_cache_label_needs_nothing() -> None:
    from gtaf_factory.orchestrator.stacks.images import prepare_cache_volume

    run = Recorder()

    assert prepare_cache_volume("img:1", {"Config": {"Labels": {}}}, (1000, 1000), run=run) is None  # type: ignore[arg-type]
    assert prepare_cache_volume("img:1", None, (1000, 1000), run=run) is None  # type: ignore[arg-type]
    assert run.commands == []


def test_a_failed_preparation_is_reported_not_raised() -> None:
    from gtaf_factory.orchestrator.stacks.images import prepare_cache_volume

    problem = prepare_cache_volume(
        "img:1",
        CACHE_INFO,
        (1000, 1000),
        run=Recorder(1, "chmod: operation not permitted"),  # type: ignore[arg-type]
    )

    assert problem is not None and "operation not permitted" in problem


# ----- an image older than its Dockerfile is rebuilt -----------------------------------------


def _labelled(registry: Registry, image: str, bundle_id: str, *, current: bool) -> dict[str, Any]:
    from gtaf_factory.orchestrator.stacks.images import FINGERPRINT_LABEL, dockerfile_fingerprint

    bundle = registry.bundles[bundle_id]
    fingerprint = dockerfile_fingerprint(registry.root / bundle.dockerfile)
    return {"Config": {"Labels": {FINGERPRINT_LABEL: fingerprint if current else "0" * 64}}}


def _generated(registry: Registry) -> Registry:
    go = registry.bundles["go"].model_copy(update={"source": "rendered"})
    return Registry(
        registry.root, registry.toolchains, MappingProxyType({**registry.bundles, "go": go})
    )


def test_a_build_labels_the_image_with_its_dockerfile(registry: Registry) -> None:
    build = plan_builds(GO, registry, lambda image: False)[-1]  # after the default it is layered on

    command = build.command()

    index = command.index("--label")
    assert command[index + 1] == f"ai-factory.dockerfile.sha256={build.fingerprint}"
    assert build.fingerprint is not None and len(build.fingerprint) == 64


def test_an_image_built_from_the_current_dockerfile_is_not_rebuilt(registry: Registry) -> None:
    info = _labelled(registry, GO, "go", current=True)

    assert (
        plan_builds(GO, registry, lambda image: True, lambda image: info if image == GO else None)
        == []
    )


def test_a_revised_dockerfile_rebuilds_the_image_that_already_exists(registry: Registry) -> None:
    """The reported failure: a revision rewrote the Dockerfile, the image of the same name was
    already there, so nothing was built and the old image was verified again, twice."""
    info = _labelled(registry, GO, "go", current=False)

    builds = plan_builds(
        GO, registry, lambda image: True, lambda image: info if image == GO else None
    )

    assert [b.image for b in builds] == [GO]


def test_without_an_inspector_an_existing_image_is_left_alone(registry: Registry) -> None:
    assert plan_builds(GO, registry, lambda image: True) == []


def test_a_generated_image_from_before_labels_is_rebuilt_once(registry: Registry) -> None:
    unlabelled = {"Config": {"Labels": {}}}

    assert [
        b.image for b in plan_builds(GO, _generated(registry), lambda i: True, lambda i: unlabelled)
    ] == [GO]


def test_a_hand_written_image_without_a_label_is_trusted(registry: Registry) -> None:
    unlabelled = {"Config": {"Labels": {}}}

    assert plan_builds(GO, registry, lambda image: True, lambda image: unlabelled) == []


def test_line_endings_do_not_change_the_fingerprint(tmp_path: Path) -> None:
    from gtaf_factory.orchestrator.stacks.images import dockerfile_fingerprint

    unix, windows = tmp_path / "a", tmp_path / "b"
    unix.write_bytes(b"FROM x\nRUN y\n")
    windows.write_bytes(b"FROM x\r\nRUN y\r\n")

    assert dockerfile_fingerprint(unix) == dockerfile_fingerprint(windows)
