"""The Reviewer Agent: a pure reasoning step over a ``ReviewContext``.

Pure agent-layer component per docs/architecture.md §1.2, like ``gtaf_factory.agents.pm.agent.PMAgent``: it
builds the prompt, calls the configured ``LLMProvider`` and returns the raw model text. It
never touches the database, never persists anything and never decides whether its own output
is valid (that is ``gtaf_factory.orchestrator.review.service.ReviewService`` plus the guardrails in
``gtaf_factory.agents.reviewer.validator``).

What it cannot do, by construction: it is given no tools, no code execution, no repository
access and no GitLab or other credentials. Its whole input is the rendered ``ReviewContext``;
its whole output is text. The only thing it holds is an ``LLMProvider``, and the provider is
built from the Reviewer's own settings (``reviewer_llm_provider`` / ``reviewer_llm_model``), so
a different model than the Engineering Agent's is a configuration change, not a code change.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from gtaf_factory.agents.reviewer.context import ReviewContext
from gtaf_factory.agents.reviewer.render import render_review_input
from gtaf_factory.integrations.llm.provider import LLMProvider, consume_stream
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMRole
from gtaf_factory.prompts.reviewer import (
    ATTACHMENTS_PROMPT_VERSION,
    CURRENT_PROMPT_VERSION,
    render_system_prompt,
)

AGENT_TYPE = "reviewer"

DEFAULT_TEMPERATURE = 0.1


@dataclass(frozen=True, slots=True)
class ReviewerAgentOutput:
    """Untrusted raw model output and the metadata needed by orchestration."""

    raw_content: str
    prompt_version: str
    model: str
    provider: str
    response: LLMResponse
    context_sha256: str  # hash of the exact user message the model saw


class ReviewerAgent:
    """Turns one ``ReviewContext`` into one raw review completion."""

    def __init__(
        self,
        llm: LLMProvider,
        prompt_version: str = CURRENT_PROMPT_VERSION,
        temperature: float = DEFAULT_TEMPERATURE,
    ) -> None:
        self._llm = llm
        self._prompt_version = prompt_version
        self._temperature = temperature

    def prompt_version_for(self, context: ReviewContext) -> str:
        """The prompt this context is reviewed with: the attachment one when the request has
        files, unless an older prompt was chosen explicitly."""
        if context.attachments and self._prompt_version == CURRENT_PROMPT_VERSION:
            return ATTACHMENTS_PROMPT_VERSION
        return self._prompt_version

    def generate(
        self,
        context: ReviewContext,
        model: str | None = None,
        correction_feedback: str | None = None,
        previous_response: str | None = None,
        on_token: Callable[[str], None] | None = None,
        on_thinking: Callable[[int], None] | None = None,
    ) -> ReviewerAgentOutput:
        """Run one review attempt.

        ``correction_feedback`` is the validation-error or guardrail summary from a previous
        failed attempt, appended as an extra user turn (never merged into the system prompt, so
        a retry cannot alter the fixed review rules). ``previous_response`` is the rejected
        answer, replayed as an assistant turn so the model corrects it rather than starting over.
        ``on_token``, when given, receives the answer as it is generated; the output is the same.
        """
        rendered = render_review_input(context)
        version = self.prompt_version_for(context)
        messages = [
            LLMMessage(role=LLMRole.SYSTEM, content=render_system_prompt(version)),
            LLMMessage(role=LLMRole.USER, content=rendered.text),
        ]
        if correction_feedback and previous_response:
            messages.append(LLMMessage(role=LLMRole.ASSISTANT, content=previous_response))
        if correction_feedback:
            messages.append(
                LLMMessage(
                    role=LLMRole.USER,
                    content=(
                        "Your previous response was rejected for these reasons. Return a "
                        "corrected JSON object that fixes every issue below, in the same strict "
                        "output format. Your review must still rest only on the evidence in the "
                        "review request; do not change a verdict just to satisfy the checker "
                        "unless the evidence supports it:\n\n" + correction_feedback
                    ),
                )
            )

        if on_token is None:
            response = self._llm.complete(messages, model=model, temperature=self._temperature)
        else:
            response = consume_stream(
                self._llm.stream(messages, model=model, temperature=self._temperature),
                on_token,
                on_thinking,
            )
        return ReviewerAgentOutput(
            raw_content=response.content,
            prompt_version=version,
            model=response.model,
            provider=response.provider,
            response=response,
            context_sha256=rendered.sha256,
        )
