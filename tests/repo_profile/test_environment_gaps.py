"""Profiling asks the Environment Agent for the checks of folders the repository's files leave
untested, records the call, and carries on without them when the agent fails."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.agents.environment.agent import EnvironmentAgent
from gtaf_factory.agents.repo_profile.facts import collect_facts
from gtaf_factory.database.models.agent_execution import AgentExecution
from tests.fakes.llm_provider import FakeLLMProvider
from tests.repo_profile.support import Env, db, env, make_workflow  # noqa: F401


def two_parts(root: Path) -> Path:
    files = {
        "api/requirements.txt": "django\n",
        "api/manage.py": "",
        # No test script: neither the files nor the stack detector say how web/ is tested.
        "web/package.json": json.dumps({"name": "web", "scripts": {"build": "vite build"}}),
        "AGENTS.md": "# Agents\n\n## Tests\n\n```\ncd api\npython -m pytest\n```\n",
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def run_gaps(env: Env, db: Session, responses: list[str], tmp_path: Path):  # type: ignore[no-untyped-def]  # noqa: F811
    root = two_parts(tmp_path / "repo")
    collected = collect_facts(root)
    fake = FakeLLMProvider(responses=responses)
    service = env.service(db, FakeLLMProvider(responses=[]))
    service._environment_agent = EnvironmentAgent(fake)  # noqa: SLF001
    workflow = make_workflow(db)
    filled = service._fill_check_gaps(workflow.workflow_id, collected, root)  # noqa: SLF001
    return collected, filled, fake, workflow


def test_the_untested_folder_gets_the_agents_checks(
    env: Env,  # noqa: F811
    db: Session,  # noqa: F811
    tmp_path: Path,
) -> None:
    answer = json.dumps(
        {"components": [{"directory": "web", "checks": [{"kind": "test", "command": "npm test"}]}]}
    )

    before, after, fake, workflow = run_gaps(env, db, [answer], tmp_path)

    assert [(h.directory, h.command) for h in before.facts.validation_commands] == [
        ("api", "python -m pytest")
    ]
    assert [(h.directory, h.command, h.source) for h in after.facts.validation_commands] == [
        ("api", "python -m pytest", "AGENTS.md"),
        ("web", "npm test", "environment-agent"),
    ]
    assert len(fake.calls) == 1
    execution = db.scalars(
        select(AgentExecution).where(
            AgentExecution.workflow_id == workflow.workflow_id,
            AgentExecution.agent_type == "environment",
        )
    ).one()
    assert execution.status.value == "SUCCEEDED"


def test_refused_commands_go_back_once_and_the_corrected_answer_is_used(
    env: Env,  # noqa: F811
    db: Session,  # noqa: F811
    tmp_path: Path,
) -> None:
    first = json.dumps(
        {
            "components": [
                {"directory": "web", "checks": [{"kind": "test", "command": "npm run dev"}]}
            ]
        }
    )
    second = json.dumps(
        {"components": [{"directory": "web", "checks": [{"kind": "test", "command": "npm test"}]}]}
    )

    _, after, fake, _ = run_gaps(env, db, [first, second], tmp_path)

    assert len(fake.calls) == 2
    assert "npm run dev" in fake.calls[1][-1].content  # the refusal was sent back
    assert [h.command for h in after.facts.validation_commands][-1] == "npm test"


def test_a_failing_agent_leaves_the_facts_as_they_were(
    env: Env,  # noqa: F811
    db: Session,  # noqa: F811
    tmp_path: Path,
) -> None:
    before, after, _, workflow = run_gaps(env, db, [], tmp_path)  # no answer: the call fails

    assert after.facts == before.facts
    execution = db.scalars(
        select(AgentExecution).where(
            AgentExecution.workflow_id == workflow.workflow_id,
            AgentExecution.agent_type == "environment",
        )
    ).one()
    assert execution.status.value == "FAILED"
