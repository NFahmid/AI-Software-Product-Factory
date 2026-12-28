"""Runs the PM Agent evaluation cases against a given ``LLMProvider``.

Structural, not semantic: each check verifies something a prompt
regression could silently break (parseable output, schema validity, no
invented research id, exactly one opportunity/story) — never "is this
good writing." Deliberately outside ``tests/`` (``pyproject.toml``'s
``testpaths = ["tests"]``) since it is meant to be run on demand against
a real provider, not as part of every CI run; the purpose is not to prove that the LLM
is perfect.

Usage (uses the real configured provider — costs real tokens):

    python -m gtaf_factory.evals.pm.run
"""

from dataclasses import dataclass

from gtaf_factory.agents.pm.agent import PMAgent
from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.evals.pm.cases import CASES, PMEvalCase
from gtaf_factory.integrations.llm.factory import build_llm_provider
from gtaf_factory.orchestrator.pm.parsing import PMOutputParseError, parse_pm_output
from gtaf_factory.orchestrator.validation import ArtefactValidator


@dataclass
class PMEvalCaseResult:
    case_name: str
    parsed: bool
    opportunity_valid: bool
    user_story_valid: bool
    single_opportunity: bool
    no_hallucinated_research_id: bool
    notes: list[str]

    @property
    def passed(self) -> bool:
        return (
            self.parsed
            and self.opportunity_valid
            and self.user_story_valid
            and self.single_opportunity
            and self.no_hallucinated_research_id
        )


def run_case(agent: PMAgent, validator: ArtefactValidator, case: PMEvalCase) -> PMEvalCaseResult:
    notes: list[str] = []
    output = agent.generate(case.input_data)

    try:
        parsed = parse_pm_output(output.raw_content)
    except PMOutputParseError as exc:
        notes.append(f"parse error: {exc}")
        return PMEvalCaseResult(case.name, False, False, False, False, False, notes)

    opportunity_result = validator.validate(ArtefactType.PRODUCT_OPPORTUNITY, parsed.opportunity)
    if not opportunity_result.valid:
        notes.append(f"opportunity invalid: {[e.to_dict() for e in opportunity_result.errors]}")

    # Reference validation is skipped here (no repository) — this harness
    # checks the PM Agent's raw output shape, not the orchestration
    # layer's UUID-substitution behaviour (covered by
    # tests/test_pm_agent_service.py).
    story_result = validator.validate(ArtefactType.USER_STORY, _story_with_placeholder_refs(parsed))
    if not story_result.valid:
        notes.append(f"user_story invalid: {[e.to_dict() for e in story_result.errors]}")

    single_opportunity = (
        isinstance(parsed.opportunity, dict) and "opportunity_id" in parsed.opportunity
    )
    if not single_opportunity:
        notes.append("expected exactly one opportunity object")

    cited_research_ids = set(parsed.user_story.get("source_research_ids", [])) | set(
        parsed.opportunity.get("source_research_ids", [])
    )
    allowed = {case.research_id_given} if case.research_id_given else set()
    hallucinated = cited_research_ids - allowed
    if hallucinated:
        notes.append(f"cited research id(s) not given in input: {hallucinated}")

    return PMEvalCaseResult(
        case_name=case.name,
        parsed=True,
        opportunity_valid=opportunity_result.valid,
        user_story_valid=story_result.valid,
        single_opportunity=single_opportunity,
        no_hallucinated_research_id=not hallucinated,
        notes=notes,
    )


def _story_with_placeholder_refs(parsed) -> dict:
    """Swap human-readable refs for a syntactically valid UUID placeholder.

    Reference *existence* is out of scope for this harness (see
    docstring above) — only structural validity of the rest of the
    payload is being checked here, so a placeholder UUID avoids a
    spurious schema failure on the (expected) human-readable
    ``source_opportunity_ids``/``source_research_ids`` the raw model
    output still carries at this stage.
    """
    import uuid

    story = dict(parsed.user_story)
    if story.get("source_opportunity_ids"):
        story["source_opportunity_ids"] = [
            str(uuid.uuid4()) for _ in story["source_opportunity_ids"]
        ]
    if story.get("source_research_ids"):
        story["source_research_ids"] = [str(uuid.uuid4()) for _ in story["source_research_ids"]]
    return story


def main() -> None:
    provider = build_llm_provider()
    agent = PMAgent(provider)
    validator = ArtefactValidator()

    results = [run_case(agent, validator, case) for case in CASES]

    for result in results:
        status = "PASS" if result.passed else "FAIL"
        print(f"[{status}] {result.case_name}")
        for note in result.notes:
            print(f"    - {note}")

    passed = sum(1 for r in results if r.passed)
    print(f"\n{passed}/{len(results)} eval cases passed.")


if __name__ == "__main__":
    main()
