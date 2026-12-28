"""Pure Meta-Diagnostician Agent: localizes upstream factory stage blame from workflow traces."""

from __future__ import annotations

from dataclasses import dataclass

from gtaf_factory.agents.common.project_context import _fence
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMRole
from gtaf_factory.prompts.meta_diagnostician import CURRENT_PROMPT_VERSION, render_system_prompt

AGENT_TYPE = "meta_diagnostician"


@dataclass(frozen=True, slots=True)
class MetaDiagnosticianOutput:
    raw_content: str
    prompt_version: str
    model: str
    provider: str
    response: LLMResponse


class MetaDiagnosticianAgent:
    def __init__(
        self,
        llm: LLMProvider,
        *,
        prompt_version: str = CURRENT_PROMPT_VERSION,
        temperature: float = 0.1,
    ) -> None:
        self._llm = llm
        self._prompt_version = prompt_version
        self._temperature = temperature

    @property
    def prompt_version(self) -> str:
        return self._prompt_version

    def diagnose(
        self,
        *,
        workflow_traces: str,
        factory_inventory: str,
        user_guidance: str = "",
        model: str | None = None,
        correction_feedback: str | None = None,
        previous_response: str | None = None,
    ) -> MetaDiagnosticianOutput:
        user_msg = (
            "# Factory Prompt & Validator Inventory (current versions on disk)\n\n"
            f"{_fence(factory_inventory)}\n\n"
            "# Failed Workflow Trace(s) & Evaluation Findings (abstracted data)\n\n"
            f"{_fence(workflow_traces)}\n\n"
        )
        if user_guidance.strip():
            user_msg += f"# Additional Human Guidance\n\n{_fence(user_guidance.strip())}\n\n"
        user_msg += "Return the single JSON improvement proposal object now."

        messages = [
            LLMMessage(role=LLMRole.SYSTEM, content=render_system_prompt(self._prompt_version)),
            LLMMessage(role=LLMRole.USER, content=user_msg),
        ]
        if correction_feedback and previous_response:
            messages.append(LLMMessage(role=LLMRole.ASSISTANT, content=previous_response))
        if correction_feedback:
            messages.append(
                LLMMessage(
                    role=LLMRole.USER,
                    content=(
                        "Your previous JSON proposal was rejected by guardrails. Fix all issues "
                        "below and return ONLY valid JSON:\n\n" + correction_feedback
                    ),
                )
            )
        response = self._llm.complete(messages, model=model, temperature=self._temperature)
        return MetaDiagnosticianOutput(
            raw_content=response.content,
            prompt_version=self._prompt_version,
            model=response.model,
            provider=response.provider,
            response=response,
        )
