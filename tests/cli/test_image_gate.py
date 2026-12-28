"""The image gate: a missing sandbox image is built (after asking) before a workflow starts.

Real: the registry (the factory's own bundles), the planner, the prompter and console. Fake:
Docker (a client that knows which images exist) and the build itself.
"""

from __future__ import annotations

from typing import Any

import pytest

import gtaf_factory.cli.image_gate as gate
from gtaf_factory.cli.image_gate import build_now, image_gate
from gtaf_factory.orchestrator.stacks.images import (
    FINGERPRINT_LABEL,
    BuildOutcome,
    ImageBuild,
    dockerfile_fingerprint,
)
from gtaf_factory.sandbox.errors import SandboxError, SandboxFailureCategory
from gtaf_factory.stacks import get_registry
from tests.cli.support import ENTER

FLUTTER = "ai-factory-flutter:0.2.0"
DEFAULT = "ai-factory-sandbox:0.6.0"


class FakeDocker:
    def __init__(self, present: set[str], *, down: bool = False) -> None:
        self.present = present
        self.down = down

    def run(self, args: list[str], **kwargs: Any) -> None:
        if self.down:
            raise SandboxError(SandboxFailureCategory.DOCKER_UNAVAILABLE, "no daemon")

    def inspect_image(self, image: str) -> dict[str, Any] | None:
        """An image as a build of the registry's own Dockerfile leaves it (it carries the
        fingerprint of the Dockerfile it was built from, so it is not stale)."""
        if image not in self.present:
            return None
        registry = get_registry()
        bundle = next((b for b in registry.bundles.values() if b.image == image), None)
        fingerprint = dockerfile_fingerprint(registry.root / bundle.dockerfile) if bundle else None
        labels = {FINGERPRINT_LABEL: fingerprint} if fingerprint else {}
        return {"Id": "x", "Config": {"Labels": labels}}


@pytest.fixture()
def built(monkeypatch: pytest.MonkeyPatch) -> None:
    """The docker command is found (the build itself is replaced per test)."""
    monkeypatch.setattr(gate.shutil, "which", lambda name: "/usr/bin/docker")


def _fake_build(monkeypatch: pytest.MonkeyPatch, docker: FakeDocker, *, ok: bool) -> list[str]:
    done: list[str] = []

    def build(b: ImageBuild, *, on_line: Any = None, docker: str = "docker") -> BuildOutcome:
        done.append(b.image)
        if ok:
            fake.present.add(b.image)
        return BuildOutcome(ok, 0 if ok else 1, ["boom at step 3"] if not ok else [])

    fake = docker
    monkeypatch.setattr(gate, "build_image", build)
    return done


def test_an_image_that_is_there_is_not_touched(make_ctx, built) -> None:
    docker = FakeDocker({FLUTTER})

    assert image_gate(make_ctx(), FLUTTER, docker) is True


def test_nothing_to_check_without_docker_or_an_image(make_ctx) -> None:
    ctx = make_ctx()
    assert image_gate(ctx, FLUTTER, None) is True
    assert image_gate(ctx, None, FakeDocker(set())) is True


def test_a_stopped_docker_is_left_to_the_runs_own_preflight(make_ctx, built) -> None:
    assert image_gate(make_ctx(), FLUTTER, FakeDocker(set(), down=True)) is True


def test_a_missing_image_is_built_when_the_person_agrees(
    make_ctx, terminal, built, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker(set())
    done = _fake_build(monkeypatch, docker, ok=True)

    assert image_gate(make_ctx("y", ENTER), FLUTTER, docker) is True

    assert done == [DEFAULT, FLUTTER]  # the Flutter image is a layer on the default one
    assert f"The sandbox image {FLUTTER} is not on this machine yet" in terminal.output


def test_declining_builds_nothing_and_stops_the_run(
    make_ctx, terminal, built, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker(set())
    done = _fake_build(monkeypatch, docker, ok=True)

    assert image_gate(make_ctx("n", ENTER), FLUTTER, docker) is False

    assert done == [] and "Not built." in terminal.output


def test_a_failed_build_shows_why_and_stops_the_run(
    make_ctx, terminal, built, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker(set())
    _fake_build(monkeypatch, docker, ok=False)

    assert image_gate(make_ctx("y", ENTER), FLUTTER, docker) is False

    assert "failed" in terminal.output and "boom at step 3" in terminal.output


def test_an_image_the_factory_cannot_build_is_explained(make_ctx, terminal, built) -> None:
    assert image_gate(make_ctx(), "someone/else:1", FakeDocker(set())) is False

    assert "not an image this tool knows how to build" in terminal.output


def test_without_the_docker_command_it_says_so(
    make_ctx, terminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gate.shutil, "which", lambda name: None)

    assert image_gate(make_ctx(), FLUTTER, FakeDocker(set())) is False

    assert "docker command was not found" in terminal.output


def test_build_now_does_not_ask_again(make_ctx, built, monkeypatch: pytest.MonkeyPatch) -> None:
    docker = FakeDocker(set())
    done = _fake_build(monkeypatch, docker, ok=True)

    assert build_now(make_ctx(), FLUTTER, docker) is True  # no keys scripted: a prompt would fail

    assert done == [DEFAULT, FLUTTER]


def test_the_delivery_runner_checks_the_image_of_its_stack(
    make_ctx, built, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from gtaf_factory.cli.delivery import DeliveryRunner

    docker = FakeDocker(set())
    _fake_build(monkeypatch, docker, ok=False)
    runner = DeliveryRunner(make_ctx("y", ENTER), driver=None)
    deps = SimpleNamespace(
        sandbox_image=FLUTTER,
        runner=SimpleNamespace(
            policy=SimpleNamespace(image="x:1", resolved_run_ids=lambda: (1000, 1000))
        ),
        docker_cli=docker,
    )

    assert runner._ensure_image(SimpleNamespace(deps=deps)) is False  # noqa: SLF001
    assert runner._ensure_image(SimpleNamespace(deps=None)) is True  # noqa: SLF001


def test_the_cache_volume_is_prepared_for_an_existing_image(
    make_ctx, built, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, tuple[int, int]]] = []

    def prepare(image: str, info: Any, run_ids: tuple[int, int], *, docker: str) -> None:
        seen.append((image, run_ids))

    monkeypatch.setattr(gate, "prepare_cache_volume", prepare)

    assert image_gate(make_ctx(), FLUTTER, FakeDocker({FLUTTER}), (1000, 1000)) is True
    assert image_gate(make_ctx(), FLUTTER, FakeDocker({FLUTTER})) is True  # no ids: left alone

    assert seen == [(FLUTTER, (1000, 1000))]
