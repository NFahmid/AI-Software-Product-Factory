"""Building the sandbox image a repository needs, for any tech stack in the registry.

The sandbox runner never builds or pulls an image (``docker build`` is not in its allow-list, and
a run has no network). So an image that is missing on this machine, a new checkout or a second
operating system, say, used to stop a workflow with "image not available". This module is the
other half: it works out *what to build* from the stack registry (``sandbox/bundles``) and runs
``docker build`` as a host process, on the person's say-so (``gtaf_factory.cli.image_gate`` asks first).

It is generic: nothing here knows Flutter, Go or Python. A bundle names its image, its Dockerfile
and (through the Dockerfile's ``FROM``) the other bundle images it is layered on, so a generated
Go image builds the default image first and a hand-written Flutter image builds alone.

The build is the same ``docker build`` the bundle's ``build_image.sh`` runs (tag, Dockerfile,
and the Dockerfile's own folder as the only context). It is run directly rather than through the
script so the same code works on every platform and line-ending style, and so progress can be shown.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from gtaf_factory.sandbox.mounts import parse_cache_label
from gtaf_factory.sandbox.policies import CACHE_LABEL, FALLBACK_RUN_ID
from gtaf_factory.stacks.registry import Registry
from gtaf_factory.stacks.spec import BundleSpec

#: Label every image built here carries: the SHA-256 of the Dockerfile it was built from. A
#: Dockerfile that was revised after the image was built (a stack the model revised after a failed
#: verification) is then known to be newer than the image, and the image is rebuilt instead of
#: being verified again, unchanged, as if the revision had never been made.
FINGERPRINT_LABEL = "ai-factory.dockerfile.sha256"
_FROM = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*(?P<ref>\S+)", re.IGNORECASE)
TAIL_LINES = 40


class ImageNotBuildableError(Exception):
    """The image is not one the stack registry knows how to build."""

    def __init__(self, image: str, reason: str) -> None:
        super().__init__(reason)
        self.image = image
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ImageBuild:
    """One ``docker build``: the image it makes and where its files are."""

    image: str
    bundle_id: str
    dockerfile: Path
    context: Path

    @property
    def version(self) -> str:
        return self.image.split(":", 1)[1] if ":" in self.image else "latest"

    @property
    def fingerprint(self) -> str | None:
        return dockerfile_fingerprint(self.dockerfile)

    def command(self, docker: str = "docker") -> list[str]:
        """The argument list (never a shell string), like ``build_image.sh``'s."""
        fingerprint = self.fingerprint
        return [
            docker,
            "build",
            "--progress=plain",
            "--build-arg",
            f"SANDBOX_VERSION={self.version}",
            *(["--label", f"{FINGERPRINT_LABEL}={fingerprint}"] if fingerprint else []),
            "--tag",
            self.image,
            "--file",
            str(self.dockerfile),
            str(self.context),
        ]


@dataclass(frozen=True, slots=True)
class BuildOutcome:
    ok: bool
    returncode: int | None
    #: The last lines of the build's output (enough to see why it stopped).
    tail: list[str]


def dockerfile_fingerprint(path: Path) -> str | None:
    """SHA-256 of a Dockerfile's text (line endings normalised), or None when it cannot be read."""
    try:
        text = path.read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return None
    return hashlib.sha256(text).hexdigest()


def is_stale(image: str, info: dict[str, object] | None, registry: Registry) -> bool:
    """Is the local ``image`` older than the Dockerfile that builds it?

    Only an image the registry knows how to build can be stale. One built here carries its
    Dockerfile's fingerprint and is stale when that differs from the Dockerfile now. A generated
    bundle's image with no fingerprint was built before images were labelled, so it cannot be
    trusted to match and is rebuilt once; a hand-written bundle's unlabelled image is left alone.
    """
    if info is None:
        return False
    bundle = _bundle_for(registry, image)
    if bundle is None:
        return False
    current = dockerfile_fingerprint(registry.root / bundle.dockerfile)
    if current is None:
        return False
    config = info.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    stored = labels.get(FINGERPRINT_LABEL) if isinstance(labels, dict) else None
    if stored:
        return bool(stored != current)
    return bundle.source == "rendered"


def _bundle_for(registry: Registry, image: str) -> BundleSpec | None:
    """The bundle that builds ``image``: the exact ``name:tag``, else the same name (a different
    tag of the same image; the Dockerfile does not depend on the tag)."""
    bundles = list(registry.bundles.values())
    exact = next((b for b in bundles if b.image == image), None)
    if exact is not None:
        return exact
    name = image.split(":", 1)[0]
    return next((b for b in bundles if b.image_name == name), None)


def _base_images(dockerfile: Path) -> list[str]:
    try:
        text = dockerfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    refs = []
    for line in text.splitlines():
        match = _FROM.match(line)
        if match:
            refs.append(match.group("ref"))
    return refs


