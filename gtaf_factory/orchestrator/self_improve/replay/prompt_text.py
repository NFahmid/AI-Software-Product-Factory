"""Get a prompt version's system prompt as TEXT from a factory clone.

Prompt versions are usually built on the previous one (``v8 = v7 + one rule``), so the text is
rendered by the package's own ``render_system_prompt(version)``. It runs in a separate Python
process inside the clone, with a scrubbed environment (no model keys, no tokens, an unusable
database URL), because a candidate version comes from a model-written patch. The replay then
sends only that text; the factory process never imports the candidate module.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

_VERSION_FILE = re.compile(r"^v(\d+)\.py$")
_PACKAGE = re.compile(r"^[a-z][a-z0-9_]*$")
_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "TEMP", "TMP")

_RENDER = """
import importlib, json, sys
sys.path.insert(0, sys.argv[3])  # the clone wins over any installed gtaf_factory
pkg = importlib.import_module("gtaf_factory.prompts." + sys.argv[1])
version = sys.argv[2] or pkg.CURRENT_PROMPT_VERSION
assert pkg.__file__.startswith(sys.argv[3]), pkg.__file__
print(json.dumps({"version": version, "text": pkg.render_system_prompt(version)}))
"""


def scrubbed_env(clone: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}
    env.update(
        {
            "PYTHONPATH": str(clone),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(clone),
            "DATABASE_URL": "postgresql+psycopg://invalid:invalid@127.0.0.1:1/do_not_touch_dev_db",
            "FACTORY_DISABLE_CLICKUP": "1",
            "FACTORY_DISABLE_SELF_IMPROVE": "1",
        }
    )
    return env


def render_prompt_in_clone(
    clone: Path, package: str, version: str = "", *, python: str | None = None
) -> tuple[str, str] | None:
    """``(version, text)`` of ``gtaf_factory.prompts.<package>`` in ``clone`` (None on failure).

    An empty ``version`` means the package's ``CURRENT_PROMPT_VERSION``.
    """
    if not _PACKAGE.fullmatch(package):
        return None
    try:
        proc = subprocess.run(  # noqa: S603 - fixed script, argv list
            [python or sys.executable, "-s", "-c", _RENDER, package, version, str(clone)],
            cwd=clone,
            env=scrubbed_env(clone),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return None
    text, ver = data.get("text"), data.get("version")
    return (str(ver), text) if isinstance(text, str) and text.strip() else None


def prompt_file_version(path: str) -> int | None:
    match = _VERSION_FILE.match(Path(path).name)
    return int(match.group(1)) if match else None


def stage_prompt_package(stage: str) -> str | None:
    """The prompts package an agent stage uses (``gtaf_factory/prompts/<name>``)."""
    return {"pm": "pm", "design": "design", "reviewer": "reviewer"}.get(stage)
