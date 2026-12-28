"""Read the JSON object a model answered with, repairing the slips models actually make.

A model that is told to answer with one JSON object sometimes answers with something a strict parser
refuses: the object wrapped in a Markdown fence or in a sentence, a quote inside a string value that
was not escaped (``"text with "quotes" in it"``), an invalid escape (``\\u12`` or a lone
backslash), a raw line break inside a string, or a comma before a closing bracket. Each used to
burn a whole generate-validate attempt (minutes and money) for a formatting slip, with the content
itself fine.

``parse_model_json`` first tries the text as it is. Only when that fails does it repair, and the
repair is a single conservative pass over the text. Valid JSON is therefore never changed. When even
the repaired text does not parse, the error of the *original* text is raised, so the correction
feedback sent back to the model names what was really wrong.

The repair never invents content: it escapes, removes a trailing comma, or drops text outside the
outermost object. A reply that was cut off in the middle is not completed (that content is missing,
not misformatted).
"""

from __future__ import annotations

import json
import re
from typing import Any

from gtaf_factory.factory_common.redaction import get_logger

logger = get_logger(__name__)

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
_VALID_ESCAPES = frozenset('"\\/bfnrtu')
_HEX = frozenset("0123456789abcdefABCDEF")


def strip_fence(text: str) -> str:
    """The text without a Markdown code fence around it."""
    return _FENCE_RE.sub("", text.strip()).strip()


def extract_object(text: str) -> str:
    """The outermost ``{...}`` of ``text`` (a reply that wraps the object in a sentence), or the
    text itself when it holds no such pair."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return text
    return text[start : end + 1]


def _next_significant(text: str, index: int) -> str:
    """The next character after ``index`` that is not whitespace ('' at the end)."""
    n = len(text)
    while index < n and text[index] in " \t\r\n":
        index += 1
    return text[index] if index < n else ""


def repair(text: str) -> str:
    """One pass over ``text`` that fixes the slips listed in the module docstring.

    Inside a string, a quote that is not followed (after spaces) by ``,``, ``}``, ``]`` or ``:`` is
    taken as part of the value and escaped; that is the usual shape of an unescaped quote. Outside
    strings, a comma directly before ``}`` or ``]`` is removed.
    """
    out: list[str] = []
    in_string = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if not in_string:
            if ch == '"':
                in_string = True
                out.append(ch)
            elif ch == ",":
                # a trailing comma: drop it when only whitespace separates it from the closer
                if _next_significant(text, i + 1) in ("}", "]"):
                    pass
                else:
                    out.append(ch)
            else:
                out.append(ch)
            i += 1
            continue
        # inside a string
        if ch == "\\":
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt == "u":
                digits = text[i + 2 : i + 6]
                if len(digits) == 4 and all(c in _HEX for c in digits):
                    out.append(text[i : i + 6])
                    i += 6
                else:
                    out.append(
                        "\\\\u"
                    )  # not a real unicode escape: keep the text, escape the slash
                    i += 2
            elif nxt in _VALID_ESCAPES and nxt != "":
                out.append(ch + nxt)
                i += 2
            else:
                out.append("\\\\")  # a lone backslash
                i += 1
        elif ch == '"':
            follower = _next_significant(text, i + 1)
            if follower in (",", "}", "]", ":", ""):
                in_string = False
                out.append(ch)
            else:
                out.append('\\"')  # a quote inside the value
            i += 1
        elif ch == "\n":
            out.append("\\n")
            i += 1
        elif ch == "\r":
            out.append("\\r")
            i += 1
        elif ch == "\t":
            out.append("\\t")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_model_json(text: str) -> tuple[Any, bool]:
    """``(value, repaired)`` for the JSON in a model reply.

    ``repaired`` is True when the text only parsed after the repair pass (or after dropping text
    around the object). Raises ``json.JSONDecodeError`` with the error of the original text when
    the reply cannot be read even then.
    """
    stripped = strip_fence(text)
    try:
        return json.loads(stripped), False
    except json.JSONDecodeError as original:
        candidate = extract_object(stripped)
        attempts = [candidate] if candidate != stripped else []
        attempts.append(repair(candidate))
        for index, attempt in enumerate(attempts):
            try:
                value = json.loads(attempt, strict=False)
            except json.JSONDecodeError:
                continue
            logger.warning(
                "model JSON needed repair (%s): %s",
                "text around the object" if (index == 0 and len(attempts) == 2) else "escaping",
                str(original)[:120],
            )
            return value, True
        raise original from None


# --- key repair -----------------------------------------------------------------------------------
#
# A model sometimes damages a field *name* while the value is fine ("descri ption", "lev el",
# "accepptance_criteria_ref"). Each such slip used to fail a whole generate-validate attempt (and
# a long answer often had several). The repair below renames only a key the schema does not know,
# and only to a field of the same object that it clearly means: the same name with the whitespace
# removed, or the single field it is a near-certain misspelling of. It never touches values or
# keys the schema knows, and never overwrites a field that is already present.

_KEY_SIMILARITY = 0.88


def _model_types(annotation: Any) -> list[Any]:
    """The pydantic model classes inside an annotation (``list[X]``, ``X | None`` ...)."""
    from pydantic import BaseModel

    found: list[Any] = []
    stack = [annotation]
    while stack:
        item = stack.pop()
        if isinstance(item, type) and issubclass(item, BaseModel):
            found.append(item)
        else:
            stack.extend(getattr(item, "__args__", ()) or ())
    return found


def _closest_field(key: str, fields: list[str]) -> str | None:
    import difflib

    squeezed = re.sub(r"\s+", "", key)
    if squeezed in fields:
        return squeezed
    scored = sorted(
        ((difflib.SequenceMatcher(None, squeezed, name).ratio(), name) for name in fields),
        reverse=True,
    )
    if not scored or scored[0][0] < _KEY_SIMILARITY:
        return None
    if len(scored) > 1 and scored[1][0] >= _KEY_SIMILARITY:
        return None  # two fields are as likely: do not guess
    return scored[0][1]


def repair_keys(value: Any, model: Any) -> int:
    """Rename damaged field names in ``value`` (changed in place) to ``model``'s fields.

    Returns how many keys were renamed.
    """
    renamed = 0
    if isinstance(value, dict) and hasattr(model, "model_fields"):
        fields = list(model.model_fields)
        for key in list(value):
            if key in fields or not isinstance(key, str):
                continue
            target = _closest_field(key, fields)
            if target is not None and target not in value:
                value[target] = value.pop(key)
                renamed += 1
                logger.warning("model JSON key repaired: %r -> %r", key[:60], target)
        for name, info in model.model_fields.items():
            if name in value:
                for nested in _model_types(info.annotation):
                    renamed += repair_keys(value[name], nested)
    elif isinstance(value, list):
        for item in value:
            renamed += repair_keys(item, model)
    return renamed
