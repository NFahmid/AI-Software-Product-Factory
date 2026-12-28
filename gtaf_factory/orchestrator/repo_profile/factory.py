"""Building a ``RepoProfileService`` from the environment, or ``None`` when profiling cannot run.

Profiling is optional, so "cannot run" is not an error: the PM Agent simply runs without a profile.
It runs only when everything the delivery half would need to read the repository is set:

* ``REPO_PROFILE_ENABLED`` is not turned off;
* ``GITLAB_TARGET_PROJECT``, the GitLab tokens and ``GITLAB_BASE_BRANCH`` are set (the base branch
  is never guessed, as for delivery);
* the project is on ``ENGINEERING_ALLOWED_PROJECTS``: the same allow-list that decides which
  repositories the factory may work on also decides which it may read.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import ValidationError
from sqlalchemy.orm import Session

from gtaf_factory.agents.environment.agent import EnvironmentAgent
from gtaf_factory.agents.repo_profile.agent import RepoProfileAgent
from gtaf_factory.database.config import Settings
from gtaf_factory.database.config import settings as app_settings
from gtaf_factory.factory_common.progress import ProgressSink
from gtaf_factory.integrations.gitlab.config import GitLabSettings
from gtaf_factory.integrations.gitlab.errors import ConfigurationError
from gtaf_factory.integrations.gitlab.service import GitLabService
from gtaf_factory.integrations.gitlab.workspace import WorkspaceManager
from gtaf_factory.integrations.llm.provider import LLMProvider
from gtaf_factory.orchestrator.engineer.run_models import EngineeringSettings
from gtaf_factory.orchestrator.repo_profile.service import RepoProfileService
from gtaf_factory.policy_engine import PolicyEngine


def build_repo_profile_service(
    db: Session,
    llm_factory: Callable[[], LLMProvider],
    *,
    config: Settings = app_settings,
    gitlab_settings: GitLabSettings | None = None,
    gitlab_service: GitLabService | None = None,
    engineering_settings: EngineeringSettings | None = None,
    policy: PolicyEngine | None = None,
    stack_onboarding: bool = False,
    progress: ProgressSink | None = None,
) -> RepoProfileService | None:
    if not config.repo_profile_enabled:
        return None
    try:
        gl = gitlab_settings or GitLabSettings()
        target = gl.require_target_project()
        gl.require_tokens()
        if gl.base_branch_override is None:
            return None
        eng = engineering_settings or EngineeringSettings()
        if target.casefold() not in {p.casefold() for p in eng.allowed_projects}:
            return None
        engine = policy or PolicyEngine.from_directory(
            None, workspace_root=gl.factory_workspace_root
        )
        llm = llm_factory()
        return RepoProfileService(
            db,
            gitlab_service or GitLabService(gl, policy=engine),
            WorkspaceManager(gl.factory_workspace_root),
            RepoProfileAgent(llm),
            config,
            policy=engine,
            stack_onboarding=stack_onboarding,
            progress=progress,
            # Asked only for folders whose own files do not say how they are tested.
            environment_agent=EnvironmentAgent(llm),
        )
    except (ConfigurationError, ValidationError):
        # Unusable GitLab settings are the delivery half's problem to report; profiling is optional.
        return None
