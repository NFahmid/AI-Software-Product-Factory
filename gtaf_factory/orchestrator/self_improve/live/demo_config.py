"""Per-repository demo-copy settings, kept on the machine that runs the factory.

A demo copy is a working clone of the target repository that the operator has already set up to
run: its env file, API keys, installed toolchain. The settings live in a YAML file OUTSIDE the
factory checkout (``SELF_IMPROVE_DEMO_CONFIG``, default ``<data dir>/demo-copies.yaml``), because
paths and hosts differ per machine and must never be committed. Example::

    acme/bookreader/bookreader-web:
      kind: web
      location: local            # or: ssh (then set host)
      path: /home/me/demo/bookreader-web
      git_remote: origin         # fetched to get the workflow's branch
      install: npm ci
      build: npm run build
      start: npx next start -p 3100
      url: http://127.0.0.1:3100
      health_path: /
      routes: [/, /about]

Commands are argv lists or simple strings (split like a shell would, but never run by a shell).
``container: docker`` runs install/build/start inside ``image`` with the copy mounted at /app and
only ``env_file`` passed in (use it on a shared server so the code under test cannot read anything
else on the host). ``kind: mobile`` is never run live: such workflows are judged from code only.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_ROUTE_RE = re.compile(r"/[A-Za-z0-9_\-./\[\]%?=&]*")


def _argv(value: Any) -> list[str] | None:
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, str):
        parts = shlex.split(value)
    elif isinstance(value, list) and all(isinstance(v, (str, int)) for v in value):
        parts = [str(v) for v in value]
    else:
        raise ValueError("a command is a string or a list of strings")
    if not parts:
        return None
    if any(p in {"|", "||", "&&", ";", ">", ">>", "<"} for p in parts):
        raise ValueError("one simple command, no shell operators (wrap it in a script instead)")
    return parts


class DemoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    project: str = Field(min_length=1)
    kind: Literal["web", "mobile"] = "web"
    location: Literal["local", "ssh"] = "local"
    host: str | None = None
    path: str = Field(min_length=1)
    git_remote: str = "origin"
    install: list[str] | None = None
    build: list[str] | None = None
    start: list[str] | None = None
    #: Optional: stop a standing deployment before the check, start it again afterwards.
    pause: list[str] | None = None
    resume: list[str] | None = None
    url: str = "http://127.0.0.1:3000"
    health_path: str = "/"
    routes: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    install_timeout_s: int = Field(default=900, ge=10, le=7200)
    build_timeout_s: int = Field(default=1800, ge=10, le=7200)
    ready_timeout_s: int = Field(default=180, ge=5, le=3600)
    #: Where backups, the lock and logs go. Empty: the factory's data folder (local) or
    #: ``.gtaf-factory-demo/<slug>`` in the ssh user's home (remote). Never inside the copy.
    state_dir: str = ""
    container: Literal["none", "docker"] = "none"
    image: str | None = None
    env_file: str | None = None
    #: Mount ``env_file`` read-only at this path inside the copy (e.g. ``.env.production.local``)
    #: instead of passing it with ``--env-file``: for apps that read a dotenv file themselves
    #: (Docker's ``--env-file`` refuses ``KEY = value`` lines that dotenv accepts).
    env_mount: str | None = None
    container_port: int | None = Field(default=None, gt=0, le=65535)
    memory: str = "3g"
    cpus: str = "2"
    #: Reinstall (and rebuild) after the change and after the restore when these files changed.
    dependency_manifests: list[str] = Field(default_factory=list)

    @field_validator("install", "build", "start", "pause", "resume", mode="before")
    @classmethod
    def _commands(cls, value: Any) -> list[str] | None:
        return _argv(value)

    @field_validator("env_mount")
    @classmethod
    def _env_mount(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip().strip("/")
        if not re.fullmatch(r"[A-Za-z0-9_.\-]+(/[A-Za-z0-9_.\-]+)*", text) or ".." in text.split(
            "/"
        ):
            raise ValueError("env_mount is a file path inside the copy, such as .env.local")
        return text

    @field_validator("routes")
    @classmethod
    def _routes(cls, value: list[str]) -> list[str]:
        for route in value:
            if not _ROUTE_RE.fullmatch(route):
                raise ValueError(f"route {route!r} must be a URL path starting with '/'")
        return value[:20]

    @field_validator("health_path")
    @classmethod
    def _health(cls, value: str) -> str:
        if not _ROUTE_RE.fullmatch(value):
            raise ValueError("health_path must be a URL path starting with '/'")
        return value

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        if not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d{1,5})?/?", value):
            raise ValueError("url is scheme://host[:port] with no path, e.g. http://127.0.0.1:3100")
        return value.rstrip("/")

    @property
    def slug(self) -> str:
        return _SLUG_RE.sub("-", self.project.lower()).strip("-")[:80] or "demo"

    @property
    def runs_live(self) -> bool:
        return self.kind == "web" and self.start is not None

    @property
    def port(self) -> int:
        match = re.search(r":(\d{1,5})$", self.url)
        return int(match.group(1)) if match else (443 if self.url.startswith("https") else 80)

    def problems(self) -> list[str]:
        found: list[str] = []
        if self.location == "ssh" and not self.host:
            found.append("location: ssh needs a host")
        if self.container == "docker" and not self.image:
            found.append("container: docker needs an image")
        if self.kind == "web" and self.start is None:
            found.append("a web demo copy needs a start command")
        return found


def default_config_path() -> Path:
    from gtaf_factory.orchestrator.self_improve.config import load_self_improve_settings

    return load_self_improve_settings().demo_config_path


def load_demo_configs(path: Path | None = None) -> dict[str, DemoConfig]:
    """All configured demo copies, keyed by project path. Missing file: none configured."""
    source = path or default_config_path()
    if not source.is_file():
        return {}
    raw = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: expected a mapping of project path -> settings")
    configs: dict[str, DemoConfig] = {}
    for project, values in raw.items():
        if not isinstance(values, dict):
            raise ValueError(f"{source}: settings for {project!r} must be a mapping")
        configs[str(project)] = DemoConfig(project=str(project), **values)
    return configs


def demo_config_for(project: str, path: Path | None = None) -> DemoConfig | None:
    if not project:
        return None
    return load_demo_configs(path).get(project)
