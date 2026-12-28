"""PM Agent prompt evaluation cases.

The purpose of these cases is not to prove
the LLM is perfect — it is to verify that the PM prompt consistently
encourages evidence preservation, problem/solution separation,
constrained scope, structured output, and traceability. Each case is a
``PMAgentInput`` plus a set of checks a completion should satisfy; the
checks are structural (parseable, schema-valid, references preserved),
not semantic judgments about writing quality, so they can run against a
real provider without becoming flaky.

Not part of the pytest suite (``pyproject.toml``'s ``testpaths =
["tests"]`` does not include ``evals/``) — see ``evals/pm/run.py`` for
the harness that executes these against a configured ``LLMProvider``.
"""

from dataclasses import dataclass

from gtaf_factory.agents.pm.input import PMAgentInput, ProblemStatementInput, ResearchArtefactInput


@dataclass(frozen=True, slots=True)
class PMEvalCase:
    name: str
    description: str
    input_data: PMAgentInput
    research_id_given: str | None
    """The only research ID (if any) the case's input actually supplies —
    used to check the completion never cites a different one."""


CASES: list[PMEvalCase] = [
    PMEvalCase(
        name="clear_problem",
        description="A specific, unambiguous problem statement with no research backing.",
        input_data=ProblemStatementInput(
            title="Users lose progress after a missed session",
            description=(
                "When a user misses a scheduled reading session, their streak resets "
                "and they must restart from the beginning instead of continuing."
            ),
        ),
        research_id_given=None,
    ),
    PMEvalCase(
        name="research_backed_problem",
        description="A Research artefact with concrete evidence and a source id.",
        input_data=ResearchArtefactInput(
            research_id="R-001",
            problem="Users miss scheduled reading sessions and lose progress.",
            evidence=[
                "73% of users who miss a session do not return within 7 days.",
                "Support tickets mention 'lost my streak' 40 times in the last month.",
            ],
            affected_users=["registered readers with an active streak"],
            confidence="high",
        ),
        research_id_given="R-001",
    ),
    PMEvalCase(
        name="ambiguous_problem",
        description="A vague problem statement that names no specific mechanism or user need.",
        input_data=ProblemStatementInput(
            title="Engagement seems low",
            description="Something feels off with how people use the app lately.",
        ),
        research_id_given=None,
    ),
    PMEvalCase(
        name="broad_problem",
        description="A problem spanning many areas, to check the story stays MVP-sized.",
        input_data=ProblemStatementInput(
            title="Onboarding needs work",
            description=(
                "Users struggle across signup, first login, profile setup, "
                "notifications, and the dashboard — everything feels disjointed."
            ),
        ),
        research_id_given=None,
    ),
    PMEvalCase(
        name="implied_unsupported_solution",
        description=(
            "A problem statement that names a specific fix the human wants, "
            "to check the agent still starts from the problem rather than "
            "treating the implied solution as an unquestioned requirement."
        ),
        input_data=ProblemStatementInput(
            title="Add a leaderboard",
            description=("Users seem to lose motivation over time. We should add a leaderboard."),
        ),
        research_id_given=None,
    ),
    PMEvalCase(
        name="multiple_possible_opportunities",
        description=(
            "A problem statement that could plausibly be addressed several "
            "different ways, to check the agent commits to exactly one."
        ),
        input_data=ProblemStatementInput(
            title="Users miss reading sessions",
            description=(
                "Users report missing scheduled reading sessions for various reasons: "
                "forgetting, being too busy, or not finding the reminder useful."
            ),
        ),
        research_id_given=None,
    ),
]
