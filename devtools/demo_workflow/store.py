"""The demo workflow's saved outputs: one JSON file per agent version, kept on disk.

Nothing here touches the database. A version is what one agent produced, together with what it was
produced from, so any change in an agent's output can be traced to the change that caused it:

* ``version``: 1, 2, 3 ... per agent (v1 is the full run; later ones are single-agent re-runs);
* ``inputs``: the version of each upstream agent it was produced from;
* ``code``: a fingerprint of the product source at that time (and the agent's prompt version), so
  "did my change alter the output?" can be answered;
* ``meta``: model, tokens, cost, attempts, duration; ``note``: what you said you changed.

Layout (``DEMO_WORKFLOW_DIR``, default ``.demo_workflow/`` at the repository root)::

    workflow.json        the demo workflow: id, statement, lineages
    pm/v001.json         PM output (opportunity + user story)
    design/v001.json     Design output
    engineering/v001.json  the engineering run and CI result (captured; not re-runnable)
    review/v001.json     Reviewer output
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ENV_DIR = "DEMO_WORKFLOW_DIR"
DEFAULT_DIR = Path(__file__).resolve().parents[2] / ".demo_workflow"

#: The agents, in pipeline order. ``engineering`` is captured from the full run (it needs a real
#: push and sandbox) and is never re-run on its own.
AGENTS = ("pm", "design", "engineering", "review")
RERUNNABLE = ("pm", "design", "review")
#: What each agent is produced from.
UPSTREAM: dict[str, tuple[str, ...]] = {
    "pm": (),
    "design": ("pm",),
    "engineering": ("pm", "design"),
    "review": ("pm", "design", "engineering"),
}
LABELS = {"pm": "PM", "design": "Design", "engineering": "Engineering + CI", "review": "Reviewer"}

_VERSION_FILE = re.compile(r"^v(\d{3,})\.json$")


class DemoStoreError(Exception):
    """The saved demo state cannot be used (missing, or an unknown agent or version)."""


@dataclass(frozen=True)
class Version:
    agent: str
    version: int
    created_at: str
    kind: str  # "full-run" or "rerun"
    content: dict[str, Any]
    meta: dict[str, Any] = field(default_factory=dict)
    inputs: dict[str, int] = field(default_factory=dict)
    code: dict[str, Any] = field(default_factory=dict)
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "version": self.version,
            "created_at": self.created_at,
            "kind": self.kind,
            "note": self.note,
            "inputs": self.inputs,
            "code": self.code,
            "meta": self.meta,
            "content": self.content,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Version:
        return cls(
            agent=str(data["agent"]),
            version=int(data["version"]),
            created_at=str(data["created_at"]),
            kind=str(data.get("kind", "rerun")),
            content=dict(data["content"]),
            meta=dict(data.get("meta") or {}),
            inputs={str(k): int(v) for k, v in (data.get("inputs") or {}).items()},
            code=dict(data.get("code") or {}),
            note=str(data.get("note", "")),
        )


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Write atomically: a crash never leaves half a version behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(data, out, indent=2, ensure_ascii=False, default=str)
            out.write("\n")
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


class DemoStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path(os.environ.get(ENV_DIR) or DEFAULT_DIR)

    # ----- the demo workflow ------------------------------------------------------------------

    @property
    def manifest_path(self) -> Path:
        return self.root / "workflow.json"

    def exists(self) -> bool:
        return self.manifest_path.is_file()

    def manifest(self) -> dict[str, Any]:
        try:
            return dict(json.loads(self.manifest_path.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            raise DemoStoreError(
                "There is no demo workflow yet. Create it with `factory demo init`."
            ) from exc

    def write_manifest(self, data: dict[str, Any]) -> None:
        _write_json(self.manifest_path, data)

    def update_manifest(self, **values: Any) -> dict[str, Any]:
        merged = {**self.manifest(), **values}
        self.write_manifest(merged)
        return merged

    # ----- versions ---------------------------------------------------------------------------

    def _dir(self, agent: str) -> Path:
        if agent not in AGENTS:
            raise DemoStoreError(f"Unknown agent {agent!r}; one of {', '.join(AGENTS)}.")
        return self.root / agent

    def numbers(self, agent: str) -> list[int]:
        directory = self._dir(agent)
        if not directory.is_dir():
            return []
        found = (_VERSION_FILE.match(p.name) for p in directory.iterdir())
        return sorted(int(m.group(1)) for m in found if m)

    def get(self, agent: str, number: int) -> Version:
        path = self._dir(agent) / f"v{number:03d}.json"
        try:
            return Version.from_json(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError) as exc:
            raise DemoStoreError(f"{LABELS[agent]} has no saved version {number}.") from exc

    def latest(self, agent: str) -> Version | None:
        numbers = self.numbers(agent)
        return self.get(agent, numbers[-1]) if numbers else None

    def versions(self, agent: str) -> list[Version]:
        return [self.get(agent, n) for n in self.numbers(agent)]

    def require_latest(self, agent: str) -> Version:
        found = self.latest(agent)
        if found is None:
            raise DemoStoreError(
                f"{LABELS[agent]} has no saved output yet. The full run has to reach it first "
                "(`factory demo init`, or `factory demo init --resume`)."
            )
        return found

    def save(
        self,
        agent: str,
        content: dict[str, Any],
        *,
        kind: str,
        meta: dict[str, Any] | None = None,
        code: dict[str, Any] | None = None,
        note: str = "",
        inputs: dict[str, int] | None = None,
    ) -> Version:
        """Save ``content`` as the next version of ``agent``; the inputs default to the latest
        saved version of every upstream agent."""
        numbers = self.numbers(agent)
        if inputs is None:
            inputs = {}
            for upstream in UPSTREAM[agent]:
                latest = self.latest(upstream)
                if latest is not None:
                    inputs[upstream] = latest.version
        version = Version(
            agent=agent,
            version=(numbers[-1] + 1) if numbers else 1,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            kind=kind,
            content=content,
            meta=meta or {},
            inputs=inputs,
            code=code or {},
            note=note,
        )
        _write_json(self._dir(agent) / f"v{version.version:03d}.json", version.to_json())
        return version

    # ----- how current an output is -----------------------------------------------------------

    def stale_inputs(self, version: Version) -> list[tuple[str, int, int]]:
        """``(upstream agent, version used, latest version)`` for each input that has moved on."""
        out = []
        for upstream in UPSTREAM[version.agent]:
            latest = self.latest(upstream)
            used = version.inputs.get(upstream)
            if latest is not None and used is not None and latest.version > used:
                out.append((upstream, used, latest.version))
        return out

    def reset(self) -> bool:
        """Delete every saved output. True when there was something to delete."""
        import shutil

        if not self.root.exists():
            return False
        shutil.rmtree(self.root)
        return True
