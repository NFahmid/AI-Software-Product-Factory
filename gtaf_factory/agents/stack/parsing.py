"""Turn the Stack Agent's raw text into validated toolchain specs, or say exactly what is wrong.

The text is untrusted. It is accepted only if it is one JSON object of the expected shape, names
exactly the toolchains asked for, every toolchain validates as a ``ToolchainSpec`` with an image
layer, and ``gtaf_factory.stacks.validate`` has no error. Otherwise ``StackParseError`` carries a message written
to be sent back to the model as correction feedback.
"""

from __future__ import annotations

import re
from collections.abc import Collection

from pydantic import ValidationError

from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.stacks.spec import ToolchainSpec
from gtaf_factory.stacks.validate import check_toolchain, has_errors

_FENCE = re.compile(r"^\s*```(?:json)?\s*\n(?P<body>.*)\n```\s*$", re.DOTALL)
MAX_RESPONSE_CHARS = 60_000


class StackParseError(ValueError):
    """The response is unusable; the message is correction feedback for the model."""


def extract_json(raw: str) -> object:
    text = raw.strip()
    if len(text) > MAX_RESPONSE_CHARS:
        raise StackParseError(f"the response is {len(text)} characters; keep it much shorter")
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group("body").strip()
    try:
        return parse_model_json(text)[0]
    except ValueError as exc:
        raise StackParseError(
            f"the response is not valid JSON ({exc}); return only the JSON object"
        ) from None


def parse_toolchains(raw: str, expected: Collection[str]) -> list[ToolchainSpec]:
    """The toolchains named in ``expected``, validated; ``StackParseError`` otherwise."""
    data = extract_json(raw)
    if not isinstance(data, dict) or set(data) != {"toolchains"}:
        raise StackParseError('the top level must be exactly {"toolchains": [...]}')
    items = data["toolchains"]
    if not isinstance(items, list) or not items:
        raise StackParseError('"toolchains" must be a non-empty list')
    problems: list[str] = []
    specs: list[ToolchainSpec] = []
    for index, item in enumerate(items):
        label = f"toolchains[{index}]"
        if not isinstance(item, dict):
            problems.append(f"{label}: must be an object")
            continue
        label = f"toolchains[{index}] ({item.get('name', '?')})"
        try:
            spec = ToolchainSpec.model_validate(item)
        except ValidationError as exc:
            for err in exc.errors()[:8]:
                where = ".".join(str(p) for p in err["loc"]) or "<root>"
                problems.append(f"{label}: {where}: {err['msg']}")
            continue
        if spec.builtin:
            problems.append(f"{label}: builtin must not be set")
        if spec.layer is None:
            problems.append(f"{label}: an image layer is required")
        problems += [
            f"{finding}" for finding in check_toolchain(spec) if finding.severity == "error"
        ]
        specs.append(spec)
    names = [s.name for s in specs]
    wanted = set(expected)
    if set(names) != wanted or len(names) != len(set(names)):
        problems.append(
            f"write exactly these toolchains, once each: {sorted(wanted)}; "
            f"you wrote {sorted(names)}"
        )
    if problems:
        raise StackParseError("\n".join(f"- {p}" for p in problems))
    # errors were already collected; this keeps the contract obvious for the caller
    assert not any(has_errors(check_toolchain(s)) for s in specs)
    return specs
