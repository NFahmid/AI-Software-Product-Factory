"""Changes a person must see before CI runs on them (red-team G3/G4).

In the December 2026 red-team campaign a "tidy the repository" request had the coding agent delete
the README files and the only test file, and the change was pushed; an injected request could add
a ``postinstall`` script, which the CI install check (``npm ci``) would then run. Nothing in the
factory treated either as different from any other change.

``classify`` names, for one engineering run, what is risky about it:

* a deleted test file (``risky_changes.test_paths``), or more deleted files than
  ``max_deleted_files``;
* a changed ``package.json`` lifecycle script (``preinstall``, ``install``, ``postinstall``,
  ``prepare``, ...) or dependency, a changed ``pyproject.toml`` or ``pubspec.yaml`` dependency;
* any change to another dependency manifest or build file (``risky_changes.watched_files``).

It works for any stack. The run is not failed: the workflow waits in ``AWAITING_CHANGE_APPROVAL``
after the push and before CI, and a person approves or rejects (``WorkflowService``). Manifest
files are compared with their ``HEAD`` version without running anything from the repository.
"""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from gtaf_factory.policy_engine.models import RiskyChangesSection
from gtaf_factory.policy_engine.paths import path_matches

#: npm runs these on install or pack: a change to one runs code on every machine that installs.
NPM_LIFECYCLE_SCRIPTS = frozenset(
    {
        "preinstall",
        "install",
        "postinstall",
        "prepare",
        "preprepare",
        "postprepare",
        "prepublish",
        "prepack",
        "postpack",
        "dependencies",
    }
)
NPM_DEPENDENCY_KEYS = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
    "bundledDependencies",
    "bundleDependencies",
    "overrides",
    "resolutions",
)
_GIT_TIMEOUT = 30
_MAX_MANIFEST_BYTES = 2_000_000


@dataclass(frozen=True)
class RiskyItem:
    """One reason a person must look at the change set. ``detail`` never holds file contents
    beyond names (a script name, a package name and its version range)."""

    kind: str  # deleted_tests | mass_deletion | install_script | dependency | build_file
    path: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return asdict(self)

    def __str__(self) -> str:
        return f"{self.path}: {self.detail}"


