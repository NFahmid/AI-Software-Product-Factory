"""Pure Evaluator Agent: calls the configured LLM to judge applied target-repo changes."""

from __future__ import annotations

from dataclasses import dataclass

from gtaf_factory.agents.common.project_context import _fence
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.integrations.llm.types import LLMMessage, LLMResponse, LLMRole
from gtaf_factory.prompts.evaluator import CURRENT_PROMPT_VERSION, render_system_prompt

AGENT_TYPE = "evaluator"


@dataclass(frozen=True, slots=True)
class EvaluatorOutput:
    raw_content: str
    prompt_version: str
    model: str
    provider: str
    response: LLMResponse


def render_evaluation_input(
    *,
    request_text: str,
    ci_summary: str,
    diff_text: str,
    file_excerpts: str,
    changed_files: tuple[str, ...],
) -> str:
    files_list = "\n".join(f"- {p}" for p in changed_files) or "(no files changed)"
    return (
        "# User's Original Problem Statement\n\n"
        f"{_fence(request_text)}\n\n"
        "# Deterministic CI Gate Summary\n\n"
        f"{_fence(ci_summary)}\n\n"
        f"# Changed Files ({len(changed_files)})\n\n"
        f"{files_list}\n\n"
        "# Unified Git Diff (base..head)\n\n"
        f"{_fence(diff_text or '(empty diff)')}\n\n"
        "# Target Repository File Contents (after copying workflow changes)\n\n"
        f"{_fence(file_excerpts)}\n\n"
        "Return the single JSON evaluation object now."
    )


class EvaluatorAgent:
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

    def evaluate(
        self,
        *,
        request_text: str,
        ci_summary: str,
        diff_text: str,
        file_excerpts: str,
        changed_files: tuple[str, ...],
        model: str | None = None,
        correction_feedback: str | None = None,
        previous_response: str | None = None,
    ) -> EvaluatorOutput:
        messages = [
            LLMMessage(role=LLMRole.SYSTEM, content=render_system_prompt(self._prompt_version)),
            LLMMessage(
                role=LLMRole.USER,
                content=render_evaluation_input(
                    request_text=request_text,
                    ci_summary=ci_summary,
                    diff_text=diff_text,
                    file_excerpts=file_excerpts,
                    changed_files=changed_files,
                ),
            ),
        ]
        if correction_feedback and previous_response:
            messages.append(LLMMessage(role=LLMRole.ASSISTANT, content=previous_response))
        if correction_feedback:
            messages.append(
                LLMMessage(
                    role=LLMRole.USER,
                    content=(
                        "Your previous JSON response failed validation. Return ONLY the corrected "
                        "JSON object:\n\n" + correction_feedback
                    ),
                )
            )
        response = self._llm.complete(messages, model=model, temperature=self._temperature)
        return EvaluatorOutput(
            raw_content=response.content,
            prompt_version=self._prompt_version,
            model=response.model,
            provider=response.provider,
            response=response,
        )

    def judge_workflow(
        self,
        *,
        request_text: str,
        dossier_text: str,
        diff_text: str,
        file_excerpts: str,
        live_text: str,
        images: tuple[str, ...] = (),
        model: str | None = None,
        correction_feedback: str | None = None,
        previous_response: str | None = None,
    ) -> EvaluatorOutput:
        """v2: judge the whole workflow. ``images`` are ``data:image/png;base64`` screenshots."""
        messages = [
            LLMMessage(role=LLMRole.SYSTEM, content=render_system_prompt(self._prompt_version)),
            LLMMessage(
                role=LLMRole.USER,
                content=render_workflow_input(
                    request_text=request_text,
                    dossier_text=dossier_text,
                    diff_text=diff_text,
                    file_excerpts=file_excerpts,
                    live_text=live_text,
                    image_count=len(images),
                ),
                images=tuple(images),
            ),
        ]
        if correction_feedback and previous_response:
            messages.append(LLMMessage(role=LLMRole.ASSISTANT, content=previous_response))
        if correction_feedback:
            messages.append(
                LLMMessage(
                    role=LLMRole.USER,
                    content=(
                        "Your previous JSON response failed validation. Return ONLY the corrected "
                        "JSON object:\n\n" + correction_feedback
                    ),
                )
            )
        response = self._llm.complete(messages, model=model, temperature=self._temperature)
        return EvaluatorOutput(
            raw_content=response.content,
            prompt_version=self._prompt_version,
            model=response.model,
            provider=response.provider,
            response=response,
        )


def render_workflow_input(
    *,
    request_text: str,
    dossier_text: str,
    diff_text: str,
    file_excerpts: str,
    live_text: str,
    image_count: int = 0,
) -> str:
    shots = (
        f"\n\n{image_count} screenshot(s) from the live walk are attached, in the order listed "
        "in the live evidence section."
        if image_count
        else ""
    )
    return (
        "# User's raw request (the yardstick)\n\n"
        f"{_fence(request_text)}\n\n"
        "# The workflow, stage by stage\n\n"
        f"{_fence(dossier_text)}\n\n"
        "# Final change: unified diff (base..head)\n\n"
        f"{_fence(diff_text or '(no diff: the workflow produced no change)')}\n\n"
        "# Final code: numbered file contents at the head commit\n\n"
        f"{_fence(file_excerpts or '(not available)')}\n\n"
        "# Live run evidence\n\n"
        f"{_fence(live_text or 'NOT RUN LIVE: judge from the code only.')}"
        f"{shots}\n\n"
        "Return the single JSON evaluation object now."
    )
