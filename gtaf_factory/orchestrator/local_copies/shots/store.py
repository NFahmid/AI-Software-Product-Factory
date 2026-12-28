"""Reading back what ``ShotService`` stored, and keeping the cache tidy.

The manifest of an iteration is written by the host after the sandbox run, but its contents came
out of untrusted pages, so reading it back validates it again (``Manifest``) and only the files the
manifest names, whose names match ``FILE_RE``, are ever served.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from gtaf_factory.orchestrator.local_copies.layout import CopyLayout, confined_rmtree, is_link
from gtaf_factory.orchestrator.local_copies.shots.models import FILE_RE, Manifest

SHOTS_DIR = "shots"
CACHE_DIR = "shots-cache"
MAX_SERVED_BYTES = 10 * 1024 * 1024


def shots_dir(layout: CopyLayout, workflow_id: uuid.UUID | str, iteration: int) -> Path:
    return layout.version_dir(str(workflow_id)) / SHOTS_DIR / f"iter-{iteration}"


def read_manifest(
    layout: CopyLayout, workflow_id: uuid.UUID | str, iteration: int
) -> Manifest | None:
    """The validated manifest of an iteration's screenshots, or None (not captured, unreadable)."""
    path = shots_dir(layout, workflow_id, iteration) / "manifest.json"
    try:
        if is_link(path) or not path.is_file() or path.stat().st_size > 2_000_000:
            return None
        return Manifest.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def shot_file(
    layout: CopyLayout, workflow_id: uuid.UUID | str, iteration: int, name: str
) -> bytes | None:
    """The bytes of a screenshot the manifest names; None when it is not served (any other name,
    a name that does not match the pattern, a link, a file that is not there or too large)."""
    if not FILE_RE.fullmatch(name):
        return None
    manifest = read_manifest(layout, workflow_id, iteration)
    if manifest is None or name not in manifest.files():
        return None
    path = shots_dir(layout, workflow_id, iteration) / name
    try:
        if is_link(path) or not path.is_file() or path.stat().st_size > MAX_SERVED_BYTES:
            return None
        return path.read_bytes()
    except OSError:
        return None


def prune_cache(layout: CopyLayout, keep_baselines: set[str]) -> int:
    """Remove the cached "before" shots of baselines no live version of the copy uses any more.
    Returns how many baseline folders were removed."""
    cache = layout.path / CACHE_DIR
    if not cache.is_dir() or is_link(cache):
        return 0
    removed = 0
    for child in sorted(cache.iterdir()):
        if child.name in keep_baselines or is_link(child) or not child.is_dir():
            continue
        confined_rmtree(child, layout.path)
        removed += 1
    return removed