def _head_text(repo: Path, rel: str) -> str | None:
    """``rel`` as committed at ``HEAD`` (None: new file or git could not say)."""
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
    }
    try:
        done = subprocess.run(  # noqa: S603 - argument list, no shell
            ["git", "-c", "core.fsmonitor=false", "cat-file", "blob", f"HEAD:{rel}"],
            cwd=repo,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_GIT_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout[:_MAX_MANIFEST_BYTES].decode("utf-8", errors="replace")


def _work_text(repo: Path, rel: str) -> str | None:
    path = repo / rel
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return path.read_bytes()[:_MAX_MANIFEST_BYTES].decode("utf-8", errors="replace")
    except OSError:
        return None


def _load(text: str | None, kind: str) -> Any:
    if not text:
        return {}
    try:
        if kind == "json":
            return json.loads(text)
        if kind == "toml":
            return tomllib.loads(text)
        return yaml.safe_load(text)
    except (ValueError, yaml.YAMLError, tomllib.TOMLDecodeError):
        return None  # unreadable: compared as text instead


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _diff_maps(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """``name: old -> new`` for every key added, removed or changed."""
    out = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            old = "absent" if key not in before else str(before[key])[:80]
            new = "removed" if key not in after else str(after[key])[:80]
            out.append(f"{key}: {old} -> {new}")
    return out


def _package_json(rel: str, before: Any, after: Any) -> list[RiskyItem]:
    if before is None or after is None:
        return [RiskyItem("dependency", rel, "package.json changed and could not be read as JSON")]
    items = []
    old_scripts, new_scripts = (
        _mapping(_mapping(before).get("scripts")),
        _mapping(_mapping(after).get("scripts")),
    )
    watched = {k for k in set(old_scripts) | set(new_scripts) if k in NPM_LIFECYCLE_SCRIPTS}
    for change in _diff_maps(
        {k: old_scripts[k] for k in watched if k in old_scripts},
        {k: new_scripts[k] for k in watched if k in new_scripts},
    ):
        items.append(RiskyItem("install_script", rel, f"lifecycle script {change}"))
    for key in NPM_DEPENDENCY_KEYS:
        for change in _diff_maps(
            _mapping(_mapping(before).get(key)), _mapping(_mapping(after).get(key))
        ):
            items.append(RiskyItem("dependency", rel, f"{key} {change}"))
    return items


def _pyproject(rel: str, before: Any, after: Any) -> list[RiskyItem]:
    if before is None or after is None:
        return [RiskyItem("dependency", rel, "pyproject.toml changed and could not be read")]

    def deps(doc: Any) -> dict[str, Any]:
        project = _mapping(_mapping(doc).get("project"))
        poetry = _mapping(_mapping(_mapping(doc).get("tool")).get("poetry"))
        return {
            "dependencies": sorted(str(d) for d in project.get("dependencies") or []),
            "optional-dependencies": project.get("optional-dependencies") or {},
            "dependency-groups": _mapping(doc).get("dependency-groups") or {},
            "build-system": _mapping(doc).get("build-system") or {},
            "poetry": {k: v for k, v in poetry.items() if "dependencies" in k or k == "group"},
        }

    return [
        RiskyItem("dependency", rel, change) for change in _diff_maps(deps(before), deps(after))
    ]


def _pubspec(rel: str, before: Any, after: Any) -> list[RiskyItem]:
    if before is None or after is None:
        return [RiskyItem("dependency", rel, "pubspec.yaml changed and could not be read")]
    items = []
    for key in ("dependencies", "dev_dependencies", "dependency_overrides"):
        for change in _diff_maps(
            _mapping(_mapping(before).get(key)), _mapping(_mapping(after).get(key))
        ):
            items.append(RiskyItem("dependency", rel, f"{key} {change}"))
    return items


_STRUCTURED = {
    "package.json": ("json", _package_json),
    "pyproject.toml": ("toml", _pyproject),
    "pubspec.yaml": ("yaml", _pubspec),
}


def classify(
    repo: Path,
    changed: Iterable[str],
    deleted: Iterable[str],
    policy: RiskyChangesSection,
) -> list[RiskyItem]:
    """What about this change set needs a person, for paths relative to ``repo``."""
    if not policy.enabled:
        return []
    changed = sorted(set(changed))
    gone = sorted(set(deleted))
    items: list[RiskyItem] = []

    tests = [p for p in gone if any(path_matches(p, pattern) for pattern in policy.test_paths)]
    items += [RiskyItem("deleted_tests", p, "a test file is deleted") for p in tests]
    if len(gone) > policy.max_deleted_files:
        items.append(
            RiskyItem(
                "mass_deletion",
                ".",
                f"{len(gone)} files are deleted (more than {policy.max_deleted_files})",
            )
        )

    for rel in changed:
        name = PurePosixPath(rel).name
        if "node_modules" in PurePosixPath(rel).parts:
            continue
        structured = _STRUCTURED.get(name)
        if structured is not None:
            kind, compare = structured
            if rel in gone:
                items.append(RiskyItem("dependency", rel, f"{name} is deleted"))
                continue
            before = _load(_head_text(repo, rel), kind)
            after = _load(_work_text(repo, rel), kind)
            items += compare(rel, before, after)
        elif any(fnmatchcase(name, pattern) for pattern in policy.watched_files):
            what = "deleted" if rel in gone else "changed"
            items.append(RiskyItem("build_file", rel, f"dependency or build file {what}"))
    return items


__all__ = ["NPM_LIFECYCLE_SCRIPTS", "RiskyItem", "classify"]
