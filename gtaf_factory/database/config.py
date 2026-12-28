"""Application configuration, loaded from environment variables / .env.

This is the single source of settings for the whole project (database,
LLM provider, OpenCode, GitLab, sandbox, workflow policy, API) per the
configuration strategy.
"""

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Database ---
    database_url: str = "postgresql+psycopg://gtaf:gtaf@localhost:5432/gtaf_product_factory"

    # --- LLM provider ---
    llm_provider: str = "openrouter"
    llm_model: str = "deepseek/deepseek-v4-pro"
    llm_fallback_models: str = (
        "deepseek/deepseek-r1-0528,"
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free,"
        "nvidia/nemotron-3-super-120b-a12b:free"
    )
    # SecretStr: never shown by repr(), logs or tracebacks; read with ``.get_secret_value()``.
    openrouter_api_key: SecretStr = SecretStr("")
    # The Reviewer is configured apart from the Engineering Agent (RQ4): its own provider and
    # model, and optionally its own credentials and endpoint. ``openrouter`` (the default) or
    # ``openai_compatible`` (any OpenAI-style chat-completions endpoint: set the base URL and key).
    reviewer_llm_provider: str = "openrouter"
    reviewer_llm_model: str = "deepseek/deepseek-v4-pro"
    # A stronger model for stories about who may see or change something (login, roles, owners):
    # the misses of a school-app evaluation were all of that kind. Empty: REVIEWER_LLM_MODEL.
    reviewer_llm_model_access: str = ""
    # Before the Design Agent writes a design, read the code the story is about (a read-only clone)
    # and tell it what the code does today. One extra model call per design.
    investigation_enabled: bool = True
    # Empty: the provider's usual key (OPENROUTER_API_KEY for openrouter).
    reviewer_llm_api_key: SecretStr = SecretStr("")
    # Required for ``openai_compatible``; ignored for ``openrouter``.
    reviewer_llm_base_url: str = ""
    # How independent the Reviewer must be from the Engineering run it reviews:
    #   require_different: refuse to review when it resolves to the same model (the default);
    #   prefer_different:  review anyway, but warn and record it;
    #   allow_same:        no check (local development, the same-model baseline of RQ4).
    # See docs/architecture.md, Reviewer agent, for why the default is the strict one.
    reviewer_independence_policy: Literal["require_different", "prefer_different", "allow_same"] = (
        "require_different"
    )
    # Low, not zero: a correction retry should be able to differ from the rejected answer.
    reviewer_temperature: float = 0.1

    # --- Files attached to a request (orchestrator/attachments) ---
    # Anything larger is refused, never cut short: every agent must be able to read it whole.
    attachment_max_files: int = Field(default=5, ge=1)
    attachment_max_image_bytes: int = Field(default=4 * 1024 * 1024, ge=1)
    attachment_max_text_bytes: int = Field(default=40_000, ge=1)  # all text files together
    # The written description of one image (made by VISUAL_REVIEW_MODEL).
    attachment_max_notes_chars: int = Field(default=4_000, ge=500)

    # --- Visual UI check (orchestrator/ui_check/preview.py) ---
    # Renders changed pages in the preview image and compares them with the reference pages. It
    # runs only for repositories whose validation config has a ``preview`` section.
    ui_preview_enabled: bool = True
    preview_sandbox_image: str = "ai-factory-preview:0.2.0"
    # The preview proxy (npm registry only) and its internal network, apart from the coding
    # sandbox's proxy (sandbox/proxy/docker-compose.sandbox-proxy.yml).
    preview_proxy_network: str = "ai-factory-preview-net"
    preview_proxy_url: str = "http://ai-factory-preview-proxy:8888"
    #: The install proxy's npm registry mirror (EGRESS_MIRRORS in the proxy's compose file). Empty:
    #: npm goes through the forward proxy, which is far slower and can run out of memory.
    preview_npm_registry_url: str = "http://ai-factory-preview-proxy:8889/"
    # A vision-capable OpenRouter model (the text models above cannot read screenshots). No
    # fallback models: a text-only fallback would silently ignore the images.
    visual_review_model: str = "anthropic/claude-sonnet-5.5"
    visual_review_temperature: float = 0.0
    # Where screenshots are kept after the CI checkout is removed (relative: to the cwd).
    ui_preview_report_dir: str = "reports/visual"

    # --- On-device tests (device_testing): the backend a repository's `device_tests:` config uses
    # when it does not name one, and where screenshots and logs are kept (relative: to the cwd).
    # Credentials for a backend (a Firebase service-account file) are read by that backend from
    # the host's environment and never reach a sandbox.
    device_test_backend: str = ""
    device_test_artifacts_dir: str = "reports/device-tests"

    # --- Local copies (orchestrator/local_copies): a persistent clone of the repository per base
    # branch, one saved version per workflow. Only used by the CLI's delivery half. A relative
    # root is resolved against the factory folder. The soft limit only warns.
    local_copy_enabled: bool = True
    local_copy_root: str = "local_copies"
    local_copy_soft_limit_gb: float = 5.0

    # --- The running app of a local copy (orchestrator/local_copies/app_session.py): the project's
    # dev server runs in the preview image on an internal network, a gateway container publishes it
    # on 127.0.0.1 only. Off until enabled; needs the gateway image and the two preview networks
    # (README "Running the app"). The lifetime ceiling is separate from the coding agent's.
    local_preview_app_enabled: bool = False
    preview_session_max_seconds: int = Field(default=7200, gt=0, le=28_800)
    preview_session_idle_seconds: int = Field(default=900, gt=0)
    preview_gateway_image: str = "ai-factory-preview-gateway:0.1.0"
    preview_serve_network: str = "ai-factory-preview-serve-net"
    preview_gateway_egress_network: str = "ai-factory-preview-gateway-egress"

    # --- Coding harness (agents/engineer/factory.py): "opencode" or "fake" ---
    coding_harness: str = "opencode"
    # Where the OpenCode process runs: "docker" (the sandbox container, the default) or
    # "host" (a child process of this one; debugging and tests only).
    coding_executor: str = "docker"

    # --- OpenCode ---
    opencode_model: str = "openrouter/deepseek/deepseek-v4.1-flash"
    opencode_timeout_seconds: int = 600
    # Memory for the coding container only (e.g. "3g"). Empty: the security policy's default
    # limit. It may not exceed the policy's memory ceiling; the sandbox refuses a bigger value.
    opencode_sandbox_memory: str = ""

    # GitLab and the sandbox have their own settings classes (integrations.gitlab.config,
    # sandbox.config); they are not duplicated here.

    # --- Workflow policy ---
    # Bounded retries for the PM Agent's own generate-validate loop when
    # its output fails schema/reference validation (distinct from the
    # Engineering<->Review loop, which is bounded by ``review_loop.
    # max_engineering_iterations`` in policies/retry_policy.yaml, the one
    # place that limit is configured). 4 retries = up to 5 total generation attempts.
    pm_max_validation_retries: int = 4
    design_max_validation_retries: int = 4
    # The repo profile step before the PM Agent (see orchestrator/repo_profile). It only runs when
    # the GitLab settings are complete; this is the switch to turn it off anyway.
    repo_profile_enabled: bool = True
    repo_profile_max_validation_retries: int = 4
    # Put masked sample values of the repository's bundled SQLite data (columns that hold personal
    # data are never read) into the profile's grounding facts, so the agents see real values.
    # false: names and counts only. Read by agents/repo_profile/facts.py.
    profile_data_samples_enabled: bool = True
    #: Set a repository's working environment up without asking a person: approve the CI check
    #: list the factory generated, build a missing sandbox image, approve, build and verify a
    #: drafted stack. Every such decision is recorded as made automatically. False: a person
    #: decides each, as before.
    environment_auto_setup: bool = True
    #: Most a workflow may spend on models, all agents together, in US dollars (red-team fixes).
    #: When it is reached the workflow pauses at its stage and a person may add more (a cost
    #: grant, recorded as an approval). 0 switches the cap off.
    workflow_cost_cap_usd: float = 5.0
    #: How many times people may ask the factory to answer the review comments on one Draft MR
    #: (each round gets a fresh engineering budget). After that, the rest is done in GitLab.
    mr_revision_max_rounds: int = 3
    #: Seconds between two reads of GitLab for the Draft MRs that wait for people, run inside the
    #: API server process. 0 (the default): off; ``factory mr sync`` and the menu still sync.
    #: Values from 60 up are used as given; smaller ones are raised to 60.
    mr_sync_interval_seconds: int = 0
    # ----- full automation (``gtaf_factory.automation``; the switch is in the main menu) -----
    #: The defaults of the limits a person can change in the menu's Automation screen. When one is
    #: reached the task ends as failed (or no new task is started) and the service goes on; it
    #: never waits for a person.
    #: Extra engineering runs granted once when the correction loop is used up (0: none).
    automation_max_extra_iterations: int = 2
    #: Most one task may spend in total, cost grants included (US dollars).
    automation_max_cost_per_task_usd: float = 10.0
    #: Most all automated tasks may spend in one day (UTC); no new task starts after that.
    automation_daily_budget_usd: float = 30.0
    #: Draft MRs of automated tasks that may wait for review per repository at once; 0: no limit.
    automation_max_open_mrs_per_repo: int = 3
    #: Most automated tasks started in one day (UTC).
    automation_max_tasks_per_day: int = 20
    #: Temporary failures retried per task (after 5, 15, 60 minutes), then the task fails.
    automation_max_transient_retries: int = 3
    #: Failed tasks in a row after which the service turns full automation off by itself.
    automation_failsafe_consecutive_failures: int = 3
    #: Seconds between two reads of the ClickUp backlog lists.
    automation_poll_seconds: int = 60
    #: The ClickUp status a backlog task must have to be taken.
    automation_pickup_status: str = "ready for ai"
    #: Comma-separated ClickUp user ids whose tasks may be taken; empty: anyone's.
    automation_allowed_creators: str = ""
    #: Everything except pushing a branch and opening the Draft MR (for a first trial).
    automation_dry_run: bool = False
    #: A ``/factory revise`` note on an automated MR from a Developer+ reviewer starts a
    #: revision round by itself (still capped by ``mr_revision_max_rounds``).
    automation_auto_revise: bool = True
    #: Secret GitLab sends in ``X-Gitlab-Token`` with a webhook (``POST /webhooks/gitlab``).
    #: Empty (the default): the endpoint refuses every request. It only triggers a sync of the
    #: matching merge request; nothing in the payload is trusted beyond finding that MR.
    gitlab_webhook_secret: SecretStr = SecretStr("")
    # The Reviewer Agent's own generate-validate loop (invalid JSON, schema or guardrail
    # violations). Independent of the Engineering<->Review loop bound (policies/retry_policy.yaml).
    # None (the default): the retry policy's ``schema_validation.max_correction_attempts``.
    review_max_validation_retries: int | None = None
    # Budget, in bytes, for the patch text put in front of the Reviewer; over it, files are
    # cut or omitted and the context says so explicitly. 60 KB cut a 32-file UI change (69 KB):
    # the largest file, its integration test, was never seen whole and every review blocked on it.
    review_max_diff_bytes: int = 120_000

    # --- Network outages (factory_common/network.py) ---
    # When a call fails and the computer is offline (Wi-Fi changed, VPN reconnecting, the laptop
    # woke up), the workflow pauses and waits for the connection instead of failing: it checks again
    # after 2 s, 4 s, 8 s, ... up to the cap below, then carries on from where it stopped.
    network_wait_enabled: bool = True
    network_wait_base_seconds: float = 2.0
    network_wait_max_delay_seconds: float = 60.0
    # Stop waiting after this many seconds and let the failure through; 0 waits as long as it takes
    # (Ctrl+C in the CLI still stops it).
    network_wait_max_total_seconds: float = 0.0
    # More hosts that count as "the internet is up", "host:port,host:port". The language-model host
    # and the GitLab host are always used. Online means any one of them can be reached.
    network_probe_hosts: str = ""

    # --- Merge request description (orchestrator/merge_request/service.py) ---
    # Read the project's own GitLab CI pipeline for the branch (read-only) and show it next to the
    # factory's sandbox checks. Reading it never blocks the merge request; false turns it off.
    project_pipeline_enabled: bool = True

    # --- Logging (factory_common/logging_setup.py): DEBUG, INFO, WARNING, ERROR or CRITICAL ---
    log_level: str = "INFO"

    # --- API / control layer ---
    api_host: str = "127.0.0.1"
    api_port: int = 8000


settings = Settings()