def plan_builds(
    image: str,
    registry: Registry,
    exists: Callable[[str], bool],
    inspect: Callable[[str], dict[str, object] | None] | None = None,
) -> list[ImageBuild]:
    """What must be built, in order, for ``image`` to exist (``[]`` when it already does).

    With ``inspect`` (``docker image inspect``), an image that exists but was built from an older
    Dockerfile than the one on disk (``is_stale``) is planned again.

    Another bundle's image that ``image``'s Dockerfile starts ``FROM`` and that is also missing is
    built first. Raises ``ImageNotBuildableError`` for an image no bundle builds, or whose
    Dockerfile is missing.
    """
    ordered: list[ImageBuild] = []
    seen: set[str] = set()

    def current(target: str) -> bool:
        if not exists(target):
            return False
        return inspect is None or not is_stale(target, inspect(target), registry)

    def visit(target: str) -> None:
        if target in seen or current(target):
            return
        seen.add(target)
        bundle = _bundle_for(registry, target)
        if bundle is None:
            raise ImageNotBuildableError(
                target,
                f"{target} is not an image this tool knows how to build (no bundle in "
                "sandbox/bundles names it). Build or pull it yourself, or name another image "
                "in the repository's validation config.",
            )
        dockerfile = registry.root / bundle.dockerfile
        if not dockerfile.is_file():
            raise ImageNotBuildableError(
                target, f"the Dockerfile of bundle '{bundle.id}' is missing: {dockerfile}"
            )
        for base in _base_images(dockerfile):
            if base != target and _bundle_for(registry, base) is not None:
                visit(base)
        ordered.append(ImageBuild(target, bundle.id, dockerfile, dockerfile.parent))

    visit(image)
    return ordered


def build_image(
    build: ImageBuild,
    *,
    on_line: Callable[[str], None] | None = None,
    docker: str = "docker",
    run: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
) -> BuildOutcome:
    """Run one build, streaming its output to ``on_line``. Never raises for a failed build: the
    outcome says so. ``KeyboardInterrupt`` stops the build first, then propagates."""
    tail: deque[str] = deque(maxlen=TAIL_LINES)
    try:
        process = run(
            build.command(docker),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
    except OSError as exc:
        return BuildOutcome(False, None, [f"could not start docker: {exc}"])
    try:
        assert process.stdout is not None  # noqa: S101 - PIPE was requested above
        for raw in process.stdout:
            line = raw.rstrip()
            if not line:
                continue
            tail.append(line)
            if on_line is not None:
                on_line(line)
        returncode = process.wait()
    except BaseException:
        process.kill()
        process.wait()
        raise
    return BuildOutcome(returncode == 0, returncode, list(tail))


def cache_volume_command(image: str, volume: str, path: str, docker: str = "docker") -> list[str]:
    """``docker run`` that opens the image's package-cache volume to every user (mode 1777).

    It runs as the image's own sandbox user, the volume's owner, so it needs no root and no extra
    capability, no network, and a read-only root: the owner may change its own folder's mode.
    """
    return [
        docker,
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--user",
        f"{FALLBACK_RUN_ID}:{FALLBACK_RUN_ID}",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--read-only",
        "--mount",
        f"type=volume,source={volume},target={path}",
        "--entrypoint",
        "chmod",
        image,
        "1777",
        path,
    ]


def prepare_cache_volume(
    image: str,
    image_info: dict[str, object] | None,
    run_ids: tuple[int, int],
    *,
    docker: str = "docker",
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str | None:
    """Make the image's package-cache volume writable by the user the runner will start containers
    as. Returns ``None`` when nothing was needed or it worked, else a short reason.

    The volume is created owned by the image's sandbox user (uid 10001). Where the runner uses
    that same uid (Windows, macOS with Docker Desktop's default, or any run as root) nothing is
    done, so those setups behave exactly as before. On Linux the runner uses the host user's uid,
    which could not write to the volume, so an install step failed with "Permission denied".
    """
    if run_ids[0] == FALLBACK_RUN_ID:
        return None
    config = (image_info or {}).get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    try:
        cache = parse_cache_label((labels or {}).get(CACHE_LABEL))
    except Exception:  # noqa: BLE001 - a malformed label is the runner's policy error, not ours
        return None
    if cache is None:
        return None
    try:
        done = run(
            cache_volume_command(image, cache.volume, cache.path, docker),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not prepare the package cache {cache.volume}: {exc}"
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()[-1:] or [""]
        return f"could not prepare the package cache {cache.volume}: {detail[0][:200]}"
    return None


def describe(builds: Iterable[ImageBuild]) -> str:
    return ", ".join(b.image for b in builds)


__all__ = [
    "BuildOutcome",
    "ImageBuild",
    "ImageNotBuildableError",
    "build_image",
    "cache_volume_command",
    "describe",
    "plan_builds",
    "prepare_cache_volume",
]
