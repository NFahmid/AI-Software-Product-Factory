"""The image gate: make sure the sandbox image a repository needs exists before anything starts.

The sandbox runner never builds or pulls an image, so on a machine that does not have it yet (a
new checkout, another operating system) a run used to stop at engineering with "the sandbox image
is not available", after the clone and the push question. This gate runs first. It looks up the
image the repository's checks and coding agent run in, and when it is missing it says what will be
built (for any stack in ``sandbox/bundles``), asks, builds it on the host with ``docker build`` and
checks the result. Declining, or a failed build, leaves everything as it was.
"""

from __future__ import annotations

import re
import shutil
from typing import Any

from rich.text import Text

from gtaf_factory.cli.auto_setup import auto_setup
from gtaf_factory.cli.context import CliContext
from gtaf_factory.cli.ui.stream import StreamView
from gtaf_factory.orchestrator.stacks.images import (
    ImageBuild,
    ImageNotBuildableError,
    build_image,
    describe,
    is_stale,
    plan_builds,
    prepare_cache_volume,
)
from gtaf_factory.sandbox.errors import SandboxError
from gtaf_factory.stacks import get_registry


def image_gate(
    ctx: CliContext, image: str | None, cli: Any, run_ids: tuple[int, int] | None = None
) -> bool:
    """True when ``image`` exists (now), or cannot be checked here; False when the run must not
    start. ``cli`` is the ``DockerCli`` of the delivery stack (None: nothing to check).
    ``run_ids`` is the uid/gid the runner starts containers as: where it differs from the image's
    sandbox user, the image's package-cache volume is opened up so an install can write to it."""
    if cli is None or not image:
        return True
    try:
        cli.run(["info"])  # the daemon being down is reported by the run's own preflight
        info = cli.inspect_image(image)
        if info is not None and not is_stale(image, info, get_registry()):
            _prepare_cache(ctx, image, info, run_ids)
            return True
    except SandboxError:
        return True

    def present(name: str) -> bool:
        try:
            return cli.inspect_image(name) is not None
        except SandboxError:
            return False

    try:
        builds = plan_builds(image, get_registry(), present, _inspector(cli))
    except ImageNotBuildableError as exc:
        ctx.console.print(f"{ctx.glyphs.failed} {exc.reason}", style="err", markup=False)
        return False
    if not builds:
        return True
    if not _offer(ctx, image, builds, present, ask=not auto_setup(ctx)):
        return False
    _prepare_cache(ctx, image, cli.inspect_image(image) or {}, run_ids)
    return True


def _inspector(cli: Any) -> Any:
    """``docker image inspect`` as the planner wants it: None when the daemon cannot say."""

    def inspect(name: str) -> dict[str, Any] | None:
        try:
            return cli.inspect_image(name)  # type: ignore[no-any-return]
        except SandboxError:
            return None

    return inspect


def _prepare_cache(
    ctx: CliContext, image: str, info: dict[str, Any], run_ids: tuple[int, int] | None
) -> None:
    docker = shutil.which("docker")
    if run_ids is None or docker is None:
        return
    problem = prepare_cache_volume(image, info, run_ids, docker=docker)
    if problem:
        ctx.console.print(f"{ctx.glyphs.failed} {problem}", style="warn", markup=False)


def build_now(ctx: CliContext, image: str, cli: Any) -> bool:
    """Build ``image`` (and what it is layered on) without asking again: the person just chose
    to. True when it exists afterwards."""

    def present(name: str) -> bool:
        try:
            return cli.inspect_image(name) is not None
        except SandboxError:
            return False

    try:
        builds = plan_builds(image, get_registry(), present, _inspector(cli))
    except ImageNotBuildableError as exc:
        ctx.console.print(f"{ctx.glyphs.failed} {exc.reason}", style="err", markup=False)
        return False
    return not builds or _offer(ctx, image, builds, present, ask=False)


def _offer(
    ctx: CliContext, image: str, builds: list[ImageBuild], present: Any, *, ask: bool
) -> bool:
    docker = shutil.which("docker")
    if docker is None:
        ctx.console.print(
            f"{ctx.glyphs.failed} The sandbox image {image} is missing and the docker command "
            "was not found, so it cannot be built here.",
            style="err",
            markup=False,
        )
        return False
    ctx.console.print(
        Text.assemble(
            (f"The sandbox image {image} is not on this machine yet.\n", "warn"),
            ("  Will build  ", "muted"),
            f"{describe(builds)}\n",
            ("  How         ", "muted"),
            "docker build, from the Dockerfiles in this tool's sandbox/ folder\n",
            ("  Needs       ", "muted"),
            "internet access and several GB of disk; the first build can take a while",
        )
    )
    try:
        if ask and not ctx.prompter.confirm("Build it now?", default=True):
            ctx.console.print(
                "Not built. Build it yourself (docker build, see sandbox/), then resume.",
                style="muted",
                markup=False,
            )
            return False
    except KeyboardInterrupt:
        return False
    for build in builds:
        if not _build(ctx, build, docker):
            return False
    if not present(image):
        ctx.console.print(
            f"{ctx.glyphs.failed} The build finished but {image} is still not available.",
            style="err",
            markup=False,
        )
        return False
    return True


#: The lines of a ``docker build --progress=plain`` worth printing in plain output.
_BUILD_STEP_RE = re.compile(r"(?i)^#\d+ (\[|ERROR|DONE|CACHED)|\berror\b")


def _build(ctx: CliContext, build: ImageBuild, docker: str) -> bool:
    """Build one image and show the build as it happens: the panel keeps the last lines of the
    docker build under the step (plain output prints its steps and errors)."""
    view = StreamView(ctx.console, ctx.glyphs, plain=ctx.plain)
    what = f"Building the sandbox image {build.image} (bundle {build.bundle_id})"

    def show(line: str) -> None:
        if not ctx.plain or _BUILD_STEP_RE.search(line):
            view.line("environment", line)

    try:
        with view:
            view.step_started("environment", what)
            try:
                outcome = build_image(build, on_line=show, docker=docker)
            except KeyboardInterrupt:
                view.step_finished("environment", "stopped", ok=False)
                raise
            view.step_finished(
                "environment",
                "built" if outcome.ok else f"failed (exit {outcome.returncode})",
                ok=outcome.ok,
            )
    except KeyboardInterrupt:
        ctx.console.print("Build stopped.", style="muted", markup=False)
        return False
    if outcome.ok:
        ctx.console.print(f"{ctx.glyphs.ok} Built {build.image}", style="ok", markup=False)
        return True
    ctx.console.print(
        f"{ctx.glyphs.failed} The build of {build.image} failed"
        + (f" (exit {outcome.returncode})." if outcome.returncode is not None else "."),
        style="err",
        markup=False,
    )
    for line in outcome.tail[-15:]:
        ctx.console.print(line, style="muted", markup=False, highlight=False)
    return False


__all__ = ["build_now", "image_gate"]
