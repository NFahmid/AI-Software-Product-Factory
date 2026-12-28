"""The project's measured look, as one plain JSON document the UI check reads.

Standard library only (see ``classes``). Built on the host from the pinned profile's style facts
(``StyleFacts.model_dump()``) and, when there is one, the design's ``ui_consistency`` section; then
either used directly (the CI gate) or written next to the checker in the Engineer's sandbox
(``.git/ai-factory/ui-vocab.json``), so both judge with exactly the same data.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

VOCAB_VERSION = 1


def _list(data: Mapping[str, Any], key: str) -> list[Any]:
    value = data.get(key)
    return list(value) if isinstance(value, list) else []


def build_vocab(
    style: Mapping[str, Any],
    *,
    base: str,
    design: Mapping[str, Any] | None = None,
    page_dirs: tuple[str, ...] = ("pages", "app", "routes", "views", "screens"),
) -> dict[str, Any]:
    """The checker's input: classes in use, tokens, shell, element usage, recipes, habits."""
    components = {c["path"]: c["name"] for c in _list(style, "components")}
    for entry in _list(style, "ui_index"):
        if entry.get("kind") in ("component", "layout") and entry["path"] not in components:
            stem = entry["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
            components[entry["path"]] = "".join(
                p.capitalize() for p in stem.replace("_", "-").split("-")
            )
    return {
        "version": VOCAB_VERSION,
        "base": base,
        "uses_tailwind": bool(style.get("uses_tailwind")),
        "ui_files": int(style.get("ui_files_scanned") or 0),
        "classes": {u["name"]: u["count"] for u in _list(style, "class_vocabulary")},
        "variants": {u["name"]: u["count"] for u in _list(style, "variants")},
        "tokens": [
            {
                "theme_key": t.get("theme_key", ""),
                "name": t["name"],
                "value": t.get("value", ""),
                "broken": bool(t.get("broken")),
                "broken_reason": t.get("broken_reason", ""),
                "used": int(t.get("used") or 0),
            }
            for t in _list(style, "defined_tokens")
        ],
        "arbitrary": {u["name"]: u["count"] for u in _list(style, "arbitrary_values")},
        "literal_colors": int(style.get("literal_colors") or 0),
        "inline_styles": int(style.get("inline_styles") or 0),
        "shell": style.get("page_shell"),
        "element_usage": _list(style, "element_usage"),
        "recipes": _list(style, "recipes"),
        "compositions": _list(style, "compositions"),
        "call_sites": _list(style, "call_sites"),
        "components": [{"path": p, "name": n} for p, n in sorted(components.items())],
        "dependencies": _list(style, "ui_dependencies"),
        "page_dirs": list(page_dirs),
        "habits": dict(style.get("habits") or {}),
        "design": dict(design) if design else None,
    }


__all__ = ["VOCAB_VERSION", "build_vocab"]
