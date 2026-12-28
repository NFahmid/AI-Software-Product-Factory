"""Deterministic checks of a drafted toolchain, run before a person sees it and again before it is
written. The language model that drafts a toolchain is not trusted: its output becomes build steps
that run with the host's Docker and the network, and executables the sandbox policy lets a
repository's checks run. These rules do not depend on how the draft was made.

``error`` findings refuse the draft; ``warning`` findings are shown to the reviewer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from gtaf_factory.stacks.spec import ImageLayer, ToolchainSpec
from gtaf_factory.stacks.versions import VersionError, resolve_layer

#: Images a toolchain may be copied from: the maintained official language images (Docker Hub
#: library repositories, and Microsoft's .NET images). Anything else needs a person to add it here.
OFFICIAL_IMAGES: frozenset[str] = frozenset(
    {
        "golang",
        "rust",
        "node",
        "python",
        "ruby",
        "php",
        "elixir",
        "dart",
        "maven",
        "gradle",
        "eclipse-temurin",
        "amazoncorretto",
        "swift",
        "haskell",
        "perl",
        "mcr.microsoft.com/dotnet/sdk",
        "mcr.microsoft.com/dotnet/runtime",
    }
)
#: Where a copied toolchain may land (never over the system or the user's home).
COPY_DESTINATIONS: tuple[str, ...] = ("/opt/", "/usr/local/")
MUTABLE_TAGS = frozenset(
    {"latest", "stable", "lts", "edge", "current", "main", "master", "nightly"}
)
FORBIDDEN_ENV = frozenset(
    {"PATH", "HOME", "USER", "SHELL", "LD_PRELOAD", "LD_LIBRARY_PATH", "BASH_ENV", "ENV", "IFS"}
)
FORBIDDEN_APT = frozenset(
    {
        "sudo",
        "openssh-client",
        "openssh-server",
        "docker.io",
        "docker-ce",
        "podman",
        "netcat",
        "netcat-openbsd",
        "netcat-traditional",
        "ncat",
        "nmap",
        "socat",
        "telnet",
    }
)
MAX_LAYER_CHARS = 8_000

_SECRET_NAME = re.compile(r"(?i)(token|secret|passw(or)?d|api_?key|private|credential)")
_STEP_RULES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), message)
    for pattern, message in (
        (r"\|\s*(sudo\s+)?(ba|z|da|k)?sh\b", "pipes a download into a shell"),
        (r"\bsudo\b|\bdoas\b|(^|[;&|]\s*)su\s", "uses sudo or su"),
        (
            r"\b(docker|podman|nerdctl|kubectl|ssh|scp|nc|ncat|netcat|telnet)\b",
            "runs a forbidden tool",
        ),
        (r"chmod\s+(-\S+\s+)*(\S*777|\S*666|a\+w|o\+w)", "makes files world-writable"),
        (r"\brm\s+(-\S+\s+)+/(\*|\s|$)", "deletes from the filesystem root"),
        (r"--privileged|/var/run/docker\.sock", "asks for privileges or the Docker socket"),
        (r"\beval\b", "uses eval"),
        (r"\blatest\b", "uses a floating tag or version ('latest')"),
        (r"http://", "uses plain http"),
    )
)
_DOWNLOAD = re.compile(r"\b(curl|wget)\b", re.IGNORECASE)
_CHECKSUM = re.compile(r"sha(256|512)sum|--checksum|gpg\s+--verify|--digest", re.IGNORECASE)
_REGISTRY_INSTALL = re.compile(
    r"\b(pip3?\s+install|npm\s+(i|install)|cargo\s+install|go\s+install|gem\s+install|"
    r"composer\s+(global\s+)?require)\b",
    re.IGNORECASE,
)
_GIT_CLONE = re.compile(r"\bgit\s+clone\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Literal["error", "warning"]
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.severity}: {self.where}: {self.message}"


def has_errors(findings: list[Finding]) -> bool:
    return any(f.severity == "error" for f in findings)


def _pinned(tag: str) -> bool:
    return tag.lower() not in MUTABLE_TAGS and any(ch.isdigit() for ch in tag)


def _layers(spec: ToolchainSpec) -> tuple[list[tuple[str, ImageLayer]], list[str]]:
    """Every layer an image of ``spec`` can be built with, its placeholders filled: the main layer
    at the default versions, and each version's extra layer at every version it is allowed. A
    version's layer whose versions are open (any Flutter release) is checked at its default."""
    problems: list[str] = []
    out: list[tuple[str, ImageLayer]] = []
    defaults = {v.pin: v.default for v in spec.versions}
    try:
        if spec.layer is not None:
            out.append(("", resolve_layer(spec.layer, defaults)))
        for version in spec.versions:
            if version.layer is None:
                continue
            for value in version.allowed or [version.default]:
                chosen = {**defaults, version.pin: value}
                out.append(
                    (f"versions.{version.pin}={value} ", resolve_layer(version.layer, chosen))
                )
            for value in version.allowed:
                if spec.layer is not None:
                    resolve_layer(spec.layer, {**defaults, version.pin: value})
    except (VersionError, ValueError) as exc:
        problems.append(str(exc).splitlines()[0])
    return out, problems


