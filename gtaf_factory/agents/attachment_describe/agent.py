"""The attachment description agent: one image in, its description out.

Pure agent layer: builds the messages, calls the vision provider, parses and validates the answer
(one correction retry on an answer that is invalid or too long). It never touches the database or
files; ``gtaf_factory.orchestrator.attachments.describe`` gives it the image and records the cost.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field

from pydantic import ValidationError

from gtaf_factory.factory_common.json_repair import parse_model_json
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMRole
from gtaf_factory.prompts.attachment_describe import CURRENT_PROMPT_VERSION, render_system_prompt
from gtaf_factory.schemas.attachment_notes import AttachmentNotes, render_notes

AGENT_TYPE = "attachment_describe"
_ATTEMPTS = 2


@dataclass(frozen=True)
class DescribeOutput:
    #: The rendered description; None when no valid one was given.
    text: str | None
    error: str | None
    prompt_version: str
    responses: list[LLMResponse] = field(default_factory=list)


def _parse(raw: str, max_chars: int) -> str:
    if "{" not in raw or "}" not in raw:
        raise ValueError("the answer holds no JSON object")
    parsed, _repaired = parse_model_json(raw)
    text = render_notes(AttachmentNotes.model_validate(parsed))
    if len(text) > max_chars:
        raise ValueError(
            f"the description is {len(text):,} characters; keep it under {max_chars:,}"
        )
    return text


class AttachmentDescribeAgent:
    def __init__(self, llm: LLMProvider, *, temperature: float = 0.0) -> None:
        self._llm = llm
        self._temperature = temperature

    def describe(
        self,
        image: bytes,
        media_type: str,
        purpose: str,
        *,
        max_chars: int,
        responses: list[LLMResponse] | None = None,
    ) -> DescribeOutput:
        """Describe ``image``. ``responses`` collects every answer as it arrives, so that a
        caller can still count the cost when a later call raises."""
        responses = [] if responses is None else responses
        data_uri = f"data:{media_type};base64,{base64.b64encode(image).decode('ascii')}"
        messages = [
            LLMMessage(role=LLMRole.SYSTEM, content=render_system_prompt(max_chars)),
            LLMMessage(
                role=LLMRole.USER,
                content=f'The person attached this image as: "{purpose}".',
                images=(data_uri,),
            ),
        ]
        error: str | None = None
        for _ in range(_ATTEMPTS):
            response = self._llm.complete(messages, temperature=self._temperature)
            responses.append(response)
            try:
                text = _parse(response.content, max_chars)
            except (ValueError, ValidationError) as exc:
                error = f"{type(exc).__name__}: {str(exc)[:400]}"
                messages = [
                    *messages,
                    LLMMessage(role=LLMRole.ASSISTANT, content=response.content),
                    LLMMessage(
                        role=LLMRole.USER,
                        content="That answer was not valid: "
                        + error
                        + "\nReturn only the corrected JSON object.",
                    ),
                ]
                continue
            return DescribeOutput(text, None, CURRENT_PROMPT_VERSION, responses)
        return DescribeOutput(None, error, CURRENT_PROMPT_VERSION, responses)


__all__ = ["AGENT_TYPE", "AttachmentDescribeAgent", "DescribeOutput"]
