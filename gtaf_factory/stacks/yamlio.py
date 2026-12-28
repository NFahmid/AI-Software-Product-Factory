"""Strict YAML for the stack registry: the same rules as the policy files.

Stack files are data a person approved (and, for a new stack, an LLM drafted), so the reader is as
strict as ``gtaf_factory.policy_engine.loader``: no anchors, aliases, explicit tags or duplicate keys, only
string keys, a size limit. It is repeated here (a few lines) because ``policy_engine`` imports this
package, and a dependency the other way would be a cycle.
"""

from __future__ import annotations

from typing import Any

import yaml
from yaml.constructor import ConstructorError
from yaml.events import AliasEvent, CollectionStartEvent, ScalarEvent
from yaml.nodes import MappingNode, Node

MAX_FILE_BYTES = 128 * 1024


class StackFileError(ValueError):
    """A stack file is not valid; the message names the file."""


class _StrictLoader(yaml.SafeLoader):
    def compose_node(self, parent: Node | None, index: Any) -> Node | None:  # type: ignore[override]
        event = self.peek_event()
        if isinstance(event, AliasEvent):
            raise ConstructorError(None, None, "YAML aliases are not allowed", event.start_mark)
        if getattr(event, "anchor", None) is not None:
            raise ConstructorError(None, None, "YAML anchors are not allowed", event.start_mark)
        tag = getattr(event, "tag", None)
        if tag is not None:
            explicit = (isinstance(event, ScalarEvent) and not any(event.implicit)) or (
                isinstance(event, CollectionStartEvent) and not event.implicit
            )
            if explicit:
                raise ConstructorError(
                    None, None, f"explicit YAML tags are not allowed ({tag})", event.start_mark
                )
        return super().compose_node(parent, index)  # type: ignore[no-any-return]

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:  # type: ignore[override]
        seen: set[Any] = set()
        for key_node, _value_node in node.value:
            key = self.construct_object(key_node, deep=deep)  # type: ignore[no-untyped-call]
            if not isinstance(key, str):
                raise ConstructorError(
                    None, None, f"mapping keys must be strings, got {key!r}", key_node.start_mark
                )
            if key in seen:
                raise ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load_mapping(text: str, *, source: str) -> dict[str, Any]:
    """The top-level mapping of ``text``; raises ``StackFileError`` naming ``source`` otherwise."""
    if len(text.encode("utf-8")) > MAX_FILE_BYTES:
        raise StackFileError(f"{source}: the file is larger than {MAX_FILE_BYTES} bytes")
    try:
        data = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - strict SafeLoader subclass
    except yaml.YAMLError as exc:
        raise StackFileError(f"{source}: invalid YAML: {exc}") from None
    if not isinstance(data, dict):
        raise StackFileError(f"{source}: the top level must be a mapping")
    return data