def check_toolchain(spec: ToolchainSpec) -> list[Finding]:
    """Everything wrong or worth a second look in ``spec``'s image layers and executables."""
    findings: list[Finding] = []

    def error(where: str, message: str) -> None:
        findings.append(Finding("error", f"{spec.name} {where}", message))

    def warn(where: str, message: str) -> None:
        findings.append(Finding("warning", f"{spec.name} {where}", message))

    layers, problems = _layers(spec)
    for problem in problems:
        error("versions", problem)
    for prefix, layer in layers:
        _check_layer(
            spec,
            layer,
            lambda w, m, p=prefix: error(p + w, m),
            lambda w, m, p=prefix: warn(p + w, m),
        )
    install = spec.install
    if install is not None and install.lockfile_flag in install.command.split():
        error(
            "install",
            f"the command already has {install.lockfile_flag}; the factory adds that flag itself "
            "when a lock file is committed, so it would be given twice",
        )
    if spec.registries and spec.install is None:
        warn("registries", "registries are listed but there is no install step to use them")
    return findings


def _check_layer(spec: ToolchainSpec, layer: ImageLayer, error: Any, warn: Any) -> None:

    for source in layer.copy_from:
        name, _, tag = source.image.partition(":")
        if name not in OFFICIAL_IMAGES:
            error("copy_from", f"{name!r} is not an official language image")
        if not _pinned(tag):
            error("copy_from", f"{source.image!r} is not pinned to a version")
        if not source.dst.startswith(COPY_DESTINATIONS):
            error("copy_from", f"{source.dst!r} is outside {', '.join(COPY_DESTINATIONS)}")
        if ".." in source.src.split("/") or ".." in source.dst.split("/"):
            error("copy_from", "a path with '..'")
    for package in layer.apt_packages:
        if package in FORBIDDEN_APT:
            error("apt_packages", f"{package!r} is not allowed in a sandbox image")
    for name, text in layer.args.items():
        if text.lower() in MUTABLE_TAGS:
            error(f"args.{name}", f"{text!r} is not a pinned version")
    for section, env in (("env", layer.env), ("final_env", layer.final_env)):
        for name, text in env.items():
            if name in FORBIDDEN_ENV:
                error(f"{section}.{name}", "may not be set by a toolchain (use path for PATH)")
            if _SECRET_NAME.search(name):
                error(f"{section}.{name}", "looks like a secret; images carry none")
            if text.lower() in MUTABLE_TAGS:
                error(f"{section}.{name}", f"{text!r} is not pinned")
    for section, steps in (
        ("root_steps", layer.root_steps),
        ("user_steps", layer.user_steps),
        ("post_steps", layer.post_steps),
    ):
        for index, step in enumerate(steps, start=1):
            where = f"{section}[{index}]"
            for pattern, message in _STEP_RULES:
                if pattern.search(step):
                    error(where, f"{message}: {step[:80]}")
            if "/workspace" in step:
                error(
                    where,
                    "the workspace is replaced by the repository at run time, so nothing a build "
                    f"step puts there survives: {step[:80]}",
                )
            if _DOWNLOAD.search(step) and not _CHECKSUM.search(step):
                error(where, f"downloads without verifying a checksum: {step[:80]}")
            if _REGISTRY_INSTALL.search(step):
                warn(where, f"installs from a package registry at build time: {step[:80]}")
            if _GIT_CLONE.search(step):
                warn(where, f"clones a repository at build time: {step[:80]}")
    total = sum(len(s) for s in (*layer.root_steps, *layer.user_steps, *layer.post_steps))
    if total > MAX_LAYER_CHARS:
        error("steps", f"{total} characters of build steps (limit {MAX_LAYER_CHARS})")
