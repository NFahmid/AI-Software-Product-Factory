# AI Software Factory - Codebase Guide

A file-by-file explanation of the whole repository, written in the order a piece of work travels
through the system: from starting the `factory` command, through onboarding a target repository,
the product, design, engineering, CI and review stages, to the Draft merge request and everything
that is recorded along the way.

How this guide was made: every Python module was listed and its own module docstring was read; the
imports between packages were counted with a script (so the dependency picture in section 4 is
measured, not assumed); the YAML, JSON, Docker and configuration files were opened and read. Where
a statement comes from a number (for example "18 workflow states") it was counted from the code.

Companion documents that go deeper on one topic: `docs/architecture.md` (the design and its
reasons), `docs/validation-engine.md` (the CI check format), `docs/stack-onboarding.md` (adding a
tech stack), `docs/CLICKUP_SETUP.md` (the ClickUp sync), `docs/server/` (running unattended on a
server), `CONTRIBUTING.md` (development workflow) and `README.md` (how to install and run).

---

## Contents

1. How to read this guide
2. The system in one page
3. The workflow, stage by stage, with the files that do each stage
4. How the packages depend on each other (measured)
5. Part 0 - The ground floor: files at the repository root
6. Part 0 - Configuration, database and shared contracts
7. Part 0 - Governance: policies and the policy engine
8. Part 1 - Starting up: the CLI, the API and the start-up checks
9. Part 2 - Choosing and understanding the target repository (onboarding)
10. Part 3 - A workflow begins: creating it, the state machine, the graph
11. Part 4 - The Product Manager agent and the product approval gate
12. Part 5 - The Design agent and the design gate
13. Part 6 - Engineering: the sandbox, the coding agent and the pushed branch
14. Part 7 - The CI gate: validation engine, UI check, visual check
15. Part 8 - The Reviewer agent
16. Part 9 - The correction loop, escalation and resume
17. Part 10 - The Draft merge request and traceability
18. Part 11 - Costs, local copies, the review viewer and screenshots
19. Part 12 - Supporting code: LLM layer, GitLab layer, shared utilities
20. Part 13 - Tools around the product: evals, scripts, devtools
21. Part 14 - The tests
22. Part 15 - Generated and local-only folders
23. Glossary of the theory used in this repository

---

## 1. How to read this guide

* Each section starts with **what the folder is for**, then lists **every file** with what it does and
  how it connects to the others.
* Boxes that begin with **Theory** explain the idea behind a kind of file the first time it appears
  (YAML, JSON Schema, Alembic migrations, Pydantic models, Dockerfiles, and so on). The glossary at
  the end lists them all in one place.
* File sizes in square brackets, for example `[1480 lines]`, are given for the bigger files so you can
  tell which files carry the most logic.
* A rule that holds all through the code base, and explains many design choices: **agents think, code
  enforces.** The language models only produce text. Everything that must be true (who may approve,
  which branch may be pushed, how many retries, what counts as "passed") is decided by ordinary
  deterministic code that a model cannot talk its way past.

---

## 2. The system in one page

The factory turns **a written problem statement** into **a reviewed Draft merge request on GitLab**,
with people making the decisions that matter. The steps, in order:

1. A person starts `factory` (the terminal program) and picks the repository to work on.
2. The factory **profiles** that repository: what languages it uses, how it is built and tested, what
   its user interface looks like. A model writes the description, deterministic code checks it
   against the real files.
3. The person types a problem statement. The **PM agent** turns it into a product opportunity and a
   user story with acceptance criteria. A person **approves** it (or asks for a revision, or rejects).
4. The **Design agent** writes a detailed design for the story that is checked against the real
   design system of the repository. Optionally a person approves the design.
5. The **Engineering agent** (the open-source coding agent OpenCode, started by the factory inside a
   locked-down Docker container) writes the code on a new branch.
6. **Deterministic checks** (the project's own lint, tests, build, plus UI-consistency checks) judge
   the code. Failing checks send the work back to engineering.
7. The **Reviewer agent** (a different model) reviews the change against the story, design and check
   results. "Changes required" sends the work back to engineering.
8. The loop is bounded (three engineering runs by default). If it is exhausted, or the reviewer says
   "failed", a person must decide what happens next.
9. When everything passes, the factory opens a **Draft merge request** and stops. A person reviews
   and merges it in GitLab. The factory has no code that can merge, approve or deploy.

All state is kept in **PostgreSQL**: the workflow's position, every artefact (immutable versions
linked to their parents), an append-only audit trail, agent execution records (tokens and cost), and
checkpoints for resuming.

---

## 3. The workflow, stage by stage, with the files that do each stage

This table is the map for the rest of the guide. "Writes" shows what is stored; "state" is the
workflow state after the stage (the 18 states live in `database/models/workflow.py`).

| # | Stage | Who drives it | Main files | Writes / state afterwards |
|---|---|---|---|---|
| A | Start-up checks | person starts `factory` | `cli/app.py`, `cli/bootstrap.py`, `orchestrator/config_check.py`, `policy_engine/selfcheck.py`, `scripts/preflight.py` | nothing stored; fails fast with a clear message |
| B | Pick the repository | person | `cli/screens/repos.py`, `orchestrator/repo_connections/*`, `factory_common/secret_store.py` | `repo_connections` row (non-secret); tokens in the OS credential store |
| C | Onboarding: profile the repo | system | `orchestrator/repo_profile/service.py`, `agents/repo_profile/*`, `prompts/repo_profile/*`, `schemas/repo_profile.py` | `repo_profiles` row pinned to the workflow |
| C2 | Onboarding: tech stack | system + person | `agents/stack/*`, `stacks/*`, `orchestrator/stacks/*`, `cli/stack_gate.py`, `sandbox/toolchains`, `sandbox/bundles` | `stack_proposals` row; new sandbox files after approval |
| C3 | Onboarding: CI check list | system + person | `orchestrator/validation_configs/service.py`, `validation_configs/*` | `validation_config_drafts` row |
| D | Create the workflow | person | `cli/screens/new_workflow.py`, `orchestrator/workflows/service.py`, `api/routes/workflows.py` | `RESEARCH` artefact; state `NEW` |
| E | Product Manager agent | system | `orchestrator/pm/*`, `agents/pm/*`, `prompts/pm/*`, `schemas/user_story.py` | `PRODUCT_OPPORTUNITY`, `USER_STORY`; `AWAITING_PRODUCT_APPROVAL` |
| F | Product approval | person | `cli/gates.py`, `orchestrator/workflows/decisions.py`, `orchestrator/graph/*` | `Approval` row; `APPROVED_FOR_DESIGN` (or revise / reject / cancel) |
| G | Design agent | system | `orchestrator/design/*`, `agents/design/*`, `prompts/design/*`, `schemas/design.py`, `orchestrator/validation/*` | `DESIGN`; `DESIGN_COMPLETE` then `READY_FOR_IMPLEMENTATION` |
| G2 | Design approval (optional) | person | `cli/gates.py`, `policies/approval_policy.yaml` | `Approval` of type `DESIGN_APPROVAL` |
| H | Engineering | system | `engineering/delivery.py`, `orchestrator/engineer/*`, `agents/engineer/*`, `integrations/opencode/*`, `integrations/gitlab/*`, `sandbox/*` | `ENGINEERING_TASK`, `ENGINEERING_RUN`, `CODE_EXECUTION_RESULT`; branch pushed; `CI_RUNNING` |
| I | CI gate | system | `orchestrator/ci/*`, `validation_engine/*`, `orchestrator/ui_check/*`, `factory_common/ui_check/*` | `CI_RESULT`; `REVIEW_RUNNING` or `CHANGES_REQUIRED` |
| J | Review | system | `orchestrator/review/*`, `agents/reviewer/*`, `prompts/reviewer/*`, `schemas/review.py` | `REVIEW_REPORT`; `REVIEW_PASSED`, `CHANGES_REQUIRED` or `HUMAN_INTERVENTION_REQUIRED` |
| K | Correction loop | system | `orchestrator/engineer/step.py`, `orchestrator/state_machine/intervention.py` | another `ENGINEERING_RUN` per iteration |
| L | Escalation / resume | person | `orchestrator/escalation/*`, `orchestrator/engineer/resume.py`, `cli/gates.py` | `ESCALATION_REPORT`; `INTERVENTION_RESOLUTION` approval |
| M | Draft merge request | system | `orchestrator/merge_request/*` | `MERGE_REQUEST`; `DRAFT_MR_CREATED` then `AWAITING_HUMAN_REVIEW` |
| N | Afterwards | person | `orchestrator/traceability/*`, `orchestrator/costs/*`, `orchestrator/local_copies/*`, `factory_common/review_viewer/*` | read-only views, local versions |

The two LangGraph graphs (`orchestrator/graph/build.py`) carry the automatic part of this table:

* the **front graph** runs E -> F -> G -> readiness check (PM, wait for the approval, design);
* the **delivery graph** runs H -> I -> J -> M with loops back to H.

Between them sits the person at the keyboard. `cli/driver.py` is the loop that looks at the
workflow's stored state and runs whichever stage that state calls for.

---

## 4. How the packages depend on each other (measured)

The numbers below were produced by parsing every Python file and counting how many files in one
top-level package import another top-level package. Only the strongest links are shown.

| Package | Imports mainly from | Reading |
|---|---|---|
| `database` | nothing | the bottom of the stack: models and settings; everyone may import it |
| `factory_common` | nothing | neutral helpers (logging, redaction, secrets, UI-check core); designed to have no dependencies so every layer can use it |
| `schemas` | `database` (1 file) | the contracts between agents; almost standalone |
| `stacks` | `schemas` | tech-stack knowledge as data; standalone |
| `policy_engine` | `factory_common`, `stacks` | security rules; deliberately does not import `sandbox` or `integrations` (they import it) |
| `sandbox` | `factory_common`, `policy_engine`, `stacks` | container runner; asks the policy engine before it acts |
| `integrations` | `factory_common`, `policy_engine` | GitLab, LLM and OpenCode adapters |
| `prompts` | `stacks` (1 file) | text templates only |
| `agents` | `schemas`, `factory_common`, `integrations`, `prompts` | pure reasoning layer; no database access, no orchestration |
| `validation_engine` | `schemas`, `sandbox`, `policy_engine`, `factory_common` | runs checks and decides the CI gate |
| `orchestrator` | `database` (63 files), `factory_common` (40), `agents` (23), `integrations` (22), `policy_engine` (20), `validation_engine` (18), `schemas` (16) | the hub: the only package that ties agents, storage, sandbox and GitLab together |
| `engineering` | `factory_common`, `integrations`, `policy_engine`, `sandbox`, `database`, `orchestrator` | wiring of the delivery half (and the older controlled-change pipeline) |
| `api` | `orchestrator`, `database`, `policy_engine` | thin HTTP layer |
| `cli` | `orchestrator` (37), `database` (19), `integrations` (10), `factory_common` (8), `policy_engine` (8), `engineering` (4) | the interactive front end; imports the most because it shows everything |
| `devtools`, `scripts`, `evals` | `orchestrator`, `cli`, `database`, `agents` | tools that sit on top of the product |

What this tells you:

* **The layering is real.** `database` and `factory_common` import nothing from the project; `agents`
  never imports `orchestrator` or `database` (apart from one type reference), and `policy_engine`
  never imports `sandbox` or `integrations`. This is why the tests can swap any layer for a fake.
* **`orchestrator` is the only place where everything meets.** If you want to know how two parts are
  connected, look for the orchestrator service that holds both.
* **`factory_common` is the most shared** (imported by 11 other packages), followed by `database`
  (11), `integrations` (8), `stacks` (8) and `policy_engine` (8).

---

## 5. Part 0 - The ground floor: files at the repository root

These files do not run during a workflow. They describe, build, configure and protect the project, so
they come first.

### 5.1 Documentation and agent instructions

| File | What it is |
|---|---|
| `README.md` | The front door: what the factory is, how to install it, how to create the database, how to build the sandbox images, how to run `factory`, the API and the tests, plus sections on the validation config, Flutter, local copies and running the app. |
| `CONTRIBUTING.md` | How to set up a development machine, run the checks and tests safely, add a migration or a prompt version, and the branch and commit conventions. |
| `docs/` | Design and operations documents: `architecture.md` (system design and rationale), `CODEBASE_GUIDE.md` (this file), `validation-engine.md` (how a repository's CI checks are described and run), `stack-onboarding.md` (how a new tech stack is added), `CLICKUP_SETUP.md` (the ClickUp sync), and `server/` (running unattended on a server). |

**Theory - Markdown and Mermaid.** `.md` files are plain text with light formatting marks (headings with
`#`, lists with `*`, tables with `|`). Hosting sites such as GitLab render them as pages. Several
documents here contain `mermaid` code blocks: a text format for diagrams (boxes and arrows) that GitLab
draws automatically, so a diagram can live in version control as ordinary text and be reviewed in a
diff.

### 5.2 Packaging and dependencies

| File | What it does |
|---|---|
| `pyproject.toml` | The project's single configuration file for Python tooling (see theory below). It names the project (`gtaf-product-factory`, version 0.1.0), requires Python 3.11 or newer, lists the runtime libraries (`fastapi`, `uvicorn`, `pydantic`, `pydantic-settings`, `sqlalchemy`, `psycopg`, `alembic`, `langgraph`, `httpx`, `python-gitlab`, `jsonschema`, `pyyaml`, `rich`, `typer`, `prompt_toolkit`, `keyring`) and a `dev` extra with the test and lint tools (`pytest`, `ruff`, `mypy` and helpers). It declares the `factory` command (`factory = "cli.app:main"`), tells setuptools which packages to ship and which data files go with them (policy YAML, toolchain and bundle YAML, JSON schemas, the viewer's static page), and configures pytest (test markers such as `docker`, `e2e`, `live_llm`) and ruff (line length 100, lint rule sets E, F, I, UP, B). |
| `gtaf_product_factory.egg-info/` | Generated by `pip install -e .`. `PKG-INFO` (metadata), `SOURCES.txt` (every file in the package), `requires.txt` (dependencies), `entry_points.txt` (the `factory` command), `top_level.txt` (package names). It is build output, ignored by git, and safe to delete (it is recreated on the next install). |
| `.venv/`, `.venv-linux/` | Python virtual environments (isolated copies of the interpreter and libraries). `.venv` is the Windows one; `.venv-linux` was made when the project was run on Linux. Neither is part of the code. |
| `.mypy_cache/`, `.pytest_cache/`, `.ruff_cache/` | Caches the type checker, test runner and linter keep to run faster. Disposable. |

**Theory - TOML.** TOML ("Tom's Obvious Minimal Language") is a configuration format made of
`[sections]` and `key = value` lines, with real types (strings, numbers, booleans, lists). Python
adopted it as the standard place for project metadata (`pyproject.toml`), replacing the older
`setup.py` script: a file that declares what the project is, instead of code that builds it. Tools
(pytest, ruff, mypy, setuptools) each read their own `[tool.xxx]` section from the same file.

**Theory - an editable install.** `pip install -e .` does not copy the code; it registers the folder,
so `import orchestrator` works from anywhere and edits take effect at once. The `[project.scripts]`
entry turns `cli.app:main` into a `factory` command on the path.

### 5.3 Environment configuration

| File | What it does |
|---|---|
| `.env.example` | The documented template of every setting, grouped by topic: database, language models (and a separate reviewer model, so review is independent), the visual UI check, local copies and the running app, the coding harness (OpenCode), the engineering run and its context budgets, GitLab (URL, target project, base branch, three separate tokens: read, write and merge-request), policy folder, the Docker sandbox limits and network, workflow retries, the API host and port, the bot access check, and repository connections. It contains placeholder values only and is committed. |
| `.env` | Your real values (tokens, API keys, the database password). It is read by the settings classes at start-up. It is listed in `.gitignore`, so it is never committed. `cli/env_file.py` can edit a small allow-listed set of keys in it from the terminal. |

**Theory - `.env` files and environment variables.** An environment variable is a named string the
operating system hands to every program it starts. A `.env` file is a convenience: a text file of
`NAME=value` lines that the program loads into its own settings on start. Putting secrets in the
environment instead of in code means the same code can run on a laptop, a server or a test machine
with different credentials, and the secret never enters version control. The settings classes use
`pydantic-settings`, which reads the variables and validates their types (a port must be an integer, a
URL must look like a URL) at start-up, so a typo fails immediately instead of in the middle of a run.

### 5.4 Version-control and Docker context rules

| File | What it does |
|---|---|
| `.gitignore` | Tells git what never to track: `.env*` (except the example), virtual environments, caches, IDE folders, logs, **all `*.md` files** (so new Markdown is ignored until added with `git add -f`), the local-clones folder `/local_copies/`, and the generated `reports/*`. This is why documents in `docs/` must be force-added. |
| `.dockerignore` | Tells `docker build` which files not to send as the build context for the API image: secrets, tests, docs, git history and virtual environments. A smaller context builds faster and cannot leak `.env`. |
| `sandbox/.dockerignore` | Excludes everything (`*`) from the sandbox image build context so no host file can ever be baked into an image that runs untrusted code. |
| `sandbox/.gitattributes` | Forces LF (Unix) line endings for `*.sh`, `Dockerfile`, `*.template` and `*.yml`. Windows would otherwise write CRLF, and a CRLF script fails inside a Linux container ("bad interpreter"). |

**Theory - ignore files.** `.gitignore` (and `.dockerignore`) use glob patterns, one per line; a `!`
prefix re-includes something. A pattern in `.gitignore` only affects files git is not already tracking.
`.gitattributes` is a different file: it attaches properties (such as end-of-line style) to paths.

### 5.5 Container and database definition

| File | What it does |
|---|---|
| `Dockerfile` | Builds the **control API** image (`gtaf-product-factory:dev`): starts from `python:3.12-slim`, copies the project, `pip install .`, creates an unprivileged user (uid 10001), exposes port 8000, defines a health check against `/health`, and starts `uvicorn api.main:app`. The delivery half does not run in this image, because it must start sandbox containers, so it runs from the CLI on a machine with Docker. |
| `docker-compose.yml` | Defines the services for local development: `postgres` (`postgres:16-alpine`, container name `gtaf-postgres`, data in the named volume `gtaf-postgres-data`, published only on `127.0.0.1:5432`, restarts with Docker Desktop) and an opt-in `api` service (profile `api`) built from the `Dockerfile`. |
| `alembic.ini` | Configuration for Alembic, the database migration tool: where the migration scripts live (`database/migrations`), logging setup. The database URL is deliberately empty here; `database/migrations/env.py` takes it from the application settings. |

**Theory - Dockerfile.** A Dockerfile is a recipe of instructions (`FROM` a base image, `COPY` files,
`RUN` commands, `USER`, `CMD`). `docker build` runs them in order and stores each step as a cached
**layer**, producing an **image**: a read-only template. A **container** is a running instance of an
image. Pinning versions in the recipe makes builds repeatable, and `USER` with a non-root id limits what
a compromised process can do.

**Theory - Docker Compose.** `docker-compose.yml` describes several containers, their networks and
volumes in YAML so that `docker compose up -d` starts them together. A **named volume** is storage that
Docker manages and that survives the container being removed; that is why the database content outlives
`docker rm`.

**Theory - YAML.** YAML is a human-friendly data format built on indentation: `key: value` pairs,
`- item` lists, nested by indenting. It carries the same kinds of data as JSON (text, numbers, booleans,
lists, maps) but allows comments with `#`. It is used here for compose files, policies, validation
configs, toolchains and bundles. YAML has features that are dangerous for configuration that guards
security (anchors, aliases, explicit tags that can build arbitrary objects, silently duplicated keys),
so this project reads its YAML with strict loaders that refuse those features (`policy_engine/loader.py`,
`stacks/yamlio.py`).

---

## 6. Part 0 - Configuration, database and shared contracts

### 6.1 `database/` - settings, engine, models and migrations

`database` is the bottom layer: nothing in it imports another project package. It answers "what is
stored and how do I connect to it".

| File | What it does |
|---|---|
| `database/config.py` [125] | The application `Settings` class: the single source of settings for the database URL, the language-model provider, model names and fallbacks, the separate reviewer model and its independence policy, the visual UI check, local copies and the running app, the coding harness and OpenCode (model, timeout), PM / design / profile / review retry counts, the log level and the API host and port. It reads `.env` and the environment. Other packages have their own smaller settings classes (GitLab, sandbox, engineering) that follow the same pattern. |
| `database/session.py` [31] | Creates the SQLAlchemy engine and `SessionLocal` factory. It is the only place that owns the engine's life. FastAPI and the CLI ask it for a session and never create their own. |
| `database/models/__init__.py` | Imports every model so they all register on `Base.metadata`. Alembic needs this to see all tables. |

**Theory - ORM (SQLAlchemy).** An object-relational mapper represents database tables as Python classes
and rows as objects. `Mapped[str]` and `mapped_column(...)` declare typed columns, `relationship(...)`
declares links between tables. A **session** is a unit of work: changes are collected and sent in one
transaction at `commit()`, or discarded at `rollback()`. This project relies on that: many services run
inside a transaction and the tests run each case in a transaction that is rolled back.

The models, one table each:

| File | Table and purpose |
|---|---|
| `database/models/workflow.py` [146] | **`workflows`**: one run of the pipeline. Columns include `workflow_id`, `name`, `status`, `created_by`, timestamps, `current_state` (one of the **18** `WorkflowState` values), `iteration_count` and `granted_iterations` (the correction loop's counters), `repo_connection_id` (which repository), and `repo_profile_id` (the profile pinned to this workflow). Relationships lead to its artefacts, executions, approvals, audit events and checkpoints. |
| `database/models/artefact.py` [116] | **`artefacts`**: every versioned output along the traceability chain. The 13 types are `RESEARCH`, `PRODUCT_OPPORTUNITY`, `EPIC`, `USER_STORY`, `ACCEPTANCE_CRITERIA`, `DESIGN`, `ENGINEERING_TASK`, `ENGINEERING_RUN`, `CODE_EXECUTION_RESULT`, `CI_RESULT`, `REVIEW_REPORT`, `MERGE_REQUEST`, `ESCALATION_REPORT`. A change is never an update: a new **version** row is inserted. `parent_ids` links an artefact to the lineages it was made from. Content is a JSON column validated by the matching schema in `schemas/`. |
| `database/models/audit_event.py` [162] | **`audit_events`**: the append-only audit trail (51 event types). `metadata` is a JSON column so each event type carries whatever structured detail it needs. A database-generated `sequence` column gives true chronological order (see migration 4). |
| `database/models/agent_execution.py` [66] | **`agent_executions`**: one row per agent invocation (PM, Design, Engineer, Reviewer, ...): model, provider, tokens, estimated cost, duration, status, retry count, input and output artefact ids, run metadata. It is what the cost reports and the reviewer-independence check read. |
| `database/models/approval.py` [64] | **`approvals`**: a human decision at a gate (product approval, design approval, intervention resolution): who, when, the decision, an optional comment. Always records the human identity. |
| `database/models/checkpoint.py` [89] | **`checkpoints`**: durable snapshots of workflow state at meaningful points so an interrupted workflow can resume from its last valid point instead of from `NEW`. |
| `database/models/repo_connection.py` [72] | **`repo_connections`**: a target repository besides the one in `.env`: location, base branch, bot identity and the outcome of the last credential check (access levels, never a token). |
| `database/models/repo_profile.py` [58] | **`repo_profiles`**: the cached description of a repository at one commit, shared by every workflow that targets that commit. Not an artefact, because it belongs to a repository and a commit, not to one workflow's chain. |
| `database/models/validation_config_draft.py` [55] | **`validation_config_drafts`**: a generated CI check list awaiting a person's approval, for repositories that have no hand-written file in `validation_configs/`. |
| `database/models/stack_proposal.py` [82] | **`stack_proposals`**: the sandbox files drafted for a tech stack the factory did not support yet, awaiting a decision, then written, built and verified. |
| `database/models/local_copy.py` [122] | **`local_copies`** and **`local_copy_versions`**: the persistent clones of a repository's base branch the CLI keeps, and what each workflow left in them. |

#### Migrations (`database/migrations/`)

**Theory - Alembic migrations.** A database that already holds data cannot simply be recreated when the
code gains a column. A *migration* is a small script that changes the database schema from one version
to the next (`upgrade`), and optionally back (`downgrade`). Alembic keeps the scripts in a chain: each
file names its own `revision` id and the `down_revision` it follows. A table in the database
(`alembic_version`) records which revision is current. `alembic upgrade head` applies every script that
has not run yet. This project also stores the *enum* values of the audit event types in the database,
so adding an event type needs a migration of its own.

| File | Role |
|---|---|
| `database/migrations/env.py` | Alembic's entry script. It imports the models (so it knows the target schema) and takes the database URL from the application settings, not from `alembic.ini`. |
| `database/migrations/script.py.mako` | The template Alembic uses when it generates a new migration file (Mako is a small templating language). |
| `database/migrations/README` | A one-line Alembic note. |

The migration files, in the order they apply (`alembic history` lists them all):

1. `4df97d0f4421_create_workflow_artefact_agent_` - the first schema: workflow, artefact, agent execution, approval, audit event tables (22 Sept 2026).
2. `d1eb422a98ae_artefact_types_and_execution_link` - adds artefact types (epic, acceptance criteria, engineering task, code execution result, merge request) and an execution link.
3. `5abdd986481d_checkpoint_table_and_audit_events` - adds the `checkpoints` table and checkpoint audit events.
4. `3264178f6496_audit_event_sequence_column` - adds `audit_events.sequence`, an identity column, because PostgreSQL's `now()` returns the same value for every statement in a transaction, which made event order ambiguous.
5. `175ad5e177b3_approval_cancelled_and_revision_events` - adds the CANCELLED decision and revision events for the product approval gate.
6. `7c9b2f41a6d3_agent_execution_retry_count` - adds `agent_executions.retry_count`.
7. `9e3a5c71d204_validation_audit_event_types` - validation started / check completed / completed events.
8. `b7d41e9c3a08_ci_gate_audit_event_type` - the CI gate decision event.
9. `c4a8e2f1d7b6_review_audit_event_types` - review started / failed events.
10. `e91b3c5a7d20_review_independence` - the independence-violation event and `agent_executions.run_metadata`.
11. `f3b7a91c2e45_escalation` - the `HUMAN_INTERVENTION_REQUIRED` state, the `ESCALATION_REPORT` artefact type, the intervention approval type.
12. `a5c2d8e9b134_repo_profile` - the `repo_profiles` table and profile audit events.
13. `b8e4f1a2c703_repo_connections_and_onboarding` - `repo_connections` and `validation_config_drafts`.
14. `c9d2e7a4b516_design_approval_type` - the `DESIGN_APPROVAL` approval type for the optional design gate.
15. `d4a7c1e9b236_local_copies` - `local_copies` and `local_copy_versions`.
16. `e6c9a3b1d572_local_copy_quarantined` - the `QUARANTINED` status for a local copy.
17. `a7f3c2d91e48_stack_proposals` - the `stack_proposals` table.
18-29. Later revisions, in order: work item sequences; human feedback artefact type; check list
    verification; ClickUp links; self-improvement tables (added, then removed, then replaced by the
    evaluator's artefacts, findings queue, job queue and judge verdicts); request attachments; the
    draft-MR lifecycle (outcome states, revision approvals, review threads) with 64-bit note ids;
    the risky-change gate and per-workflow cost cap (`b9d3e6a1c482`, the head).

### 6.2 `schemas/` - the contracts between agents

`schemas` holds the exact shape of everything an agent produces. If a model returns something that does
not fit, validation fails and the answer is sent back with the errors.

**Theory - Pydantic and JSON Schema.** Pydantic turns a Python class with type annotations into a
validator: `UserStory.model_validate(data)` checks every field's type and constraints and raises a
detailed error otherwise. Here the models forbid unknown fields (`extra="forbid"`), so a model that
invents an extra key is a contract violation. **JSON Schema** is the language-neutral description of
the same rules (types, required fields, enums) as a JSON document. Pydantic can generate it, and the
project checks the generated files into git (`schemas/*.schema.json`) with a test that fails if the file
and the class drift apart, so other tools and prompts can rely on a stable file.

| File | What it defines |
|---|---|
| `schemas/__init__.py` [113] | Collects the artefact content models in `ARTEFACT_SCHEMAS`, the registry the validation layer uses to find the right model for an artefact type. |
| `schemas/base.py` | The shared base model: strict, no extra fields. Identity, versioning and timestamps live on the database row, not in the content. |
| `schemas/enums.py` | Enumerations used inside artefact content (priorities, severities and similar). |
| `schemas/research.py` | `RESEARCH`: the root of the chain, the stored problem statement with a stable human-readable id. |
| `schemas/product_opportunity.py` | `PRODUCT_OPPORTUNITY` (`OPP-nnn`): kept deliberately small; it must be traceable. |
| `schemas/user_story.py` | `USER_STORY` (`US-nnn`): id, title, role, capability, benefit, acceptance criteria, priority, dependencies, assumptions, source references. |
| `schemas/design.py` [227] | `DESIGN`: the 12 required design sections plus `ui_consistency` (`design-v2`), which binds a design to real components, classes, tokens and reference files in the target repository. |
| `schemas/ci_result.py` [286] | `CI_RESULT`: per-check results of one validation run. A fact, not an opinion: no model, provider or prompt version is involved. |
| `schemas/review.py` [241] | `REVIEW_REPORT`: two versions side by side. `review/1` (free-text issue lists) stays valid for old reviews; `review/2` has a verdict and evidence per acceptance criterion and structured findings. |
| `schemas/review_export.py` | Regenerates the review JSON Schema files from the models (`python -m schemas.review_export`). |
| `schemas/escalation_report.py` | `ESCALATION_REPORT`: the deterministic report written when the loop hands a workflow to a person. |
| `schemas/merge_request.py` | `MERGE_REQUEST`: the Draft MR the factory opened (id, URL, branches, commit, description hash). |
| `schemas/repo_profile.py` [537] | The repo-profile content (`repo-profile/4`): measured facts plus the model's analysis. Not an artefact schema, since a profile is shared across workflows. |
| `schemas/stack.py` | The `StackManifest`: the tech stack read from a repository's manifest files. Every field is closed (an enumeration, a vocabulary id, a number) because the manifest is later shown to a model. |
| `schemas/visual_review.py` | What the visual-review model returns: screenshot comparisons, element by element. |
| `schemas/visual_description.py` | What the "what changed" description model returns per page. |
| `schemas/fixtures/__init__.py` | Loader for the example JSON used by tests. |
| `schemas/fixtures/*.json` | Example valid payloads: `research`, `product_opportunity`, `user_story`, `design`, `review`. They document the schemas and feed tests. |
| `schemas/ci_result.schema.json`, `review.schema.json`, `review.v1.schema.json`, `coding_task.schema.json`, `coding_result.schema.json` | The generated JSON Schema files described above. |

---

## 7. Part 0 - Governance: policies and the policy engine

Before anything runs, the rules about what is allowed are loaded. They live in three YAML files and one
Python package.

### 7.1 `policies/`

**Theory - policy as data.** Splitting "what is allowed" from the code that checks it lets people tune
limits without touching code. The danger is that a configuration can also loosen security. The design
used here: **YAML tunes, code enforces invariants.** Five restrictions are hard-coded and cannot be
configured away: no push to `main`/`master`, no merge-request approval, no merge, no production
deployment, no production credentials. The YAML may only add to the minimum sets.

| File | What it controls |
|---|---|
| `policies/security_policy.yaml` | Branch rules (required prefix `ai-factory/`, the name pattern `ai-factory/US-nnn-slug`, extra protected branches, which branches a Draft MR may target); which executables each context may run (`validation`, `agent_shell`, `harness`, `preview_session`), a deny list (docker, sudo, ssh, curl, shells, ...) and regex deny patterns (`rm -rf /`, pipe into a shell, `git push`, `--privileged`, tokens in commands); which tools each agent may use (PM, designer and reviewer have none; the engineer has file read/write/edit, shell, read-only git); which credentials each component may see; sandbox limits (memory, cpus, pids, tmpfs, timeouts), the default network mode (`none`), the network used for the agent step (`proxy` to `openrouter.ai`), and the repository paths a coding run must never change (CI files such as `.gitlab-ci.yml`). Toolchain executables from the stack registry are merged in when it loads. |
| `policies/retry_policy.yaml` | Timeouts per component (LLM 120 s, GitLab 30 s, sandbox agent 1800 s, validation 600 s, CI step 600 s), retry counts and back-off per failure category (rate limit 5 attempts, timeout 2 and so on), how many correction attempts a schema failure gets, the **correction loop bound** (`max_engineering_iterations: 3`, `max_granted_iterations: 2`, what happens on exhaustion), the engineering step's global retry cap (6) and resume cap (10), and how a CI check that timed out is treated (`required_timeout: correctable`). |
| `policies/approval_policy.yaml` | The human gates: which decisions each gate allows (`product_approval`: approve / reject / request_revision / cancel; `design_approval`: approve / reject / request_revision) and for which a comment is mandatory. Only a human actor may decide a gate, and that rule is in code. |

### 7.2 `policy_engine/`

`PolicyEngine` is the single enforcement point. Each `check_*` method returns nothing when allowed;
when not allowed it writes one `policy.violation` audit event (tagged with the hash of the policy that
governed the run) and raises `PolicyViolationError`.

| File | What it does |
|---|---|
| `policy_engine/__init__.py` | Public surface of the package. Documents that the package never imports `integrations` or `sandbox` (they import it). |
| `policy_engine/__main__.py` [203] | The policy command line: `python -m policy_engine validate`, `selfcheck [--online]`, `check-command --context validation -- pytest -q`. Prints readable coloured output and never prints a secret. |
| `policy_engine/engine.py` [612] | `PolicyEngine`: the checks (command, branch, path, credential, environment, action, tool, timeouts, retry specs, sandbox limits). |
| `policy_engine/models.py` [710] | Frozen, strict Pydantic models for the three policy files: unknown keys are forbidden, sequences are tuples, regexes are compiled during validation, every number is bounded by the hard caps. |
| `policy_engine/loader.py` [342] | Strict, fail-closed loading: any problem (missing file, bad YAML, duplicate keys, anchors, aliases, tags, wrong types, out-of-range values, a policy directory inside the workspace root or writable by others) raises `PolicyLoadError`. There is **no fallback policy**. It also merges in the executables of the registered toolchains. |
| `policy_engine/invariants.py` [211] | The hard-coded invariants and the numeric hard caps (for example a maximum of 5 engineering iterations whatever the YAML says). |
| `policy_engine/rules.py` | Stable rule ids used in errors and audit events; they are never renamed so logs and tests stay comparable. |
| `policy_engine/errors.py` | Policy errors; messages are always redacted. |
| `policy_engine/commands.py` | Validation of commands the *factory itself* launches (argument lists only, never shell strings). It does not see what a coding agent runs inside its own container; there the container hardening is the control. |
| `policy_engine/paths.py` | Pure matching of changed paths against the forbidden-change list. A pattern without `/` matches any path component at any depth. |
| `policy_engine/credentials.py` | Credential boundaries by variable *name* only; values are never read. |
| `policy_engine/tools.py` | Per-agent tool allow-lists; agents never talk to GitLab or Docker. |
| `policy_engine/selfcheck.py` [256] | The start-up self-check: proves the policy and environment are safe. Offline checks always run; online checks (GitLab, Docker) run on request and only use read-only calls. |

Related: `orchestrator/default_policy.py` loads one process-wide engine for orchestration code that is
not handed one. `api/policy.py` builds the API's engine once and refuses to start the application if the
offline self-check fails.

---

## 8. Part 1 - Starting up: the CLI, the API and the start-up checks

Everything begins when a person runs `factory` (or `python -m cli`). There are two front ends over the
same services: the terminal program `cli/` and the HTTP control API `api/`. Neither owns any rule. Each
calls the same application services in `orchestrator/`, so a decision made in the terminal and one made
through HTTP are treated identically.

### 8.1 `cli/` - the interactive terminal front end

**Theory - why a CLI "front end only".** A front end that only collects input and shows output is easy
to replace and easy to test. The CLI therefore never writes a workflow state itself; it asks a service
to do it. The same is true of approvals: `cli/gates.py` records a human decision **only after the person
chose it at a prompt in that very call**. There is no flag, environment variable or default answer that
approves something on the person's behalf.

**Theory - Typer, Rich, prompt_toolkit.** `typer` turns a function with typed arguments into a command
line (options such as `--plain`, `--debug`, `--actor`). `rich` draws coloured tables, panels, trees and
live-updating views. `prompt_toolkit` reads input with arrow-key menus, history, Tab completion and a
multi-line editor. Together they make the interactive screens.

#### Entry and wiring (in the order they run)

| File | What it does |
|---|---|
| `cli/__init__.py` | Package doc: the CLI is a front end only; it owns no state transition. |
| `cli/__main__.py` | Makes `python -m cli` work exactly like the `factory` command. |
| `cli/app.py` [244] | The `factory` command (a Typer app). It defines the options (`--actor`, `--plain`, `--debug`, push / local / repo / discard-version / delete-copy / run-app switches), the `run` sub-command for scripted use, and attaches the `demo` sub-commands from `devtools` when present. `_start` is the function that checks the database is reachable (and explains how to start it if not), builds the context, picks a target repository and enters the main menu. |
| `cli/settings.py` | CLI-only settings: where the user's config file lives and a few environment switches. Everything about the factory itself is read from the existing settings classes. |
| `cli/identity.py` | Who is at the keyboard. The actor id recorded on every human decision is resolved in order: `--actor`, `FACTORY_ACTOR_ID`, the saved config, then a prompt on the first run (suggesting `git config user.email`). |
| `cli/bootstrap.py` | Builds the real collaborators: terminal, identity, database, language models, policy engine. |
| `cli/context.py` | `CliContext`: everything a screen needs in one object, built once. Collaborators are injectable so the tests can run the real screens against a scripted prompter, a fake model and a rolled-back database session. |
| `cli/wiring.py` [311] | Builds the services a stage needs (PM service, Design service, and so on), the same objects the API builds plus an optional observer that streams progress. |
| `cli/info.py` | What the start-up header shows (target project, base branch, models). Nothing is called remotely. |
| `cli/env_file.py` | Edits a safe allow-list of `.env` keys from the terminal (the repository, its credentials, the models). Nothing that weakens a policy (sandbox network, elevated access, push protections) is editable. |
| `cli/errors.py` | Turns any failure into one friendly line plus the factory's failure category (`SCHEMA_VALIDATION`, `LLM_API_ERROR`, `INVALID_WORKFLOW_STATE`, ...). `--debug` shows the traceback. |
| `cli/control.py` | Control flow between screens, as exceptions the main loop catches (go back, quit). |
| `cli/commands.py` | The slash commands available at every prompt (Tab completes them): `/help`, `/status`, `/cost`, `/workflows`, `/copies`, `/viewer`, `/resume <id>`, `/trace <id>`, `/changes <id>`, `/stacks`, `/failure <id>`, `/clear`, `/quit`. |
| `cli/interrupts.py` | Ctrl+C while a stage runs: asks once ("Stop and leave?") and either carries on or unwinds cleanly, because killing a stage in the middle must not corrupt a workflow. |

#### The target repository

| File | What it does |
|---|---|
| `cli/target.py` | The *session target*: which repository this CLI session works on and with which credentials. New workflows are created on it; an existing workflow keeps the repository it was created with. |
| `cli/screens/repos.py` [687] | Choosing the repository at start-up (the `.env` one or a saved connection), the wizard that connects another repository (every token is read without echo and goes to the operating-system credential store), and credential management. Section 9 explains what it stores. |

#### The main loop and its screens (`cli/screens/`)

| File | What it shows |
|---|---|
| `cli/screens/main_menu.py` | The home screen and the loop the person lives in: header, then a menu (new workflow, workflows in progress, cost report, local copies, settings and info, the design gate switch). Every other screen clears the terminal when it opens and returns here. |
| `cli/screens/new_workflow.py` | Starts a workflow: the problem statement goes in, validated by the very schema that validates `POST /workflows`; a workflow at `NEW` comes out. |
| `cli/screens/workflows.py` | Lists workflows in progress and lets you pick one. |
| `cli/screens/details.py` | A workflow's own screen: where it stands, what it cost, its requirement-to-code chain, its changes, and "continue" if it can go on. |
| `cli/screens/changes.py` | The "Files changed" view, like the Changes tab of a merge request: a one-line summary, the file list, a file's diff only when opened. |
| `cli/screens/failure.py` | The complete failure report of a workflow (`/failure <id>`). |
| `cli/screens/trace.py` | The traceability chain of a workflow, from `TraceabilityService`. |
| `cli/screens/cost.py` | `/cost`: spend this month and all time. |
| `cli/screens/info.py`, `status.py` | Settings and info: what this session is using and where each choice comes from; `/status` re-reads the header. |
| `cli/screens/local_copies.py` [505] | The Local copies screens (see section 18). |
| `cli/screens/stacks.py` | `/stacks`: the tech stacks the sandbox supports, and the proposals to add more. |

#### Driving a workflow, and the human gates

| File | What it does |
|---|---|
| `cli/driver.py` [272] | `WorkflowDriver`: drives one workflow to its next human decision or its end, from whatever state it is in. It reads the state from the database (the only source of truth) and runs the one thing that state calls for: `NEW`/`PM_RUNNING` -> PM agent; `AWAITING_PRODUCT_APPROVAL` -> the product gate; `APPROVED_FOR_DESIGN` and later -> Design and the readiness gate; `READY_FOR_IMPLEMENTATION` -> engineering, CI, review, Draft MR; `HUMAN_INTERVENTION_REQUIRED` -> the escalation gate; anything else -> show how it ended. "Resume" is the same loop started later. |
| `cli/gates.py` [676] | The only CLI module that records a human decision: product approval (approve, request revision with a comment, reject, cancel), the optional design approval, the push confirmation before engineering, and the escalation resolution. |
| `cli/product.py`, `cli/design.py` | The read-only "subject" of a gate: the PM agent's latest opportunity and story, and the Design agent's latest design with its context. |
| `cli/stack_gate.py` [358] | The stack gate: when a repository needs a tech stack the sandbox lacks, the workflow stops here instead of failing, and this walks the person through assess -> draft -> approve -> build -> verify. |
| `cli/delivery.py` [527] | Runs the delivery half from the CLI (engineering, CI, review, correction loop, Draft MR) using the same delivery graph the demo uses, and draws the live screen. |
| `cli/stages.py` | Reads what each delivery stage stored (engineering run, CI result, review, Draft MR) so the cards can be drawn. Nothing is recomputed. |
| `cli/phases.py` | Reads the audit events an engineering run commits phase by phase (clone, setup, baseline tests, harness, ...) to show progress from a second database session. |
| `cli/watcher.py` | Polls the workflow from a second session so the screen can show progress while a stage runs. |
| `cli/changes.py` | The data behind "Files changed": the stored file list per run and, on demand, a file's diff. |
| `cli/queries.py` | Read-only database questions the screens ask (list, count). It never writes. |
| `cli/format.py` | One place for how numbers and costs are shown, so every screen says the same thing. A cost is "what the provider reported, never a guess"; an incomplete total is shown with a "greater than or equal" mark. |

#### Local copies, running app and viewer from the CLI

| File | What it does |
|---|---|
| `cli/local_copy_tracker.py` | The delivery half's side of local copies: prepare the copy after the push confirmation and follow each pushed iteration. |
| `cli/local_copy_worker.py` | A background worker thread that takes before/after screenshots while the workflow continues. |
| `cli/local_copy_end.py` | What happens to a workflow's local version when the workflow ends (keep, discard). |
| `cli/app_sessions.py` | Starts the project's dev server for a local copy in the background, in the sandbox. |
| `cli/shots.py` | Starts the screenshot worker on first use. |
| `cli/viewer.py` | Starts the review viewer on first use, opens a workflow's page in the browser, stops it. |

#### Rendering (`cli/ui/`)

| File | What it draws |
|---|---|
| `cli/ui/prompts.py` [315] | `Prompter`: the one interface for asking the person (menus, one-line input, multi-line editor, confirmations). `PromptToolkitPrompter` is the real one; tests use a scripted one. |
| `cli/ui/theme.py` | One colour theme and console. `--plain` or a non-terminal output turns colour and symbols off. |
| `cli/ui/screen.py` | Clean start, breadcrumb ("Home > Workflow 11ff9f52 ...") and a way back for each screen. |
| `cli/ui/header.py` | The start-up header and the one-line status. |
| `cli/ui/tracker.py` | The pipeline tracker: each stage with a done / running / pending / failed mark. |
| `cli/ui/stream.py` [217] | The live panel for an agent stage: the model's text as it writes it, in a scrolling window, with elapsed time. It is the `ProgressSink` of `factory_common.progress`. |
| `cli/ui/cards.py` | Cards for the PM output as something a person can decide on. |
| `cli/ui/design_card.py` [335] | The Design agent's output in full, section by section with its reasoning, for a person who must judge it. |
| `cli/ui/stage_cards.py` [424] | Cards for engineering, CI, review, the Draft MR and the escalation report. |
| `cli/ui/delivery_view.py` | The live screen while the delivery half runs. |
| `cli/ui/failure_card.py` [289] | The failure report: what failed, expected against found, the steps, attempts, output and traceback, and what to do next. |
| `cli/ui/resume_refusal.py` | The card for a refused resume: what stopped it and what to do. |
| `cli/ui/changes.py`, `tables.py`, `local_copies.py`, `summary.py` | The changes view, spend / workflow / traceability tables and trees, local-copy tables, and the end-of-workflow cost summary. |

### 8.2 `api/` - the HTTP control layer

**Theory - FastAPI and a "thin" API.** FastAPI declares an HTTP endpoint as a Python function; it
checks requests with Pydantic models and generates interactive documentation automatically. "Thin"
means the route function only validates the request, calls one service method, maps domain errors to
HTTP status codes and commits; it contains no business rule. The API has no authentication (see
`docs/architecture.md` section 15), so it is published on `127.0.0.1` only.

| File | What it does |
|---|---|
| `api/main.py` | The FastAPI application: includes the workflow and traceability routers, `GET /health` and `GET /health/db`, and runs the policy self-check at start-up. |
| `api/policy.py` | Builds the policy engine once and stops the application from starting if the offline self-check fails. There is no fallback policy. |
| `api/dependencies.py` | Shared FastAPI dependencies. Currently the human-actor boundary used by the approval endpoints (it explains its own limitations, because with no authentication the actor id is asserted by the caller). |
| `api/errors.py` | The uniform error body: FastAPI's `detail` plus an `error` object with `category`, `message`, `workflow_id`, `state`, using the same category names as the retry policy. |
| `api/routes/workflows.py` [763] | Workflow control: `POST /workflows` (create), `GET /workflows/{id}` (inspect, with cost), `POST .../approve-product`, `.../reject-product`, `.../request-product-revision`, `.../cancel`, `.../run-pm`, `.../run-design`, `.../resolve-intervention`, `.../resume`, and `GET .../audit`. It exposes no endpoint for engineering, CI, review or MR creation. |
| `api/routes/traceability.py` | Three read-only endpoints for tracing a workflow or an artefact and looking up a merge request or commit. |
| `api/schemas/workflow.py`, `audit.py`, `traceability.py` | The HTTP wire models (distinct from the ORM models, which never leak). |

### 8.3 Start-up checks

Several independent checks make the program fail early with a clear message rather than halfway through
a long run.

| File | What it does |
|---|---|
| `orchestrator/config_check.py` | Loads every settings class (application, GitLab, engineering, sandbox) and checks facts no single class can know (for example that the sandbox image prefix allows the image you configured). Fails fast. |
| `policy_engine/selfcheck.py` | Proves the policy and environment are safe. |
| `scripts/preflight.py` [468] | `python -m scripts.preflight`: prints PASS / FAIL / SKIP per check and exits non-zero on any failure. It costs nothing (no model call), changes nothing (GitLab calls are GETs, Docker containers are throw-away with no network) and never prints a secret. |
| `devtools/bot_access_check.py` (developer tool, not shipped) | `python -m devtools.bot_access_check read|write`: proves the bot account's access to a real project with the smallest footprint; `read` is completely read-only. |
| `sandbox/session_check.py` | Start-up check for preview sessions. It fails closed: when the gateway image or internal networks are missing, the feature turns itself off with the reason. |

---

## 9. Part 2 - Choosing and understanding the target repository (onboarding)

No agent works on a repository it has not understood. Onboarding is the mandatory step that runs
**before the PM agent**. It has three parts that can each need a person: knowing which repository and
which credentials (9.1), describing it (9.2), making sure the sandbox can build and test it (9.3), and
having a list of CI checks to run (9.4).

### 9.1 Which repository, with which credentials

| File | What it does |
|---|---|
| `orchestrator/repo_connections/models.py` | Plain data types. `RepoTarget` is non-secret (it may be printed, logged and stored). `RepoCredentials` holds only `SecretStr` values, whose `repr()` and `str()` never show the secret. |
| `orchestrator/repo_connections/service.py` [372] | Create, verify, load and archive repository connections. Rules: no secret reaches the database (a row carries metadata and the *outcome* of a credential check, such as access levels), tokens go only to the secret store, and verification calls GitLab with the new tokens before the connection is accepted. |
| `orchestrator/repo_connections/settings.py` | Turns a target plus its credentials into the settings objects that the delivery stack, the profile step and the model factories already accept (so none of them needs to know where credentials come from). |
| `orchestrator/repo_connections/factory.py` | Builds the real `RepoConnectionService` with the operating-system secret store and the GitLab checks. |
| `factory_common/secret_store.py` [208] | Where credentials are kept: `KeyringSecretStore` uses the operating system's credential vault (Windows Credential Manager, macOS Keychain, Linux Secret Service), keyed by connection id; an in-memory store exists for tests. |
| `database/models/repo_connection.py` | The table that holds the non-secret part. |

**Theory - why three GitLab tokens.** `.env.example` defines a *read* token, a *write* token and an
*MR* token as separate settings. The read token only clones; the write token only pushes the feature
branch; the MR token only creates the Draft merge request. If one is leaked or misused the damage is
limited, and the policy can say which component may see which. No token is ever given to an agent or the
sandbox container.

### 9.2 Describing the repository - the repo profile

**What a profile is.** A *generated, cached description of a repository at one commit*: languages, how to
build and test, the important files, the contracts a change must not break and, for UI projects, the
design system (colours, spacing, components to reuse, how pages are laid out). It is stored once per
commit and shared by every workflow that targets the commit. The profile is **pinned** to the workflow at
onboarding (`Workflow.repo_profile_id`), so the Design, Engineering and Reviewer agents all read the same
snapshot, each a slice of it that is relevant to them.

**Theory - "measure first, ask the model second".** A model asked to describe a Tailwind configuration
can misread a nested colour scale, or report a token that points to a variable nobody defined. So the
profile is built in two layers: deterministic code *measures* facts straight from the files (class
counts, component usage, token definitions, commands in `package.json` or `pubspec.yaml`), and a model
only *describes* them. Afterwards, deterministic checks verify every path, component and token the model
mentioned against the real files (`verify_against_files`); anything unverified is dropped or flagged.

Orchestration (`orchestrator/repo_profile/`):

| File | What it does |
|---|---|
| `service.py` [623] | `RepoProfileService`. `ensure_profile` asks GitLab for the base branch's current commit SHA (a read-only API call, no clone), looks for a stored profile for that exact commit, and only on a miss makes a shallow read-only clone, collects facts, asks the model, verifies and caches the result. `onboard` is the gate the PM step calls: without a profile the workflow moves to `FAILED`; a revision that cannot re-profile keeps the profile already pinned. The analysis is keyed by a hash of everything the model saw, so a new commit that changes none of it costs no model call. Every outcome is audited with the project, branch, commit and the schema and prompt versions. |
| `context.py` | Turns a stored profile into the *slice* a given agent is shown (PM, Design, Engineer, Reviewer each get a different cut). |
| `references.py` | Chooses the "reference files" for a story: the existing files closest to what is being built, from the pinned profile's UI index. |
| `factory.py` | Builds a `RepoProfileService` from the environment, or returns `None` when profiling cannot run (profiling is optional). |

The agent and its deterministic readers (`agents/repo_profile/`):

| File | What it does |
|---|---|
| `agent.py` [238] | The profile agent: builds the prompt, calls the language model, returns raw text. It never touches the database or the repository; collected facts are handed to it. |
| `facts.py` [228] | Facts read without any model: instruction files (README, CONTRIBUTING, AGENTS.md), marker files that reveal the stack, the file tree, the conventional build / lint / test commands (including `flutter analyze` and `flutter test` for Dart). It uses the Engineering agent's read-only repository loader, which has a deny-list for `.env*` and keys and redacts what it loads. |
| `code_map.py` [451] | What the code itself settles, read without running anything: a symbol outline per source file (functions, classes, including Dart), the commands declared by CI files, and which commands are acceptable (install and device-only commands are excluded). |
| `style.py` [925] | The largest reader: measures the UI. Class vocabulary and counts per family, element recipes (the most frequent complete `className` for each kind of element), composition patterns (a page's shell, what a link wraps), component usage with real call sites, code style (quotes, semicolons, indentation) and a UI index of every page and component. |
| `design_tokens.py` [393] | The design tokens a repository *defines*, read from Tailwind configuration, CSS custom properties and SCSS variables without a model. A token that points to an undefined `var(--x)` is marked broken, so nobody is told to use it. |
| `ui_structure.py` [374] | How the existing UI is put together, measured from the markup with the shared JSX scanner in `factory_common/ui_check`. |
| `parsing.py` [297] | Two jobs: `parse_analysis` (is the model output JSON of the expected shape; failures are fed back) and `verify_against_files` (the deterministic guard that checks paths, components and tokens against the real files). |

Prompts: `prompts/repo_profile/v1.py` to `v4.py` (four versions, see section 12.3 for the versioning idea). Each later version was written because a real run showed a gap: v2 added the code map because later agents invented facts the code already settled; v3 added design system and code style; v4 stopped the model from inventing tokens and made it describe usage of already-measured tokens only. `prompts/repo_profile/__init__.py` selects the current one. `prompts/common/project_rules.py` holds the "order of authority" every agent that sees the profile follows (the repository's real files outrank the generated profile, which outranks the model's own assumptions).

Schema: `schemas/repo_profile.py` (profile content, `repo-profile/4`), table `repo_profiles` (migration 12).

### 9.3 Making sure the sandbox can build the project - the stack system

The default sandbox image carries Python tools and Node. If the repository is Go, Rust, Java, Flutter or
anything else, checks cannot run in it. Rather than failing, the factory *stops at onboarding, shows what
is missing, drafts the needed files, and waits for a person to approve* (details in
`docs/stack-onboarding.md`).

**Theory - "stack knowledge as data".** Instead of `if language == "go": ...` scattered through the code,
each tech stack is described by files: a **toolchain** (the executables, the install command, the junk
files its tools litter, the package registries it fetches from) and a **bundle** (a Docker image and which
toolchains it carries). Code asks the registry. Adding a stack means adding data files, not changing
code.

Detection (`agents/stack/`) is deterministic: it reads manifest files (`package.json`, `pyproject.toml`,
`go.mod`, `Cargo.toml`, `pom.xml`, `build.gradle`, `*.csproj`, `Gemfile`, `pubspec.yaml`, ...) with safe
loaders, never executes anything from the repository, never follows symbolic links, and lets a value
leave only as a number, a name from a fixed vocabulary or an enumeration.

| File | What it does |
|---|---|
| `agents/stack/detect.py` | `detect_stack(root)`: walks the repository and produces a `StackManifest` per component (frontend, backend, ...). |
| `agents/stack/ecosystems.py` [966] | One reader per ecosystem; the manifest files in, `StackComponent` out. |
| `agents/stack/files.py` | Read-only helpers (text, JSON, TOML, YAML) with size limits. |
| `agents/stack/agent.py` | The **Stack agent**: only for a toolchain the registry does not have, it asks a model to draft the toolchain YAML. It never writes a Dockerfile; the factory renders that. |
| `agents/stack/parsing.py` | Accepts the model's text only if it is one JSON object, names exactly the toolchains asked for, and each validates as a `ToolchainSpec`. |
| `prompts/stack/v1.py` | The Stack agent's system prompt. |
| `schemas/stack.py` | The `StackManifest` types. |

The registry and renderer (`stacks/`):

| File | What it does |
|---|---|
| `stacks/spec.py` [317] | The data model: `ToolchainSpec` and `BundleSpec`. |
| `stacks/registry.py` [347] | Reads `sandbox/toolchains/*.yaml` and `sandbox/bundles/*/bundle.yaml` and answers: which languages the sandbox can build, which images the runner may start, which executables checks may run. It refuses a generated Dockerfile that is not exactly what its toolchains render to. |
| `stacks/coverage.py` | Given a detected manifest, which image already covers it, and what is the smallest thing to add. |
| `stacks/render.py` | Renders a bundle's Dockerfile and build script from its toolchains. Every generated image is the default image plus the toolchains' layers, so safety (unprivileged user, agent, git without hooks, read-only-root rules) is inherited and never written by a draft. |
| `stacks/proposal.py` | A proposal as files: build, show, check and write them. Writing is the last step and only to `sandbox/`. |
| `stacks/validate.py` | Deterministic checks of a drafted toolchain before a person sees it and again before it is written. The model that drafts it is not trusted: its output becomes build steps that run with the host's Docker and network. |
| `stacks/regenerate.py` | `python -m stacks.regenerate`: rewrites the generated files of every rendered bundle when the renderer improves. |
| `stacks/yamlio.py` | Strict YAML reader (no anchors, aliases, tags, duplicate keys), the same rules as the policy files. |
| `stacks/__init__.py` | Public surface. |

Orchestration (`orchestrator/stacks/`): `onboarding.py` (`StackOnboardingService`: assess -> prepare ->
verify), `drafting.py` (the loop around the Stack agent, with retries and composition from existing
toolchains), `service.py` (store a proposal, take a person's decision, write what they approved:
`DRAFT -> APPROVED -> written`), `verify.py` (after the person builds the image, prove it exists, starts,
runs the toolchain's smoke commands and install, stopping at the first failure so the message names the
cause). The person-facing flow is `cli/stack_gate.py`.

Data files:

| File | What it holds |
|---|---|
| `sandbox/toolchains/python.yaml`, `node.yaml` | Built-in toolchains (marked `builtin: true`): Python with pytest, ruff and mypy; the Node.js runtime for `node --test`. |
| `sandbox/toolchains/node-npm.yaml`, `sandbox/bundles/node-npm/` | Node.js with npm and npx for JavaScript and TypeScript projects (`languages: [JavaScript, TypeScript]`). A generated bundle: the default image plus npm copied from the pinned `node` image; `npm ci` (or `npm install --no-save` without a lock file) is its install step. The stack detector assigns it to every npm project, and the stack gate offers to build `ai-factory-node-npm` when it is missing. |
| `sandbox/toolchains/dart-flutter.yaml` | Dart and Flutter: tools `flutter` and `dart`, launcher `fvm`, the install command `{tool} pub get` with `--enforce-lockfile` when `pubspec.lock` exists, the `--no-pub` flag added to `flutter analyze` and `flutter test`, junk directories (`.dart_tool`, `.pub-cache`), root junk (`build`, `.flutter-plugins`), and the registry `pub.dev`. |
| `sandbox/bundles/default/bundle.yaml` | The default image `ai-factory-sandbox:0.5.0` with toolchains `python` and `node`. |
| `sandbox/bundles/dart-flutter/bundle.yaml` | The image `ai-factory-flutter` built from `sandbox/bundles/dart-flutter/Dockerfile` (a generated Dockerfile). |

**Theory - the install step with a network.** Checks run with the network off. But `flutter pub get` or
`npm ci` must download packages. The design: only a check of `kind: install` may declare
`network: proxy`; it runs on an **install runner** attached to an internal Docker network whose only exit
is a filtering proxy (see 13.5). Packages land in the workspace (for Flutter: `.pub-cache`), and every
later check reads them offline.

### 9.4 The CI check list

A repository's checks (install, lint, test, build) are described in a YAML file, one per GitLab project,
in the factory's own `validation_configs/` folder (never in the target repository, so the code under test
cannot change its own checks).

| File | What it holds |
|---|---|
| `validation_configs/examples/nextjs.yaml` | Example for a Next.js site: a required `test` check (`node --test`, because the sandbox has no npm), and a `preview:` section for the visual check (install with `npm ci --ignore-scripts`, serve with `npx next dev -p 3000`, port, ready path `/404`, two viewports 375x812 and 1280x800, `render_network: none`). |
| `validation_configs/examples/flutter.yaml` | Example for a Flutter app: `image: ai-factory-flutter:0.1.0`, then `install` (`flutter pub get --enforce-lockfile`, `kind: install`, `network: proxy`), `analyze` (`flutter analyze --no-pub --no-fatal-infos --no-fatal-warnings`, kind lint) and `test` (`flutter test --no-pub`). |
| `validation_configs/examples/python-demo.yaml` | Example for a small Python project: ruff lint, a non-required ruff format check (shows that a non-required check never blocks), mypy and pytest. Copy it under your repository's GitLab path. |
| `validation_configs/examples/django-nextjs.yaml` | Example for a Django backend with a Next.js frontend, as drafted by onboarding. |
| `tests/fixtures/validation_configs/bookreader/bookreader-web.yaml` | Test fixture (install, lint, test, build) used by the validation-engine tests. |
| `orchestrator/validation_configs/service.py` [307] | For a repository with no hand-written file: *draft* a list from the commands the repository itself declares, show it to a person, store the decision (`validation_config_drafts`), and load it. A hand-written file always wins. |
| `database/models/validation_config_draft.py` | The drafts table. |

Format and loader: see section 14 (`validation_engine/config.py`, `loader.py`).

**Theory - why a config per repository and not a default.** "Never defaulted" is stated at the top of every
file. A check list that silently falls back to "run the tests" could pass while checking nothing, so a
missing configuration is a refusal, not a pass (the fail-closed principle).

---

## 10. Part 3 - A workflow begins: creating it, the state machine, the graph

The person types a problem statement. `cli/screens/new_workflow.py` validates it with the same schema as
`POST /workflows` and asks `WorkflowService` to create a workflow. From this moment every stage reads and
writes through a small set of stores. They are explained here once because every later section uses them.

### 10.1 The services every stage uses

| Folder / file | What it does and why it exists |
|---|---|
| `orchestrator/workflows/service.py` [1062] | `WorkflowService`: the one application-level entry point for workflow control, called by the API routes and the CLI. Creates a workflow (storing the problem as a `RESEARCH` artefact), applies approvals, rejections, revisions and cancellations, resolves interventions, resumes interrupted workflows, and builds the "inspect" view with cost. It delegates state changes to the state machine and storage to the artefact and audit services. |
| `orchestrator/workflows/decisions.py` | The rules a human gate decision must pass *before* it is recorded (a comment required for reject or revision, the actor must be human), shared by the API and the CLI so neither re-implements them. |
| `orchestrator/workflows/stages.py` | Running the PM and Design stages: one implementation for both the API and the CLI (formerly the bodies of the `run-pm` and `run-design` routes). |
| `orchestrator/workflows/intervention.py` | Types for resolving a workflow waiting in `HUMAN_INTERVENTION_REQUIRED`: the three decisions (grant more iterations, mark failed, cancel), their errors and rules. |
| `orchestrator/workflows/exceptions.py` | Domain exceptions the API maps to HTTP status codes. |
| `orchestrator/artefacts/service.py` [313] | `ArtefactService`: create, version, link and retrieve artefacts. It numbers versions, computes the content hash, validates parent links and writes audit events. Nothing else may insert artefacts. |
| `orchestrator/artefacts/hashing.py` | Deterministic content hashing: `json.dumps(sort_keys=True, separators=(",", ":"))` then SHA-256, so key order or whitespace never changes the hash. |
| `orchestrator/artefacts/exceptions.py` | Artefact domain errors. |
| `orchestrator/audit/service.py` | `AuditService`: the only writer to `audit_events`. It has append and query, and *no update or delete method*, so immutability of the trail is a property of the code and not just a convention. |
| `orchestrator/checkpoints/service.py` | `CheckpointService`: create and retrieve checkpoints (durable snapshots of the state at meaningful points). A checkpoint is a plain application-level record, not the graph's own. |
| `orchestrator/agent_executions/service.py` | `AgentExecutionService`: records each model call (model, provider, tokens, cost, duration, status) on an `AgentExecution` row. This is what makes the cost summaries possible. |
| `orchestrator/agent_executions/llm_retry.py` | Bounded retry of one model call, shared by the PM and Design services: retried for rate limit, timeout, server error, connection error or an empty answer; not retried for errors a retry cannot cure. |
| `orchestrator/validation/*` | The reusable artefact validation layer (section 11.3). |

**Theory - immutable versions and content hashes.** An artefact is never edited. Changing it inserts a
new row with the next version number, and the row stores a hash of its content. This gives three
properties that an audit needs: you can prove nothing was altered (the hash would change), you can see
the whole history of a document (every version exists), and an artefact can *pin* the exact version of a
parent it was derived from.

**Theory - an append-only audit log.** Rows are only ever inserted. The audit trail records who or what
did what and when (51 event types: state transitions, artefact creation, agent executions, policy
violations, CI gate decisions, escalations, ...). Because the table has an identity `sequence` column,
events inside one transaction still have a definite order.

### 10.2 The state machine - `orchestrator/state_machine/`

**Theory - state machine.** A workflow is always in exactly one *state*, and only listed *transitions*
between states are allowed. Writing this down as a table makes illegal moves impossible to perform by
accident and makes behaviour easy to test: you can enumerate every legal transition. Here there are
**18 states** and **42 transitions**.

States in pipeline order: `NEW`, `PM_RUNNING`, `AWAITING_PRODUCT_APPROVAL`, `PRODUCT_REJECTED`,
`APPROVED_FOR_DESIGN`, `DESIGN_RUNNING`, `DESIGN_COMPLETE`, `READY_FOR_IMPLEMENTATION`,
`ENGINEERING_RUNNING`, `CI_RUNNING`, `REVIEW_RUNNING`, `CHANGES_REQUIRED`, `REVIEW_PASSED`,
`DRAFT_MR_CREATED`, `AWAITING_HUMAN_REVIEW`, `HUMAN_INTERVENTION_REQUIRED`, `FAILED`, `CANCELLED`.

| File | What it does |
|---|---|
| `transitions.py` | The **single authoritative map** of allowed transitions. Nothing else declares one. |
| `machine.py` | `WorkflowStateMachine`: the only code allowed to change `Workflow.current_state`. `transition()` first takes a row lock on the workflow (two callers cannot move the same workflow at once), then checks the map and the guards, writes the new state, audits it and can create a checkpoint. |
| `intervention.py` | The iteration-limit and human-intervention guards: `CHANGES_REQUIRED -> ENGINEERING_RUNNING` is refused when `iteration_count >= max_engineering_iterations + granted_iterations`; moving to `HUMAN_INTERVENTION_REQUIRED` requires the limit reached (or a reviewer decision of `failed`); leaving it requires a matching human resolution that has not been used before. |
| `audit.py` | Connects the state machine's transition-listener hook to `AuditService` (the machine itself is kept free of the audit service). |
| `states.py` | Re-exports the state enum, which lives on the ORM model because it is also the type of the column. |
| `exceptions.py` | Illegal transition and guard errors. |
| `orchestrator/ci/gate_guard.py` | Another guard: entering `REVIEW_RUNNING` or `REVIEW_PASSED` requires a passed CI gate, *recomputed from the stored CI result* (see section 14). |

### 10.3 The LangGraph graphs - `orchestrator/graph/`

**Theory - LangGraph.** LangGraph describes a pipeline as a graph: *nodes* are functions that take the
current state and return an update; *edges* connect them; *conditional edges* choose the next node from
the result. A node may call `interrupt()` to pause the graph until a person supplies a value, which is
how "wait for the product approval" is expressed. A *checkpointer* remembers where a paused run was.

Design choices visible in the code: the graph state holds only **identifiers and routing strings**, never
artefact content (so a checkpoint is tiny and the database stays the single truth); the thread id is the
workflow id; every router sends an unknown outcome to `END` (fail closed); and the graph's own
checkpointer is in memory, because the *real* position of a workflow is its stored state, from which a
resumed graph position is rebuilt.

| File | What it does |
|---|---|
| `build.py` | Builds the two graphs. The **front graph**: `run_pm` -> `await_product_approval` (interrupt) -> on approve `run_design` -> `check_design_ready` -> end; on revise back to `run_pm`; on reject or cancel end. The **delivery graph**: `run_engineering` -> `run_ci` -> `run_review` -> `run_merge_request`, with `run_ci` blocked-correctable and `run_review` changes-required both looping back to `run_engineering`; there is no edge from engineering straight to review. The delivery graph can start at engineering, ci, review or merge_request, so an interrupted workflow resumes at the right stage. |
| `nodes.py` [371] | Thin node functions. Each one reads the small ids it needs from the graph state, calls the one service method that does the real work, and writes the result back. Also the routers (`route_after_ci`, `route_after_review`, ...). |
| `state.py` | `WorkflowGraphState`: ids and small routing data only. |
| `deps.py` | `GraphDeps`: the per-run dependencies (database session, services) passed to the nodes, so nodes never construct their own. |
| `checkpointer.py` | The in-memory LangGraph checkpointer. |
| `resume.py` | Resumes a paused graph with a human decision without duplicating the existing approve / reject / revise / cancel domain methods. |

### 10.4 Files attached to a request

A request can carry files (images, `.txt`, `.md`): `factory run --attach [purpose:]path` or a
question on the New workflow screen. The purpose is `mockup`, `bug` or `reference`. Rules that hold
everywhere: the files are **data, never instructions**; the written request wins over them; nothing
over a limit is silently cut; and a workflow without files behaves exactly as before (the prompt
versions that mention files are used only when there are some).

How they travel: intake checks and masks them, a vision model puts each image into words for the
person to accept or edit, and they are stored with the new workflow. The PM, Design and Reviewer
agents get the text files and descriptions; the coding agent gets the files themselves; the visual
check compares mockups with the changed screens; the merge request names them; the
self-improvement judge sees them.

| File | What it does |
|---|---|
| `orchestrator/attachments/intake.py` | The boundary: accepts a file by what it contains, refuses links, oversize files and too many, sanitises names, masks secret-shaped text. |
| `orchestrator/attachments/images.py` | Refuses a cut-off or half-saved image (it would fail the coding run). Pixels are not decoded. |
| `orchestrator/attachments/describe.py`, `agents/attachment_describe/`, `schemas/attachment_notes.py`, `prompts/attachment_describe/v1.py` | One vision call per image at intake; the description is recorded with its cost. |
| `orchestrator/attachments/service.py` | Stores and lists the files; renders the fenced data block the text-only agents read. |
| `database/models/workflow_attachment.py` | **`workflow_attachments`**: the bytes (loaded only when read), purpose, hash and description. Migration `e8a1f4c7b392`. Removed with the workflow. |
| `cli/screens/attachments.py` | Asking for files, showing and editing descriptions, the privacy notice. |
| `agents/common/attachments.py` | The input type the PM and Design agents declare; prompts `pm/v9.py`, `design/v9.py`. |
| `integrations/opencode/runtime.py` (`stage_attachments`) | Writes copies to `.ai-factory/attachments/` (git-excluded, removed after each run) and passes `--file`; prompt `engineer/v11.py`. |
| `orchestrator/engineer/attachment_guard.py` | A change holding an exact copy of an attached file is refused before the push. |
| `orchestrator/review/assembler.py`, `agents/reviewer/render.py` | Section 11 of the review request; prompt `reviewer/v10.py`: a file alone never makes a change fail. |
| `orchestrator/ui_check/preview.py` (`_compare_mockups`) | A separate vision call (`visual_review/v3.py`); its `VIS-11` findings never block. |
| `orchestrator/merge_request/inputs.py`, `description.py` | Names, purposes and short hashes; a mockup nothing compared is listed as not verified. |
| `orchestrator/self_improve/dossier.py` | The judge reads the block, so what a file showed is not called added scope. |

---

## 11. Part 4 - The Product Manager agent and the product approval gate

### 11.1 What happens

1. The stage first runs **onboarding** (section 9) and gets the PM *slice* of the repo profile.
2. `PMAgentService` calls the PM agent with the problem statement (or on a revision: the previous output
   plus the human's comment).
3. The model's answer is parsed, validated against the schemas and, if valid, stored as a
   `PRODUCT_OPPORTUNITY` and a `USER_STORY` artefact; otherwise the answer is sent back with the errors
   for up to five attempts, after which the workflow becomes `FAILED` with `SCHEMA_VALIDATION`.
4. The state becomes `AWAITING_PRODUCT_APPROVAL` and the person decides at the **product gate**: approve,
   request revision (comment required), reject (comment required) or cancel.

### 11.2 The files

| File | What it does |
|---|---|
| `agents/pm/agent.py` [272] | `PMAgent`: a pure agent-layer class. It builds the prompt, calls the configured `LLMProvider` and returns the raw text. It never touches the database, never persists, never decides whether its own output is valid. |
| `agents/pm/input.py` | The two supported input shapes: a human-written problem statement, or a Research artefact. Keeps context focused (no unrelated history). |
| `agents/pm/__init__.py` | Public interface. |
| `prompts/pm/v1.py` to `v4.py`, `__init__.py` | Versioned system prompts (see 12.3). v1 is the base; v2 adds an evidence rule (do not claim what the existing behaviour is unless the input said so); v3 adds how to use the repository profile (reference data, never evidence); v4 adds that anything the story leaves out of the request must be listed as `DEFERRED:` rather than silently dropped. `CURRENT_PROMPT_VERSION` selects the version. |
| `orchestrator/pm/service.py` [518] | `PMAgentService`: the glue. Calls the agent, parses, runs the validator, persists valid artefacts through `ArtefactService` (the opportunity inside a savepoint that is rolled back if the story fails), records the execution and audit events, retries with the errors. It overwrites the model's research id with the real one. |
| `orchestrator/pm/parsing.py` | Parses the raw completion into opportunity and story dictionaries; isolates "is this JSON with the two expected keys". |
| `orchestrator/pm/exceptions.py` | PM orchestration errors. |
| `schemas/product_opportunity.py`, `schemas/user_story.py`, `schemas/research.py` | The contracts. |

### 11.3 The validation layer - `orchestrator/validation/`

Every agent output passes through the same validation pipeline before it can become an artefact
(`Agent -> Reusable validator -> Artefact`).

| File | What it does |
|---|---|
| `validator.py` | `ArtefactValidator.validate`: the single entry point every agent uses. |
| `schema_validator.py` | **Structural** validation: malformed JSON, required fields, types, enums, nesting; delegates to the Pydantic model registered in `schemas.ARTEFACT_SCHEMAS` and translates its errors into the project's own error type. |
| `reference_validator.py` | **Referential** validation: do the artefact ids the payload cites actually exist? Deliberately separate from structure. |
| `validation_models.py` | Plain dataclasses for results and errors. Validation failure is an expected, common outcome for LLM output, so it is returned, not raised. |
| `design_validator.py` | Cross-field checks for the design: story ids and acceptance-criteria coverage. |
| `design_ui_validator.py` | Does the design fit the target project's existing UI? Every component path, class, token and reference file the design names must exist in the pinned profile. |

### 11.4 The approval gate

`cli/gates.py` shows the PM output as cards (`cli/ui/cards.py`) and records the decision through
`orchestrator/workflows/decisions.py` and `WorkflowService`. The permitted decisions and mandatory
comments come from `policies/approval_policy.yaml`. The `Approval` row stores who, when, what and why.
Only an actor of type *human* may decide a gate; this is checked in the policy engine and the state
machine, not only in the UI. In the graph the same decision resumes the paused `await_product_approval`
node (`orchestrator/graph/resume.py`).

---

## 12. Part 5 - The Design agent and the design gate

### 12.1 What happens

After the product approval the state is `APPROVED_FOR_DESIGN`. The Design stage:

1. Gives the Design agent the approved story, the **Design slice** of the pinned repo profile (the
   design system: tokens, components to reuse, layout patterns), and the **reference files** (the
   existing pages or components closest to what is being built).
2. Receives a design document with **12 required sections**: feature overview, user journey,
   components, states, interactions, error handling, empty states, loading states, accessibility
   requirements, edge cases, technical constraints and test scenarios (a section with nothing to say
   must contain a "Not applicable" entry). A 13th part, `ui_consistency` (`design-v2`), binds the design
   to real code: which reference files, which element builds with which component or recipe and which
   classes and tokens, which components are reused, which new components or dependencies are justified.
3. Validates it, in this order, stopping at the first failure and feeding errors back for up to three
   attempts: schema (strict, size and depth limits) -> semantics (right story and version, every
   acceptance criterion covered by a test scenario) -> UI against the profile (referenced files and
   components exist, classes and tokens are defined and not broken) -> references (every cited artefact
   exists).
4. Stores it as a `DESIGN` artefact; state `DESIGN_COMPLETE`.
5. Runs the deterministic **readiness gate** (no model): re-verifies the *stored* design against the
   *current* story; on success `READY_FOR_IMPLEMENTATION`.
6. If the person switched the optional **design gate** on (a switch in the CLI main menu), a human
   approves, requests revision or rejects the design before step 5 proceeds. A rejection ends the
   workflow (recorded as cancelled); a revision sends the design back to the agent as a new version.

### 12.2 The files

| File | What it does |
|---|---|
| `agents/design/agent.py` | The pure Design agent layer: prompt construction and the model call. It also sends the reference files as a separate message. |
| `agents/design/input.py` | Validated, focused input types for the agent. |
| `agents/design/__init__.py` | Public interface. |
| `orchestrator/design/service.py` [450] | Design orchestration: call, parse, validate (all four stages), persist, trace, retry with the errors. |
| `orchestrator/design/parsing.py` | Parses the agent's JSON envelope without schema validation. |
| `orchestrator/design/readiness.py` | The deterministic gate `DESIGN_COMPLETE -> READY_FOR_IMPLEMENTATION`. No model call anywhere. Its docstring explains why a readiness failure leaves the workflow at `DESIGN_COMPLETE` rather than failing (no such edge exists, deliberately). |
| `orchestrator/design/markdown.py` | Deterministic Markdown rendering of a validated design: shown in the CLI and in the merge request description. It renders `ui_consistency` as an element-by-element build table the engineer can follow. |
| `orchestrator/design/exceptions.py` | Design orchestration errors. |
| `schemas/design.py` | The `DESIGN` contract (`design-v1` still loads, `design-v2` adds `ui_consistency`). |
| `orchestrator/validation/design_validator.py`, `design_ui_validator.py` | The semantic and UI validators (section 11.3). |

### 12.3 Prompts and their versions - `prompts/`

**Theory - prompts as versioned code.** A prompt is a program written in natural language. Treating it
like code means: it lives in a file, it has a **version string** recorded on every artefact it produced
(so you can tell which wording made which output), and old versions are never edited, only superseded
(they stay importable because stored artefacts name them). Every module here has the same shape: a
`PROMPT_VERSION` constant and a render function; `__init__.py` picks the current one. A new version is
created whenever a real run showed a gap, and the module docstring says which run. This is why the
docstrings in `prompts/` read like short incident reports.

| Folder | Versions and what each added |
|---|---|
| `prompts/common/project_rules.py` | The shared **order of authority**. Created after workflow `f36cadcc` looped three times: the Design agent invented a detail the code already settled (string ids) and the Reviewer, who could not see the code, enforced the invented design. The rule: files in the repository outrank the profile, which outranks anything a model assumes. |
| `prompts/design/` | `v1` the base; `v2` all 12 sections required and non-empty; `v3` states the JSON types, the `design_id` format and how a test scenario cites an acceptance criterion (models were guessing); `v4` adds the order of authority and rules for the project context; `v5` adds the style guide (the design system of the target repository); `v6` adds the checkable `ui_consistency` section. |
| `prompts/pm/` | see section 11.2. |
| `prompts/engineer/` | `v1` the fixed wording of the engineer's instructions; `v2` review-feedback provenance for corrections; `v3` project context and a stop to re-exploring on every correction; `v4` the style guide; `v5` story-specific reference files, the UI design table and the in-sandbox self-check; `v6` after a real run that ended with no change at all (the agent had spent nine steps reading the self-check's own source files and then tried to test in `/tmp`, which OpenCode refuses). |
| `prompts/reviewer/` | `v1` independent check of the change; `v2` the strict `review/2` contract; `v3` correction-loop section 6; `v4` project-context awareness; `v5` style judgement; `v6` shifts style checking to the UI consistency check that runs earlier, leaving the model the judgement code cannot make (hierarchy, rhythm, tone). |
| `prompts/repo_profile/` | see section 9.2. |
| `prompts/stack/v1.py` | see section 9.3. |
| `prompts/visual_review/v1.py` | The visual review: screenshots in pairs (a page the change touched against an existing reference page at the same viewport) and a blocking bar: the same kind of element looks different, the shell / nav / footer is missing, the layout breaks on mobile, or a colour is off the palette. Taste never blocks. |
| `prompts/visual_describe/v1.py` | The "what changed" description per page. |

### 12.4 Shared context used by Design, Engineer and Reviewer - `agents/common/`

| File | What it does |
|---|---|
| `project_context.py` | The one renderer for the **project-context block** every agent sees, so all three read the same framing from the same pinned profile (each their slice). |
| `style_guide.py` [388] | The one renderer for the **style guide**: human design documents first (they win), then rules and things to avoid, the page shell and composition, element recipes, components with real call sites, defined tokens (broken ones flagged), code style, and verbatim example blocks. |
| `ui_references.py` [327] | `select_references`: picks the 3 to 5 existing files closest to a story ("build the change like these"), by explicit mentions, term overlap against paths, routes and headings, structural siblings, and the sources of components the design reuses. Deterministic and budgeted (about 16k characters). |

**Theory - why "copy the nearest sibling".** "Look like the rest of the product" is easiest to meet by
copying the nearest existing example, not by following abstract rules. A new page is built like the page
next to it; a link is built the way links already are. That is the reason for this module and the
reference-file messages to three agents.

---

## 13. Part 6 - Engineering: the sandbox, the coding agent and the pushed branch

### 13.1 What happens in one engineering iteration

`READY_FOR_IMPLEMENTATION` (or `CHANGES_REQUIRED`) enters the delivery graph at `run_engineering`. In the
CLI, `cli/gates.py` first asks the person to **confirm the push** (the factory is about to create a branch
on the real repository). Then `orchestrator/engineer/run.py::run_engineering` runs these phases. Each
phase writes an audit event and commits, so another process can watch progress (`cli/phases.py`).

| # | Phase (function in `run.py`) | What happens |
|---|---|---|
| 1 | `_preflight` | Refuse early, changing nothing: is the repository allow-listed, is the iteration limit reached, does the design pass the readiness checks again, for a correction does the feature branch still sit exactly at the last pushed commit. |
| 2 | `_create_workspace`, `_begin` | Create an isolated host folder for this run; move the workflow to `ENGINEERING_RUNNING` through the state machine; write a checkpoint. |
| 3 | `_clone_and_branch` | Clone the repository with the **read** token (a shallow clone) and create the feature branch `ai-factory/US-nnn-slug` (iteration 1) or check out the existing branch (corrections). A clone failure is retried from a clean folder. |
| 4 | `_setup` | For stacks that need dependencies (Flutter's `pub get`, npm): run the toolchain's install command on the *install runner* (a network that can only reach the package registry), once, into the workspace. |
| 5 | `_install_ui_check` | Copy the UI self-check script and the project's vocabulary into `.git/ai-factory/` (outside the working tree, so they never appear in the diff). |
| 6 | `_baseline` | Run the repository's tests before the agent changes anything. On iteration 1 a failing baseline is a problem with the repository (not the agent); on corrections it is expected to fail. |
| 7 | `_assemble` | Build the `CodingTask`: story, acceptance criteria, design, review feedback (corrections), rules, repository metadata, and the fenced untrusted material (reference files, style guide, project context). Recorded as an `ENGINEERING_TASK` artefact with a *context manifest*. |
| 8 | `_code` -> `_harness_attempt` | Start the coding agent (OpenCode) inside the sandbox container with the workspace mounted and **no GitLab credential**. It edits files and may run commands, within its tool allow-list. Timeout and process-tree kill are enforced from outside. |
| 9 | `_policy_check` | On the trusted side, inspect what changed in two ways: the changed paths against the forbidden-change list (CI configuration such as `.gitlab-ci.yml`, and `.git`), and the workspace integrity check (symbolic links, device files, files over the size limit, files matching forbidden patterns such as keys and credentials, total size). A violation discards the work. |
| 10 | `_post_run_tests` | Run the tests again on the changed code. By default a failure means nothing is pushed (configurable). |
| 11 | `_commit_and_push` | Through `GitLabService` with the **write** token: commit as the bot identity and push the feature branch with a plain fast-forward. There is no force-push, rebase, branch deletion or merge anywhere in this code path. |
| 12 | `_record_success`, `_finish`, `_cleanup_workspace` | Keep the change as a patch (`_keep_patch`, stored as `committed_patch` with the base commit it applies to), so the version can be rebuilt after its branch is gone. Write the `ENGINEERING_RUN` and `CODE_EXECUTION_RESULT` artefacts (status, commit, files changed, tokens, cost, retries, logs), move the workflow to `CI_RUNNING`, delete the workspace and sweep orphaned containers. |
| (failure) | `handle_failure` | Any failure after the run started is recorded in one place (below) and the workflow moves to `FAILED` (or stays resumable). |

Who may do what: this process is the only one with credentials. The coding container gets only the model
API key, through an environment allow-list; nothing else.

### 13.2 Files of the engineering orchestration - `orchestrator/engineer/`

| File | What it does |
|---|---|
| `run.py` [1321] | `run_engineering` and the phases above, as plain functions (a LangGraph node merely calls it). Contains the retry wiring (`ctx.retrying(...)`) and failure classification. |
| `run_context.py` [341] | `RunContext` and `EngineeringDeps`: the shared state and collaborators of a run (database, services, runners, harness, settings, results so far). Kept apart from `run.py` so the success path, failure handler and resume all use it without importing each other. |
| `run_models.py` [226] | `EngineeringSettings`, `RepositoryConfig` (project, base branch, sandbox image, setup commands), the result models. They cannot carry credentials: only ids, SHAs, counts and redacted text. |
| `run_records.py` [233] | The artefacts a run leaves, for success and failure alike: `ENGINEERING_RUN` (status, failed phase and category, the classified failure, every retry attempt, evidence) and `CODE_EXECUTION_RESULT`. |
| `assembler.py` [467] | `EngineeringContextAssembler`: fetches the design, the story it implements and (from iteration 2) the latest review from the artefact store, loads the repository view, calls the pure builder and records the result. |
| `step.py` | `EngineeringStepService`: the engineering step of the loop. Picks the iteration (1 from `READY_FOR_IMPLEMENTATION`, N+1 from `CHANGES_REQUIRED`), checks the limit, runs, and returns an outcome the graph routes on. |
| `failure_handler.py` [340] | `handle_failure`: the one place a terminal engineering failure is recorded. An ordered, defensive routine where each stage runs in its own savepoint and `try`, so a failure of the artefact store or audit log halfway does not lose the rest. |
| `resume.py` [742] | `prepare_resume` / `resume_engineering` / `check_resumable` / `detect_stale_run`: whether a failed (or crashed) run may be resumed, restoring the workflow to the state it had when the run began (latest valid checkpoint). Refuses when the failure needs a human, no state was preserved, or the resume budget (policy `max_resumes`, plus what a person granted) is used. Every refusal carries plain-language next steps. |
| `iteration_links.py` | How iteration N is linked to iteration N-1 in the artefact chain, whatever sent the workflow back. |
| `exceptions.py` | Precondition errors the assembler reports instead of guessing. |

### 13.3 The agent side - `agents/engineer/`

The Engineering "agent" is intentionally thin. It knows nothing about OpenCode, Docker, Git, CI or the
database. The factory, not the agent, commits and pushes.

| File | What it does |
|---|---|
| `agent.py` | `EngineeringAgent`: builds the task with an injected assembler and runs the harness. |
| `harness.py` | The `CodingHarness` abstraction: `run(task, workspace) -> CodingResult`. The contract: stay in the workspace, enforce the timeout from outside, never leak exceptions, redact secrets. |
| `models.py` | `CodingTask`, `CodingResult` and friends, harness-agnostic. |
| `factory.py` | Builds the configured harness. The only module outside `integrations/opencode/` allowed to import the OpenCode adapter; a test enforces that. |
| `testing.py` | `FakeCodingHarness` for tests (no model calls). |
| `failures.py` [722] | The **failure taxonomy** and the single classifier (`classify`): every failure becomes an `EngineeringFailure` with a category (timeout, rate limit, model failure, command failure, no changes, git conflict, policy violation, ...), a sub-reason, whether a retry is eligible, where it happened, a scrubbed message and a recommended action (retry, fix config, human intervention, abort). |
| `retry.py` | `run_with_retry`: one generic executor; retries only what the classification marks eligible *and* the retry policy allows, with back-off and a global retry cap. |
| `failure_report.py` [886] | `build_failure_report`: the complete explanation of why a run failed (expected, found, steps, attempts, output, traceback, next steps), built only from what the run stored. Shown by `/failure`. |
| `schema_export.py` | Writes `schemas/coding_task.schema.json` and `coding_result.schema.json` from the models. |
| `context/` | The pure, database-free context assembly (next table). |

Context assembly (`agents/engineer/context/`):

| File | What it does |
|---|---|
| `builder.py` | Pure: already-fetched, already-validated inputs -> `CodingTask` + manifest. No database, filesystem or clock. |
| `render.py` [344] | Deterministic rendering of the instructions from the versioned template. Fixed headings and numbers (1 Task, 2 Story, 3 Acceptance criteria, 4 Design, 5 Review feedback, 6 Rules, 7 Repository metadata, 8 untrusted material). Identical inputs give byte-identical text. |
| `budget.py` | Character budgets (88,000 overall) and the visible-truncation helper (`[truncated: N bytes omitted]`). Story, criteria and design are never cut: too large is an error. |
| `strategy.py` | Every "include X?" decision in one place (research question RQ5 can vary it). |
| `feedback.py` [275] | Selects the review feedback the engineer must act on in iteration 2 and later: only the latest review, only blocking items unless the strategy asks for more. |
| `branch_diff.py` | The changes already on the feature branch, for a correction. |
| `repo_loader.py` [286] | Read-only, size-limited view of the checked-out repository for orientation: allow-listed instruction files, marker files by name, the file tree. Never reads `.env*`, keys or credentials. |
| `models.py`, `protocol.py` | Typed values and the assembler protocol (defined here so the agent layer stays free of database imports). |
| `prompts/engineer/v1..v6` | The wording (see 12.3). Changing any text must bump `TEMPLATE_VERSION`. |

### 13.4 The OpenCode adapter - `integrations/opencode/`

**Theory - a coding harness.** OpenCode is an open-source terminal coding agent: given an instruction and
a folder it reads files, edits them and runs commands, calling a language model in a loop. The factory
treats it as a replaceable tool behind the `CodingHarness` interface, driven headlessly with
`opencode run --pure --dir <workspace> --format json --model <provider>/<model>`. `--format json` emits
one JSON event per line, which the adapter parses for token counts, cost and tool usage.

| File | What it does |
|---|---|
| `harness.py` [342] | `OpenCodeHarness`: runs OpenCode headlessly, captures redacted output, parses events, classifies the outcome (timeout, model failure, command failure, invalid result, no changes). `run` never raises. |
| `runtime.py` | *Where* it runs: on the host (debugging, tests) or in the sandbox container. A `Runtime` turns a task into a launch (arguments, env names, secrets to redact). The container timeout is the task timeout plus a margin, capped by the policy ceiling. |
| `process.py` | Run a command with a hard timeout and kill the whole process tree on expiry (POSIX process groups and signals; Windows process groups). |
| `events.py` | Parses the JSON event stream tolerantly (the shapes are observed with OpenCode 1.18.x, not a documented contract). |
| `changes.py` | Read-only change detection: before / after fingerprints of the git status and content, so files already dirty are not reported as changes. |
| `env.py` | The environment OpenCode starts with: an explicit allow-list, nothing inherited. |
| `executable.py` | Locates the binary without going through `cmd.exe` (a batch shim on Windows would route arguments through the shell's metacharacter handling). |
| `redaction.py` | Masks keys and tokens in OpenCode output before it is logged or stored. |

### 13.5 The sandbox - `sandbox/`

**Theory - what a hardened container is.** A Docker container is an ordinary process with its own view of
the filesystem and network, isolated by the kernel (namespaces, cgroups). It is not a virtual machine:
what you do *not* configure is shared with the host. The sandbox therefore starts every container with a
fixed set of restrictions:

* `--read-only` root filesystem (the image cannot be modified), with small `--tmpfs` memory-backed folders
  for `/tmp` and home;
* `--cap-drop ALL` (no special kernel privileges) and `--security-opt no-new-privileges`;
* a non-root `--user` (uid 10001), `--pids-limit`, `--memory` with no swap, `--cpus`, file-size and
  open-file ulimits;
* `--pull never` (never download an image at run time) and an image **name allow-list**;
* exactly **one** host folder mounted (the workspace), with `.git` re-mounted **read-only** over it so
  the agent cannot rewrite history or hooks, and a deny-list of mount sources;
* a **network mode**: `none` (no network at all, the default for checks), `proxy` (an internal Docker
  network whose only exit is a filtering proxy, used for the agent step and for dependency installs), and
  `bridge` (unrestricted, disabled unless a development switch is set);
* a label `ai-factory.sandbox=true` so orphaned containers can be found and removed after a crash.

The builder emits these flags and then **re-parses its own finished argument list against an allow-list of
flags** (`assert_safe_create_args`): anything it would not have generated itself is rejected, as defence
in depth.

| File | What it does |
|---|---|
| `docker_cli.py` [434] | The single choke point for every `docker` call: argument lists only, never a shell; an allow-list of subcommands (no `exec`, `cp`, `run`, `build`, `pull`, `push`, `commit`); a timeout on every call; a minimal environment (the parent's is not inherited). |
| `docker_runner.py` [717] | `DockerRunner.run(spec)`: validate -> snapshot the workspace -> `docker create` -> `start` -> wait (timeout and a disk-size watchdog enforced from outside) -> `inspect` -> `logs` -> integrity check -> `rm -f -v` (always). Infrastructure problems raise `SandboxError`; outcomes of the command itself (non-zero exit, timeout, out of memory) are returned as a result, not raised. |
| `command_builder.py` [414] | Builds the `docker create` arguments and verifies them (see above). The hardening flags cannot be switched off by the spec. |
| `config.py` | `SandboxSettings` and `build_sandbox_policy`. Security values come from the policy files; `SANDBOX_*` variables may only *tighten* them (the smaller wins) and supply deployment values (image name, proxy URL). |
| `policies.py` | `SandboxPolicy`: the typed ceiling every run is checked against; defaults are the most restrictive (no network, read-only `.git`, no secrets, no bridge). |
| `models.py` | `SandboxSpec` (what to run: image, command, env, network mode, timeout) and `SandboxResult`. No field can carry a raw docker argument. |
| `mounts.py` | Workspace validation and mount construction; every source is checked against a deny-list. |
| `network.py` | Resolves a network mode to a plan, failing closed; for `proxy` it sets `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`. |
| `integrity.py` | Post-run checks on the trusted side: symlinks, devices, files over the size limit, forbidden patterns, total size. Walks never follow symlinks. The runner only reports; the caller decides. |
| `reaper.py` | Removes orphaned sandbox containers (only those with the sandbox label). |
| `errors.py` | Typed sandbox infrastructure errors. |
| `gateway.py`, `session_check.py`, `preview_gateway/gateway.py` | The preview gateway: a fixed container that forwards one TCP port so a browser can open a running dev server that sits on an internal network (section 18). |
| `preview/capture.py`, `preview/compare.py` | Scripts that run **inside** the preview image: render pages and screenshot them; compare pairs of screenshots and draw where they differ. Untrusted PNGs are decoded in the sandbox, never on the host. |

Images and proxies (non-Python files in `sandbox/`):

| File | What it builds or does |
|---|---|
| `sandbox/Dockerfile`, `build_image.sh` | The default image `ai-factory-sandbox:0.5.0`: a two-stage build. Stage 1 (`node:22-slim`) installs OpenCode and extracts its self-contained binary plus the `node` binary. Stage 2 (`python:3.12.13-slim-bookworm`) adds git (hooks disabled system-wide), ripgrep, pinned `pytest`, `ruff`, `mypy`, an unprivileged user (uid 10001), and copies in `opencode` and `node`. It has **no npm and no package manager access** at run time. `build_image.sh` runs `docker build` with only `sandbox/` as the context. |
| `sandbox/bundles/dart-flutter/Dockerfile`, `build_image.sh` | `ai-factory-flutter`: the same base plus the pinned Flutter SDK (3.32.6, matching the project's `.fvmrc`) with the engine artifacts pre-downloaded so analyze and test run offline; the SDK's own dependency cache lives in `/opt/pub-cache`, and the project's packages go to `/workspace/.pub-cache`. No Android SDK. |
| `sandbox/preview/Dockerfile`, `build_image.sh` | `ai-factory-preview:0.2.0`: Node 22 with Playwright and Chromium, to render pages for the visual check and screenshots. |
| `sandbox/preview_gateway/Dockerfile`, `build_image.sh` | `ai-factory-preview-gateway:0.1.0`: a tiny Python TCP forwarder. |
| `sandbox/proxy/Dockerfile`, `entrypoint.sh`, `squid.conf.template`, `docker-compose.sandbox-proxy.yml` | The **egress proxy** (`ai-factory-egress-proxy:0.2.0`): Alpine plus Squid (tinyproxy until 0.1.0, which relayed an npm install about 30 times slower). `entrypoint.sh` turns `EGRESS_ALLOWLIST` (comma-separated domains) into a `dstdomain` list (each domain and its subdomains) and refuses an invalid name; `EGRESS_MIRRORS` (`PORT=host`) adds a plain-HTTP mirror port that forwards only to that allow-listed registry over TLS (the preview proxy serves the npm registry on 8889, which install runs use directly through `NPM_CONFIG_REGISTRY`: npm through a forward proxy opens a tunnel per download and ran out of memory). `squid.conf.template`: port 8888, private-network sources only, deny by default, CONNECT only to 443, no cache, no access log. The compose file starts two instances: one for the coding agent (allowing only `openrouter.ai`, the model API) and the preview proxy for installs (default `registry.npmjs.org,pub.dev`; the factory adds a stack's registries itself, `orchestrator/environment/install_proxy.py`). |

**Theory - the allow-list egress proxy.** The container cannot reach the internet directly (it is on an
internal Docker network with no gateway). Its `HTTP_PROXY` points at the Squid proxy, which accepts CONNECT
tunnels only to domains on the list and only on port 443 and denies everything else. This gives the coding
agent exactly the model API and nothing more, and lets an install step reach exactly the package
registry.

### 13.6 The older controlled-change pipeline - `engineering/`

Before the OpenCode engineering run existed, the factory had a **scripted** pipeline that proved
the safety chain: clone -> branch -> sandboxed edit -> integrity and path checks -> commit -> push ->
diff -> Draft MR. Much of it is still used, and it doubles as the end-to-end test harness.

| File | What it does |
|---|---|
| `delivery.py` [331] | **Used by the product.** `build_delivery_stack`: wires the real engineering dependencies, the CI service, review, the correction loop and the MR step into a `DeliveryStack` with a `GraphDeps` for the delivery graph. It builds the per-repository sandbox image, the install runner on the proxy network, and the repository configuration (including setup commands from the toolchain). It always builds the *pushing* stack: there is no useful dry run of the whole loop. |
| `workspace_digest.py` | Hashes the working tree before and after the sandbox, giving an independent answer to "which paths changed?"; ignores junk directories for the stack. |
| `workspace_patch.py`, `workspace_reset.py` | Keep a read-only patch as evidence when a run ends without a push; put a clone back to a known commit and a clean tree before a step is retried. |
| `controlled_change.py` [1013] | `ControlledChangePipeline`: the full scripted chain; trusted side holds the tokens, untrusted side is a container with none. |
| `composition.py`, `models.py`, `modifiers.py`, `report.py`, `secret_scan.py` | Wiring for the CLI and end-to-end tests; typed requests / results; the scripted stand-in for the coding agent; the audit collection and evidence report; a secret scanner that refuses to write a report that would leak a token. |
| `engineer_cli.py`, `demo_run.py`, `smoke_check.py`, `seed.py`, `guard.py`, `local_remote.py`, `ci_side_effects.py` | Developer commands: run one engineering iteration; drive a workflow through the whole delivery half; run the slot-5 smoke test (exit code 0 PASS); seed a workflow from hand-written inputs; the disposable-repository guard (`E2E_ALLOWED_PROJECTS`); a local bare repository standing in for GitLab; an offline analysis of what a push or MR could trigger in the repository's CI; the bot access check. |

---

## 14. Part 7 - The CI gate: validation engine, UI check, visual check

### 14.1 What happens

After a successful push the workflow is in `CI_RUNNING`. `CiStepService` (`orchestrator/ci/step.py`)
runs the repository's own checks **on the pushed commit**, then judges them with a pure function. The
result is a *fact*, not an opinion, and the Reviewer cannot override it:

```
CI_RUNNING -> run the checks -> store CI_RESULT -> evaluate the gate
    passed                    -> REVIEW_RUNNING
    blocked_correctable       -> CHANGES_REQUIRED   (engineering gets the failure lines)
    blocked_non_correctable   -> FAILED
```

Steps inside: (1) read the latest `ENGINEERING_RUN` artefact to learn the iteration and repository;
(2) obtain a fresh checkout of what was pushed through a `WorkspaceProvider`
(`orchestrator/ci/gitlab_workspace.py`, because `run_engineering` deletes its own workspace); (3) run the
sandbox checks in order; (4) run **host checks** (the UI consistency check, the visual check) on the same
checkout; (5) record everything as one `CI_RESULT`; (6) evaluate the gate; (7) transition. The step is
**re-entrant**: if a CI result for the iteration already exists it is not run again, the gate is only
re-evaluated. If no result can be produced at all, the gate sees a missing result and the workflow goes
to `FAILED` (fail closed).

### 14.2 The validation engine - `validation_engine/`

**Theory - config-driven checks.** Every project has its own definition of "good": which linter, which
tests. The factory does not guess; each repository has a YAML check list (section 9.4) read by this
package. A check is *one plain command*, split into an argument list without a shell (no pipes, `&&`,
redirects or variables), so there is no shell for a model-influenced string to escape into.

| File | What it does |
|---|---|
| `config.py` [272] | The check configuration models (Pydantic, unknown fields forbidden). `ValidationConfig`: `version`, `stop_on_failure`, optional `image`, `checks`, optional `preview`. `CheckConfig`: `name`, `command`, `required`, `timeout_seconds` (default 300, at most 3600), `working_directory`, `kind` (install / lint / test / build / other, defaulted from the name), `network` (`none` or `proxy`, proxy only for an install check). Commands are parsed with the policy engine's `parse_command_string`, so shell syntax is refused at load time. |
| `loader.py` | Finds `validation_configs/<group>/<project>.yaml` (or `.yml`) for a GitLab project path, validates it, and reports every problem at once. A missing file is an error, never a default; two files for one project is an error. |
| `runner.py` [261] | Runs the checks in order, each as one `DockerRunner.run(..., context="validation")`, so the command allow-list, resource limits and timeouts all apply. An install check on the proxy network uses the install runner. A sandbox error stops the run. |
| `models.py` | In-memory results (`ValidationRunResult`, per-check results). The status and failure-category enums are defined once in `schemas/ci_result.py`. |
| `ci_result.py` | Pure functions turning a run into the `CI_RESULT` artefact content: each output stream capped to a head and a tail, with failure categories: `INSTALL_FAILURE`, `LINT_FAILURE`, `TEST_FAILURE`, `BUILD_FAILURE`, `COMMAND_FAILURE`, `TIMEOUT`, `POLICY_VIOLATION`, `DOCKER_FAILURE`, `RESOURCE_LIMIT`. |
| `recording.py` [416] | `run_and_record_validation`: the one call the CI step makes. Runs the engine, builds the CI result, validates it against its schema, stores it through the artefact store and writes the audit events (`VALIDATION_STARTED`, `VALIDATION_CHECK_COMPLETED`, `VALIDATION_COMPLETED`). |
| `gate.py` [337] | `evaluate_ci_gate`: pure and deterministic (no model, no database, no I/O). From the stored result it decides `passed`, `blocked_correctable` or `blocked_non_correctable`. Rules: every required check passed and at least one check is required -> passed; a required check that failed or timed out (policy `ci_gate.required_timeout`) or was skipped because of one -> correctable; a sandbox error, a policy rejection, no required checks, or a missing or invalid result -> non-correctable. |
| `review.py` [316] | The Reviewer's and engineer's view of the CI result: a short citable summary of the verdict and each failed required check with category and location, plus `ci_feedback_lines` (at most 15 lines, each under 600 characters) for the correction task. The Reviewer never parses raw logs. |
| `stacks.py` | What a stack other than the default needs to be built and tested (Flutter / Dart so far): the install check, the `--no-pub` adaptation, the Flutter image name. Since the stack registry exists, the toolchain YAML is the source of truth for the details. |
| `schema_export.py` | Writes `schemas/ci_result.schema.json` from the model. |
| `errors.py` | Validation-engine errors. |
| `__init__.py` | Public surface: `run_validation`, `load_validation_config`, and the gate. |

The same `orchestrator/ci/` folder:

| File | What it does |
|---|---|
| `step.py` [361] | `CiStepService`: the step described in 14.1; holds the optional `install_runner`. |
| `gate_guard.py` | Evaluates the gate from what is stored and *refuses transitions it forbids*: entering `REVIEW_RUNNING` or `REVIEW_PASSED` needs a passed gate recomputed from the stored artefacts. So even a bug elsewhere cannot send unchecked code to review. A refusal is audited. |
| `gitlab_workspace.py` | The GitLab-backed `WorkspaceProvider`: a fresh checkout of the pushed feature branch. |

### 14.3 The UI consistency check

**The problem it solves.** A coding model tends to write UI that is *almost* right: a heading styled by
guess, a link that is not built the way this project builds links, a page missing the shared layout.
Checking that with a model is slow and unreliable, so the project measures its own look
(`agents/repo_profile/style.py`, `design_tokens.py`) and then checks added lines **with code**.

**Theory - one checker, two places.** `factory_common/ui_check/` is standard-library-only Python, on
purpose. The same package runs on the host (the CI gate, with the pinned profile) and inside the coding
sandbox (the engineer's self-check, copied into `.git/ai-factory/`). The engineer can therefore run
exactly the check that will later judge its work, and both always agree.

| File | What it does |
|---|---|
| `factory_common/ui_check/core.py` [778] | The rules. Input: the files a change touched and the project's measured look. Output: violations, each with the place, the rule, the evidence (counts from the project) and a concrete **computed fix** taken from the project (for example "links that look like buttons here are written `<Link><Button>...</Button></Link>`, see components/nav-bar.jsx"). It judges only added or changed lines and ignores patterns already in that file's base version. Blocking rules: `UI-01` a colour, type, radius or shadow class the project neither uses nor defines; `UI-02` an arbitrary value such as `text-[#123]` where the project avoids them; `UI-03` a literal colour or inline style where the project uses none; `UI-04` a new page not wrapped in the shell nearly every page uses (or a page that lost it); `UI-05` a raw `<button>`, `<img>` or `<a href>` where the project uses a component; `UI-06` a new dependency or stylesheet the design did not ask for; `UI-07` a new component that duplicates an existing one; `UI-08` a component the design says to build with that no changed file imports. Advisory only: `UI-09` off-vocabulary spacing and layout classes and formatting habits, `UI-10` an element styled unlike any recipe of its kind. |
| `classes.py` | Reads utility classes (for example Tailwind's) out of UI source and sorts them into kinds. |
| `jsx.py` | A small forgiving JSX reader (not a parser): elements, classes, nesting, a page's shell, respecting strings and braces. |
| `tokens.py` | Which theme entry a class draws on (`bg-primary-6` -> `colors.primary-6`) and whether the project defines it. |
| `vocab.py` | Builds the project's measured look as one JSON document from the profile's style facts and the design's `ui_consistency` section. |
| `changes.py` | What a change touched, read from `git`: files, added lines, before and after text. |
| `cli.py` | `python .git/ai-factory/ui_check.py`: the engineer's self-check; prints each violation with its fix and exits 1 when any blocks. |
| `orchestrator/ui_check/service.py` | The host side: loads the pinned profile and the design, builds the vocabulary (with `objected_components`: the design's components a review objected to, for which UI-08 only advises), runs the check and records it as the `ui-consistency` host check in the CI result. |

### 14.4 The visual check

For a repository whose check list has a `preview:` section, `orchestrator/ui_check/preview.py` [688]
looks at the *result*: it renders the pages the change touched (and pages that import a changed
component) at the configured viewports in the **preview image**, screenshots them, compares them with
reference pages and, when `vision: true`, asks a vision model (`agents/visual_review`) whether the same
kind of element looks different. When the request came with mockups, a second call compares the changed
screens with them (`VIS-11`, advisory only; section 10.4). Installation of dependencies uses the preview proxy (registry only);
the render step runs with no network (or the proxy, for an app that fetches data while rendering). The
deterministic findings are `VIS-01` (a changed page does not render although it did at the base commit, or, for a new page, although its reference page does; blocking. `_render_before` renders the failed pages again from the base commit, and a page that failed there too is `not verified`), `VIS-02` (console errors only the changed page has), `VIS-03` (horizontal overflow on mobile only the changed page has, blocking) and `VIS-04` (colours that are neither in the palette nor on the reference page); the vision model adds `VIS-10` (blocking where a person would see at a glance that the page does not belong). It **never blocks because of
infrastructure**: an install failure, an app that cannot render or a crash is recorded as *skipped*.

| File | What it does |
|---|---|
| `agents/visual_review/agent.py` | One vision-model call: screenshot pairs in, `VisualReview` out; one correction retry on an invalid answer. |
| `agents/visual_review/describe.py` | The "what changed" description per page. |
| `sandbox/preview/capture.py`, `compare.py` | The scripts that run inside the preview image (section 13.5). |
| `schemas/visual_review.py`, `visual_description.py`; `prompts/visual_review/v1.py`, `visual_describe/v1.py` | The contracts and prompts. |

---

## 15. Part 8 - The Reviewer agent

### 15.1 What happens

With a passed CI gate the workflow is in `REVIEW_RUNNING`. The Reviewer judges the change **against the
requirements**, not against the engineer's reasoning (it never sees the engineer's logs). It complements
the deterministic checks and can never override them.

1. **Refuse unless CI passed** (`orchestrator/review/service.py`): the gate is recomputed from stored
   artefacts. A review without a passed gate is refused and audited (fail closed).
2. **Independence check.** The reviewer must not be the same model as the engineer. Policy
   `reviewer_independence`: `require_different` (default; refuse if the model is the same *or the
   engineering model is unknown*), `prefer_different` (review, warn, record the violation) or
   `allow_same`. The engineering model is read from the engineering run's own execution record, not
   from today's configuration, and the check is repeated against the model that actually answered.
3. **Assemble the context** (`assembler.py`): the original problem (id, version, short summary), the
   story and acceptance criteria, the design, the CI result summary, the **diff** read from the pushed
   branch by an injected `DiffSource`, the changed files' full text, the style guide and reference
   files, the deterministic UI findings already made, the files attached to the request (section
   10.4), and from iteration 2 the blocking issues of the previous review.
4. **Call the model, validate, persist.** The output is parsed and checked (`validator.py`), stored as a
   `REVIEW_REPORT`, and the decision routes the workflow:

| Decision | Next state |
|---|---|
| `passed` | `REVIEW_PASSED` (then the Draft MR) |
| `changes_required` | `CHANGES_REQUIRED` (the engineer gets structured findings) |
| `failed` | `HUMAN_INTERVENTION_REQUIRED` (report stored, a person decides) |

The review report (`review/2`) has a decision, a verdict per acceptance criterion (`met`, `not_met`,
`not_verifiable`) with evidence, issues by category (functional, test gap, design deviation, security,
maintainability) with severity, and flags for blocking items.

Failure routing in `step.py` is explicit: a rate limit, timeout or API error is retried per the retry
policy and, when exhausted, the workflow *stays* in `REVIEW_RUNNING` (outcome `stalled`; calling the step
again resumes); invalid output, a guardrail violation, a CI-gate-not-passed refusal or an independence
violation fail the workflow (and are never retried).

### 15.2 The files

| File | What it does |
|---|---|
| `agents/reviewer/agent.py` | `ReviewerAgent`: a pure reasoning step over a `ReviewContext`; builds the prompt, calls the provider, returns raw text. Touches no database, repository or GitLab. |
| `agents/reviewer/context.py` [446] | `build_review_context`: a small, deterministic, database-free value object holding exactly what the review needs. |
| `agents/reviewer/render.py` [278] | Renders the context as the user message with fixed headings (1 original problem, 2 story and criteria, 3 design, 4 CI results, 5 change under review, then optional ones). |
| `agents/reviewer/validator.py` [407] | Output checks that do not depend on the model behaving. `parse_review_output` accepts JSON only (a Markdown fence added by mistake is tolerated). `check_review_guardrails` enforces decision rules: `passed` with a blocking issue is a contradiction; `passed` when CI does not show a pass is never accepted (CI is authoritative); `passed` with an unmet criterion, blocking test gap or blocking security concern is a contradiction; `changes_required` and `failed` must give the engineer something to act on. `check_review_consistency` checks the review against its own context (every acceptance criterion covered exactly once, and so on). A violation counts as invalid output and is retried with the violations as feedback; nothing is silently fixed. |
| `agents/reviewer/__init__.py` | Public interface. |
| `prompts/reviewer/v1..v12` | See section 12.3. `v11` is current and `v12` is `v11` plus the attachment rules. `v11` separates missing tests from defects and adds a list of faults that only show when the page or app runs. |
| `orchestrator/review/service.py` [807] | `ReviewService`: refuse unless CI passed, review, apply guardrails, persist, audit. One review per engineering run. |
| `orchestrator/review/step.py` [505] | `ReviewStepService`: the `REVIEW_RUNNING` step; routes the workflow and audits every decision, including the failure routing above. |
| `orchestrator/review/assembler.py` [380] | Assembles the context for one iteration from what is stored plus the diff. Reads the engineering run only for identity, never content. |
| `orchestrator/review/diff.py` | The `DiffSource` interface: the reviewer has no repository access; the orchestration layer fetches the diff through whatever implements this. |
| `orchestrator/review/gitlab_diff.py` | The GitLab-backed `DiffSource`: reads the diff from the pushed branch via the GitLab integration. |
| `orchestrator/review/independence.py` | The independence rules and record (research question RQ4: does review by a different model catch more than review by the same one?). Every review records both model identities so this can be measured later. |
| `orchestrator/review/exceptions.py` | Errors, each carrying a failure category. |
| `schemas/review.py`, `review_export.py`, `review.schema.json`, `review.v1.schema.json` | The contracts. |
| `validation_engine/review.py` | The CI summary shown to the reviewer. |

---

## 16. Part 9 - The correction loop, escalation and resume

### 16.1 The loop

CI-correctable failures and "changes required" reviews both send the workflow to `CHANGES_REQUIRED`.
From there `EngineeringStepService` picks iteration N+1, builds a correction task that includes the
latest review's blocking items (and CI feedback lines) and the branch diff so far, and runs engineering
again **on the same feature branch**, which must still sit exactly at the previous pushed commit
(anything else is a `GIT_CONFLICT`). Each correction is its own `ENGINEERING_RUN` artefact whose parents
include the review that asked for it.

The loop is **bounded by the state machine**, not by the engineering code: `CHANGES_REQUIRED ->
ENGINEERING_RUNNING` is refused when `iteration_count >= max_engineering_iterations +
granted_iterations`. With the shipped policy `max_engineering_iterations: 5` means the first run plus four
corrections. A hard cap of 5 is in code.

### 16.2 Escalation

When the limit is reached, or the Reviewer decides `failed`, the factory hands the workflow to a person.

| File | What it does |
|---|---|
| `orchestrator/escalation/service.py` | `EscalationService`: builds the deterministic report, stores it as the next version of the workflow's `ESCALATION_REPORT` lineage (parents: the latest review and engineering run), moves the state through the state machine, and audits `LOOP_LIMIT_REACHED` and `ESCALATION_ENTERED`. With policy `on_exhaustion: failed` the workflow goes to `FAILED` instead, report still stored. The reviewer's own request always goes to a human. |
| `orchestrator/escalation/report.py` | Builds the report from stored data only, with no model call: every value is copied from a structured field of a stored artefact. |
| `schemas/escalation_report.py` | The contract: what a human needs to decide. |
| `orchestrator/workflows/intervention.py` | The three resolutions: grant more iterations (at most `max_granted_iterations` per decision), mark failed, cancel. The resolution is recorded as an `INTERVENTION_RESOLUTION` approval; the state machine requires one that belongs to this workflow, names a person, matches the target state and has not been used before. |
| `cli/gates.py` | The escalation gate where the person chooses. |

### 16.3 Failure and resume

Any engineering failure ends in `handle_failure`, which records a classified failure and either leaves a
resumable state or fails the workflow. The person can open `/failure <id>` for the full report (expected,
found, steps, traceback, next steps) and `/resume <id>` to continue.

| Concept | Where it lives |
|---|---|
| The failure taxonomy and recommended action | `agents/engineer/failures.py` |
| Retries inside a run (global cap 6) | `agents/engineer/retry.py` and `policies/retry_policy.yaml` |
| Whether a failed run may be resumed, and restoring the state | `orchestrator/engineer/resume.py` (`check_resumable`, `prepare_resume`, `resume_engineering`) |
| Detecting a crashed run (state `ENGINEERING_RUNNING` with no result) | `detect_stale_run` |
| Raising the resume limit for one workflow | `grant_resumes` (who and why are audited; never beyond the hard cap of 10) |
| Restoring `FAILED` to a resumable state | the state machine's audited `restore_from_failed`, taking the target from the latest valid checkpoint |

A resume **never reuses the failed attempt's workspace**, never calls the PM or Design agent again and
never regenerates the story or design; the new run is stored as the next version of the failed run's
artefact.

---

## 17. Part 10 - The Draft merge request and traceability

### 17.1 What happens

With the review passed (`REVIEW_PASSED`), `DraftMergeRequestService` checks a **pre-creation gate**,
chooses the target, creates (or adopts) the Draft merge request, stores a `MERGE_REQUEST` artefact and
moves the workflow through `DRAFT_MR_CREATED` to `AWAITING_HUMAN_REVIEW`. That is the end of the
factory's job: a person reviews the Draft MR in GitLab and decides.

The gate (every condition must hold, each failure is categorised): the workflow is in `REVIEW_PASSED`;
the latest CI result shows every required check passed (recomputed, so an AI review can never stand in
for a failed check); the latest review is `passed` *and is a review of the current engineering run*; the
branch name is `ai-factory/<story-id>-<slug>`, exists on the remote, still points at the reviewed commit
and has at least one commit the target lacks. The target is the repository's base branch and must be on
the policy's allowed targets list.

The step is **idempotent**: a workflow that already has a MERGE_REQUEST artefact gets that one back; an
open Draft MR for the source branch that GitLab already has (a crash between creating and recording it)
is adopted instead of creating a second.

### 17.2 The files - `orchestrator/merge_request/`

| File | What it does |
|---|---|
| `service.py` [818] | `DraftMergeRequestService`: the flow above; failures keep the state and are categorised (only transient categories such as rate limit, timeout or network are retryable). |
| `gate.py` | The pre-creation gate as pure rules over plain facts, each returning *every* reason the workflow is not ready. |
| `inputs.py` | Gathers what the description is built from, from stored artefacts only: story, design, current engineering run, its CI result, its review. |
| `description.py` [688] | `build_mr_title` and `build_mr_description`: pure functions of plain data. The same data always gives the same text (no database, GitLab, clock or model). Sections include the story and criteria, the design, the CI results, the review, the files changed, the screenshots, and a **Traceability** section. |
| `documents.py` | The full review report as Markdown for the description (the design is rendered by `orchestrator/design/markdown.py`). |
| `guard.py` | States, and tests, that the factory never merges, approves or un-drafts a merge request: the GitLab client has no such method, the policy denies the actions whatever the YAML says. |
| `exceptions.py` | Categorised errors (`MrFailureCategory`). |
| `schemas/merge_request.py` | The contract for the stored artefact. |

### 17.3 Traceability - `orchestrator/traceability/` and `api/routes/traceability.py`

**The question it answers.** "Why was this code written?" (go up from the merge request or commit to the
research) and "What came out of this research?" (go down to the merge request). Every artefact stores
`parent_ids`; the chain is Research -> Opportunity -> User story -> Design -> Engineering task / run ->
CI result -> Review -> Merge request.

| File | What it does |
|---|---|
| `graph.py` [464] | An in-memory graph of one workflow's artefacts and the walks over it. Because `parent_ids` names parent *lineages* and a lineage has versions, every edge is resolved to exactly one version (first the version the child's content says it was built on; otherwise the newest version that existed when the child was written; otherwise the newest). A missing parent is reported, never an exception, and the walks cannot loop on a cycle. |
| `models.py` | The plain data (a `TraceNode` is one version of one artefact reduced to what tracing needs: identity, producer, timestamp, parents, pins). |
| `service.py` | The only part that touches the database: loads one workflow's artefacts with a single query (the content of log artefacts is left out). |
| `validator.py` | Flags any artefact whose parent links are missing or wrong, for every stored version. |
| `references.py` | The identifiers a human reads off a chain, shared by the API and the MR description. |
| `orchestrator/merge_request/inputs.py` (`build_status`) | When no production build passed for the final commit, the description's summary table says "Build: Not verified" with the reason. |
| `api/routes/traceability.py`, `api/schemas/traceability.py` | Three read-only endpoints: look up by merge request or commit, trace a workflow, trace from one artefact. The response schemas have no field for content, only ids, versions, types, producers, timestamps and a few small facts. |
| `cli/screens/trace.py` | `/trace <id>`. |

---

### 17.8 After the MR is open: sync, review comments, revision rounds

`AWAITING_HUMAN_REVIEW` is no longer a dead end. Files: `orchestrator/merge_request/lifecycle.py`
(the read-only sync), `orchestrator/workflows/mr_revision.py` (a revision round),
`cli/mr_cmd.py` + `cli/screens/mr_review.py` (`factory mr sync|show|address`, the hub screen),
`api/routes/workflows.py` (`sync-mr`, `mr-threads`, `address-mr-comments`), tables `mr_sync_state`
and `mr_feedback_threads`, migration `f7d2b9e4a613`.

* **Sync** (`MrLifecycleService.sync`, row-locked with `FOR UPDATE SKIP LOCKED`): reads the MR
  state, the review discussions, the branch head and the project pipeline. Notes by the factory's
  own accounts, by people below Developer access (30) and system notes are ignored; only
  *resolvable* threads started by an allowed person are stored (scrubbed, capped at 2000 chars).
  A merged MR moves the workflow to `MR_MERGED` and a closed one to `MR_CLOSED`, with an
  `MR_OUTCOME_RECORDED` audit event and a `HUMAN_FEEDBACK` verdict written by `gitlab-sync`
  (`merged`, `merged_with_fixes` when the head differs from the factory's last commit, `rejected`).
* **Which repository:** every path reads the workflow's own repository (`workflow_settings` in
  `gitlab_factory.py`: its saved connection and tokens, else `.env`; no fallback between them). The
  sync also refuses a merge request whose URL or source branch is not the recorded one. A server
  process without an OS keyring cannot read saved connections' tokens, so the timer and webhook then
  only cover `.env` workflows and store the reason for the others.
* **Revision round** (`request_mr_revision`): a person (never a bot identity) turns the open threads
  into one `MR_REVIEW_FEEDBACK` artefact, an `MR_REVISION_REQUEST` approval, a fresh engineering
  budget (`granted_iterations`) and the move `AWAITING_HUMAN_REVIEW -> CHANGES_REQUIRED`. The state
  machine accepts that move only with the unused approval. Limit: `MR_REVISION_MAX_ROUNDS` (3).
  The engineer gets the comments as fenced data (`prompts/engineer/v12.py`), the normal
  engineering -> CI -> review loop runs on the same branch, and `DraftMergeRequestService` records
  a new `MERGE_REQUEST` version (`revision_round`) and replies on each thread with the commit. It
  never resolves a thread.
* **Commits by people:** commits that fast-forward the factory's last commit are listed as pending;
  building on them needs `adopt_commits` (an `MR_COMMIT_ADOPTION` approval and an
  `MR_EXTERNAL_COMMIT_ADOPTED` audit event naming the exact head, read by the engineering preflight).
  A rewritten branch is never adopted.
* **Timer and webhook:** `orchestrator/merge_request/poller.py` runs the same sync every
  `MR_SYNC_INTERVAL_SECONDS` inside the API server (0 = off, minimum 60). `POST /webhooks/gitlab`
  (`api/routes/webhooks.py`) accepts merge request, note and push events with the shared secret
  `GITLAB_WEBHOOK_SECRET` in `X-Gitlab-Token` (empty secret = every request refused); it only
  triggers a sync of the matching MR. Keep the timer on as a fallback.
* **Metrics:** `factory audit` reports merged-as-delivered, merged-after-fixes and closed MRs, the
  clean merge rate, the human fix-up rate and revision rounds per MR (`quality_metrics.py`).
* **Not done:** the `factory:revise` label trigger (GitLab does not say who applied a label), the
  reviewer checking that the comments were handled, an MR description update (the MR text keeps its
  first-run content), `needs_human` marking per thread, any live run against real GitLab.
  A `/factory revise` note is remembered (`pending_revise`) but only a person starts the round.

## 18. Part 11 - Costs, local copies, the review viewer and screenshots

These features sit around the pipeline: they do not decide anything, they make it observable and let a
person look at the result on their own machine.

### 18.1 Costs - `orchestrator/costs/`

Every agent run writes an `AgentExecution` row (tokens, the cost the provider *reported*, duration). The
cost summaries only read those rows.

| File | What it does |
|---|---|
| `summary.py` [344] | The cost of one workflow: run by run, per agent, up to the stage reached. Available even for a workflow that failed halfway. A figure is what the provider reported, never a guess; a total that includes a run with no reported cost is shown as a lower bound. |
| `usage.py` | Spend over time: this month and all time, across all workflows, from the `agent_executions` table and nothing else. |
| `cli/screens/cost.py`, `cli/ui/summary.py`, `cli/format.py` | The `/cost` screen and the end-of-workflow summary. |

### 18.2 Local copies - `orchestrator/local_copies/`

**The idea.** The factory works in disposable temporary clones. A *local copy* is a **persistent clone of
a repository's base branch** kept in a folder inside the factory folder, so the person can open the project
in their editor, run it, and see exactly what a workflow changed. The factory only ever *fetches into* a
local copy with the read token and checks out detached commits; it never pushes from it and never edits
the working tree outside a workflow it is driving.

Safety shapes the design: the copy root must be ignored by the factory's own git repository and not be
inside something unsafe (`config.py` checks); a copy is protected by an operating-system file lock while a
CLI process works in it (`lock.py`); deletion happens only in one place (`layout.py`); a copy whose app
left something the factory will not touch is marked `QUARANTINED` and git operations on it are refused.

| File | What it does |
|---|---|
| `service.py` [1122] | `LocalCopyService`: everything a copy does with no terminal code. `prepare` and `sync_iteration` run inside a workflow and **never raise** (a failure is an outcome with a one-line reason; the workflow carries on exactly as if there were no copy). Also update, versions, discard, delete. |
| `config.py` | Where copies live and the checks that say whether the place is safe. |
| `layout.py` | The folder layout (`<root>/<project>--<branch>-<hash8>/` with `repo/`, `versions/`, `.private/`, `.lock`) and the only code that deletes inside one. |
| `lock.py` | The exclusive non-blocking OS file lock: "a CLI is working in this copy right now". |
| `models.py` | Plain data and typed errors (not ORM objects, because the CLI keeps them across screens). |
| `app_session.py` [562] | The **running app** of a copy: the project's dev server in the sandbox, opened in a browser. Two containers: the app on an internal network with no route out, and the fixed *gateway* that forwards one port to `127.0.0.1`. |
| `diffs.py` | Where the viewer gets a file list and a file's diff: the local copy if it has it, otherwise GitLab. |
| `readmodel.py` | Everything the viewer shows about a workflow, read from what is already stored. |
| `viewer_backend.py` | Implements the viewer's `ViewerBackend` by joining the read model, diffs and side-by-side rows. |
| `shots/service.py` [779] | `ShotService`: before/after screenshots of the pages one iteration changed. Runs in the background worker; never raises; never touches CI. |
| `shots/targets.py`, `models.py`, `store.py`, `describe.py` | Which pages to screenshot; the validated manifest of an iteration's screenshots (the PNGs and numbers come out of a sandbox run over untrusted pages, so the host re-validates them); reading back and tidying the cache; the optional "what changed" text from a vision model. |
| `database/models/local_copy.py`, migrations 15 and 16 | The tables. |
| `cli/screens/local_copies.py` [505], `cli/local_copy_*.py`, `cli/app_sessions.py`, `cli/shots.py` | The screens, background tracker, worker and app-session controls. |
| `local_copies/` (top-level folder, git-ignored) | The actual clones: one folder per copy with `repo/` and `versions/` (see section 22). |

### 18.3 The review viewer - `factory_common/review_viewer/`

A **local, read-only web page** that shows a workflow's changes side by side, with the story, each
iteration, CI result, review and Draft MR. It has no dependency on the rest of the factory; the server
asks a `ViewerBackend` for JSON-ready data.

**Theory - why the viewer is built defensively.** It displays content that came from a repository and a model, so it assumes that content is hostile. It binds `127.0.0.1` on a port the OS chooses and refuses to start rather than fall back. Every request needs a per-process token (set once as a cookie from the URL the CLI prints, compared in constant time). The `Host` header must be `127.0.0.1:<port>` or `localhost:<port>` (this blocks DNS rebinding) and an `Origin` header, when present, must be the viewer itself. Only `GET` and `HEAD` exist, so no page can change anything. Every response carries a strict Content-Security-Policy, `nosniff`, `no-referrer` and `no-store`. Nothing in a request becomes a file path: static files are a fixed allow-list read at start-up, ids are parsed as UUIDs, and a diff path is only compared with the changed-file list. Errors are a short JSON message, never a traceback, and request logging leaves out the query (which holds the token). The browser never parses a diff or HTML: the server computes side-by-side rows as data and the page draws them with `textContent`.

| File | What it does |
|---|---|
| `server.py` [449] | The HTTP server: loopback only, token protected, read only. |
| `backend.py` | The `ViewerBackend` interface: a few read-only calls returning JSON-ready data; `NotFound` and `BadRequest` are how a backend says "no such thing". |
| `sidebyside.py` | One file's unified diff turned into side-by-side rows `{kind, old_no, new_no, ...}` computed on the server. |
| `static/index.html`, `viewer.js`, `viewer.css` | The page, its script (builds the DOM with `textContent`) and its styles. |

---

## 19. Part 12 - Supporting code: LLM layer, GitLab layer, shared utilities

### 19.1 `integrations/llm/` - one interface over language models

**Theory - the adapter pattern.** Agents call `LLMProvider.complete(...)` (or `.stream(...)`) and never
a vendor library. A concrete adapter translates that to one provider's API and translates the provider's
answers and errors back into the project's own types. Replacing a provider is a new adapter file; no agent
changes.

| File | What it does |
|---|---|
| `provider.py` | The `LLMProvider` abstract interface: `complete`, `stream`, `supports_structured_output`. |
| `types.py` | Provider-agnostic request and response types (messages, usage, cost), including image parts for the vision model. |
| `openrouter.py` [291] | `OpenRouterAdapter`: OpenRouter's OpenAI-compatible `POST /chat/completions`. Reports tokens and cost, falls back through a configured list of alternative models on rate limiting or an empty answer, and records the model that actually answered. |
| `streaming.py` | Reads the Server-Sent-Events stream (`data: {json}` lines, `data: [DONE]`, comment lines) so the CLI can show text as it is written. |
| `factory.py` | `build_llm_provider`: the only place that reads the provider settings and chooses an adapter. |
| `exceptions.py` | The normalised error set (authentication, rate limit with retry-after, timeout, server error, empty completion, invalid request, ...). |

### 19.2 `integrations/gitlab/` - the only code that talks to GitLab

**Theory - one choke point per outside system.** All `git` commands go through `git_runner.py`, all GitLab
API calls through `api_client.py`, and the public face of both is `GitLabService`. Tokens exist only in
those files; agents and the sandbox receive a workspace path and typed results.

| File | What it does |
|---|---|
| `service.py` [1480] | `GitLabService`: authenticate and verify a repository, read metadata, clone, check out the base branch, create the feature branch, refresh a local copy, report working-tree changes, fetch a run's commit, reset the tree, list changed files and diffs between commits, commit changes, push a branch, read commit history and remote SHAs, check token scopes, compare a branch with its target, find open MRs for a branch, and **create a Draft merge request**. Deliberately absent: merge, approve, un-draft, delete a branch or project, change protected branches or CI variables, force-push. Every method raises only `GitLabIntegrationError` subclasses. |
| `git_runner.py` [451] | The single choke point for every `git` call: argument lists only, mandatory timeout, minimal explicit environment, credentials only via an askpass helper, hooks disabled. |
| `api_client.py` [557] | A thin retrying, error-translating wrapper over `python-gitlab`, one instance per credential (read / write / MR). It has no merge or approve method. |
| `branch_policy.py` | Builds and validates the branch name and guards protected branches (rules live in the policy). |
| `workspace.py` | Isolated, confined temporary workspaces for clones. |
| `config.py` | `GitLabSettings`: URL, target project, base branch, the three tokens, bot identity, workspace root, diff and clone limits. |
| `models.py` | Typed results; none can carry a credential. |
| `errors.py` | Typed errors and failure categories; messages are redacted when constructed. |
| `audit.py`, `redaction.py` | Re-exports of the shared audit and redaction types so older imports keep working. |

### 19.2a `integrations/clickup/` - optional backlog sync

Off unless `CLICKUP_API_TOKEN` and `CLICKUP_ROOT_FOLDER_ID` are set and `CLICKUP_ENABLED` is not
false. One ClickUp list per repository and one task per workflow, inside one root folder. Setup:
`docs/CLICKUP_SETUP.md`. Commands: `factory clickup check` and `factory clickup sync`.

| File | What it does |
|---|---|
| `config.py` | Reads the settings; the integration is off unless both values are set. |
| `client.py` | A small ClickUp client that can only touch the factory's own folder; the restriction is enforced here, not left to callers. |
| `render.py` | Turns a workflow (read from the factory database, never from ClickUp) into a task name, status and Markdown description. |
| `service.py` | `ClickUpSync.sync`: idempotent, brings ClickUp to match the database. |
| `hooks.py` | Calls the sync after the database commits a workflow change, so every path (CLI, API, engineering, resume) is covered by one hook. |

### 19.3 `factory_common/` - neutral shared utilities

Placed outside `integrations/` and `sandbox/` so the policy engine can use them without importing either.

| File | What it does |
|---|---|
| `audit.py` | The audit event model and sink protocol shared by every component; `LoggingAuditSink` writes structured JSON log lines. |
| `redaction.py` [235] | Secret masking for every output channel: exact registered secret values, plus patterns (`glpat-...` tokens, credentials in URLs, authorization headers, `sk-...` keys). Also the logger. |
| `logging_setup.py` | One log format for the whole system: JSON lines with `ts`, `level`, `logger`, `message`, `workflow_id`, `stage`, `correlation_id`, `exception`. |
| `progress.py` | `ProgressSink`: what a front end can watch while a stage runs. Observation only; it cannot change an outcome. |
| `colour.py` | Colour for script output: green passed, red failed, blue suggestion, yellow warning, dim detail. |
| `paths.py` | Defaults that more than one component needs. |
| `secret_store.py` | The operating-system credential vault wrapper (section 9.1). |
| `ui_check/*` | The UI consistency check core (section 14.3). |
| `review_viewer/*` | The viewer (section 18.3). |

---

## 20. Part 13 - Tools around the product: evals, scripts, devtools

### 20.1 `scripts/` - operational commands

| File | What it does |
|---|---|
| `scripts/preflight.py` | The no-cost readiness check (section 8.3). |
| `scripts/run_e2e.py` [494] | `python -m scripts.run_e2e`: drives one real workflow from a problem statement to a Draft MR. The first half goes through the HTTP API; the delivery half (which the API has no endpoint for) runs through the same code the CLI uses. |
| `scripts/delete_workflows.py` | Permanently deletes workflows and everything stored for them (artefacts, executions, so their cost leaves the totals). Irreversible; for clearing a development database. |

### 20.2 `evals/` - checking that prompts keep behaving

**Theory - evals.** A prompt change can silently break behaviour. An *eval* replays fixed cases through a
model and checks properties that a regression would break (the output parses, validates against the
schema, includes no invented id). These are structural checks, not "is the answer good".

| File | What it does |
|---|---|
| `evals/pm/cases.py`, `evals/pm/run.py` | PM Agent evaluation cases and a runner (`python -m evals.pm.run`). |
| `evals/agreement/run.py` | Replays workflow `f36cadcc` ("delete a planned session", which took three engineering rounds) to test whether the Design and Reviewer agents now agree with the repository. |
| `evals/datasets/reading_schedule_story/*.json` | A hand-written approved story, design and target-repository entry for a first engineering run. |
| `evals/datasets/delete_session_agreement/*.json` | The captured inputs of that workflow: story, design, project context, round-1 patches. |
| `evals/datasets/readtrack/s01_reschedule/*.json` | A second scenario for the ReadTrack demo app. |
| `evals/fixtures/reading_schedule/` | A tiny demo app (a reading-schedule tracker with tests) used as the offline target repository for local runs. |

### 20.3 `devtools/demo_workflow/` - development only

Nothing in the product imports `devtools`; it is not packaged. It provides `factory demo ...`: run one
workflow through the whole pipeline once (each agent's output is saved as version 1), then **re-run one
agent alone** "as if in the flow" after changing its prompt, validator or schema, and compare with the
last saved output. Every single-agent re-run happens inside a database transaction that is always rolled
back, so the demo workflow is never moved.

| File | What it does |
|---|---|
| `commands.py` | `factory demo init` (run the whole workflow once; outputs saved as version 1), `status`, `run <agent>`, `show <agent> [version]`, `versions <agent>`, `reset` (forget saved outputs; the database workflow is left alone). |
| `runner.py` | The full run once and one agent at a time. |
| `rewind.py` | Lays the saved upstream outputs over the demo workflow inside a transaction that is rolled back. |
| `capture.py`, `store.py` | Reading an agent's output and cost back out of the database; saving one JSON file per agent version on disk. |
| `render.py` | Shows a saved output, what it was made from and how it differs from the last. |
| `statement.py` | The demo problem statement (chosen for a visible UI change in a Next.js reading site so the Design agent has real components and tokens). |

---

### 20.4 `automation/` - running a backlog without a person

Off by default. It reuses the normal workflow code and only replaces who answers the questions.

| File | What it does |
|---|---|
| `automation/switch.py` | The on/off switch, the limits and the list of enabled repositories. Only a person can switch it on. |
| `automation/service.py` | The loop behind `factory automation serve`: take a task, drive its workflow, open the Draft MR, go on. |
| `automation/intake.py` | Reads ready tasks from the ClickUp backlog list and writes back status and comments. |
| `automation/decider.py` | Answers every question a workflow stops for and records each answer in the audit trail. |
| `automation/authority.py` | Checks that an automatic decision is allowed for this workflow and session, and for whom it is taken. |
| `automation/limits.py`, `report.py` | Budgets and ceilings; the numbers shown in the menu, which also decide whether a new task may start. |
| `automation/setup.py` | Enables one repository or all of them and links their backlog lists. |
| `cli/automation_cmd.py`, `cli/screens/automation.py` | The `factory automation` command and the menu screen. |

Tests: `tests/automation/`. Operator guide: `docs/server/AUTOMATION.md`.

## 21. Part 14 - The tests

`tests/` holds 352 Python files, most of them test modules, beside the code. The suite is large
because the project's promise is *safety*: many tests exist to prove that something **cannot** happen.

**Theory - pytest.** pytest finds functions named `test_*` in files named `test_*.py`, runs them, and
reports failures. A **fixture** (a function marked `@pytest.fixture`) builds a reusable ingredient such as
a database session or a fake model, and a test receives it by naming it as a parameter. `conftest.py`
files hold fixtures shared by a folder. **Markers** (declared in `pyproject.toml`) label tests that need
something special: `docker` (a real Docker daemon and the sandbox image), `integration` (a real GitLab or
OpenCode), `e2e` (end to end), `live_llm` (calls a real model and costs money), `opencode`,
`docker_proxy`. Unmarked tests run anywhere with no network and no cost.

**Theory - test doubles.** The layering of the code (section 4) is what makes the suite practical: an
agent can be tested with a `FakeLLMProvider`, the engineering run with a `FakeCodingHarness`, the
reviewer with a `FakeDiffSource` (all in `tests/fakes/` and `agents/engineer/testing.py`). The database
tests run each case inside a transaction that is rolled back, so they leave nothing behind.

| Folder | What it proves |
|---|---|
| `tests/conftest.py`, `policy_support.py`, `fixtures/policies/` | Shared fixtures: a `PolicyEngine` built from the valid fixture policies and a recording audit sink; an auto-applied fixture that turns repository profiling **off** so no test can profile a real repository from your `.env`. |
| `tests/fakes/` | `llm_provider.py` (a scripted model) and `diff_source.py` (a scripted diff). |
| `tests/test_*.py` (33 files at the root) | The foundation: state machine and transition table, artefact service, schemas, validation, the PM and Design agents and their services, readiness, the OpenRouter adapter and streaming, the factory for providers, logging, config check, health and workflow API, graph orchestration, redaction performance and exception hygiene. |
| `tests/agents/` | The engineer's context builder, feedback selection, rendering, repo loader, failure taxonomy, retry, harness factory and report; **`test_architecture.py` enforces that only the factory module may import the OpenCode adapter**; style guide delivery. |
| `tests/cli/` (26 files) | The screens run against a scripted prompter: navigation, menus and commands, flows, the design gate, delivery, resume refusal, stack gate, identity, `.env` editing, database-down start, tracker and watcher, local-copy and viewer wiring, and **`no_auto_approval`** (no path records a human decision without a prompt) and **`credential_leaks`**. |
| `tests/engineering/` (18) | The engineering run end to end with fakes: failure handler and scenarios, baseline failure messages, big files, resume budget and resume API, Dart setup, protection audit, the CI side-effect analysis, and `run_real` (real Docker, skipped otherwise). |
| `tests/escalation/` | The loop limit, only humans may resolve, the transition guards, the resolve API and the migration. |
| `tests/failure_paths/` | One file per family of failure: invalid input, invalid state transition, LLM failures, engineering failures, CI and review failures, merge-request failures, cross-cutting, and `test_real_checks`. |
| `tests/integrations/` | `gitlab/unit` (API client, branch policy, git runner, **no dangerous methods exist**, redaction, workspace, local-copy operations) and `gitlab/integration` (live GitLab); `opencode/` (events, harness, environment, permissions, changes, redaction). |
| `tests/local_copies/` (12) | The service, layout and lock, quarantine, diffs, app session (with and without Docker), screenshot targets, store and service. |
| `tests/merge_request/` | Gate, guard, description, service, transitions. |
| `tests/policy/` | Commands, change paths, invariants, loader, engine, MR target. |
| `tests/recovery/` | Crash recovery per stage (engineering, delivery, MR) and resume states. |
| `tests/repo_connections/`, `repo_profile/` | The secret store and connection service; the profile steps: facts, code map, design system, style facts, Dart, onboarding, PM integration. |
| `tests/review/`, `review_loop/`, `review_viewer/` | The Reviewer (agent, context, correction, independence, schema, validator, service); the whole correction loop with the graph and GitLab diff/workspace; the viewer server, read model, side-by-side rows and static page. |
| `tests/sandbox/` | `unit` (policy and builder, runner, mounts not shared, validation, preview session, session check, integrity / reaper) and `integration` (real containers: containment, the agent image) plus `preview` tests (compare, gateway, image). |
| `tests/security/` (13) | The five hard restrictions as tests: **no push to protected branches, no MR approval, no MR merge, no production deployment, no production credentials**; secret hygiene; a code tripwire; the live backstops; and the reviewer's untrusted-input, secrets and dependency tests. |
| `tests/agents/stack/`, `tests/stacks/` | Stack detection (agents/stack), the registry, coverage planning, rendering and validation of generated files, drafting, proposals, verification. |
| `tests/traceability/`, `ui_check/`, `validation_configs/`, `validation_engine/` | The chain and its validator; the UI rules and preview; config drafts; the check runner, the CI gate, the CI result, recording, the CI step and pipeline (some on real Docker). |
| `tests/e2e/` | End to end against a disposable demo repository and real Docker (`E2E_STRICT=1` fails instead of skipping): happy path, negative, concurrency, seams, secret isolation. |
| `tests/scripts/`, `costs/`, `devtools/`, `preview_inputs/` | The scripts, the cost summaries, the demo workflow, and an empty folder left from a feature that was removed. |

---

## 22. Part 15 - Generated and local-only folders

These are not source code; you can recognise them by what produces them.

| Folder | What it is |
|---|---|
| `local_copies/` | The persistent clones (section 18.2): one folder per repository and branch, each with `repo/` (a working clone) and `versions/` (what each workflow left). Git-ignored. Contains *other people's code*, which is why `pytest` and `ruff` are told to skip it. Manage it through the `factory` CLI, not by hand: the database records point into it. |
| `reports/` | Evidence written by scripts and runs: `bot-access-check/` (JSON plans and results of the bot access check), `e2e/` (logs and JSON of end-to-end and full-suite runs), `visual/` (screenshots from visual checks). Git-ignored except `.gitkeep`. Safe to delete. |
| `ci-baselines/` | Cache of baseline check results per repository, base commit and check (`validation_engine/baseline.py`). Git-ignored. Safe to delete; the next run re-checks the base. |
| `.venv/`, `.venv-linux/` | Virtual environments (section 5.2). |
| `.mypy_cache/`, `.pytest_cache/`, `.ruff_cache/`, `__pycache__/` | Tool caches and compiled Python. Disposable. |
| `build/`, `dist/`, `gtaf_product_factory.egg-info/` | Packaging output and install metadata (section 5.2). Disposable. |

---

## 23. Glossary of the theory used in this repository

| Term | Meaning, and where it appears here |
|---|---|
| **Adapter** | A small class that translates between the project's own interface and an outside system (the OpenRouter adapter, the OpenCode harness). Replace the adapter, not the callers. |
| **Alembic migration** | A versioned script that changes the database schema one step; the chain is recorded in `alembic_version`. `database/migrations/versions/`. |
| **Append-only log** | A table that is only ever inserted into. `audit_events`. |
| **Artefact** | One versioned, hashed, parent-linked output of the pipeline (story, design, CI result, review, MR). |
| **Audit trail** | The record of who or what did what and when, used for accountability and for tests. |
| **Checkpoint** | A saved snapshot of a workflow's state used to resume after a failure. |
| **Choke point** | A single module through which all calls of one kind must pass, so rules can be enforced in one place (`docker_cli.py`, `git_runner.py`). |
| **Container / image** | A running isolated process / the read-only template it starts from. |
| **Content hash** | A SHA-256 of canonical JSON, proving a stored artefact was not altered. |
| **Dependency injection** | Passing collaborators in (a database session, a fake model) instead of creating them inside, so tests can substitute them. Used throughout (`GraphDeps`, `EngineeringDeps`, `CliContext`). |
| **Egress proxy** | A server that is the only way out of an isolated network and that allows only listed domains. |
| **Eval** | A fixed set of prompts and structural checks that detect prompt regressions. `evals/`. |
| **Fail closed** | When something is missing or unreadable, refuse (do not guess a default). Policy loading, the CI gate, the pre-creation MR gate. |
| **Fixture (test)** | A reusable test ingredient supplied by pytest. |
| **Gate** | A point that only opens when explicit conditions hold: the product approval, the CI gate, the MR gate. |
| **Guardrail** | A deterministic rule that checks model output regardless of what the model says. |
| **Harness** | The wrapper that runs a coding agent and reports a structured result. |
| **Idempotent** | Safe to run twice with the same effect as once (the CI step, the MR step). |
| **Invariant** | A rule that is hard-coded and cannot be configured away (the five hard restrictions). |
| **JSON Schema** | A JSON document describing allowed shapes of JSON; here generated from Pydantic models. |
| **Lineage / version** | An artefact lineage is the series of versions of one logical document. |
| **LangGraph** | A library for expressing a pipeline as nodes and edges with pause (interrupt) and resume. |
| **Mermaid** | A text format for diagrams used in the documents. |
| **ORM** | Object-relational mapping: Python classes standing for tables (SQLAlchemy). |
| **Pinned** | Fixed to an exact version or snapshot: a profile pinned to a workflow, an image pinned to a tag. |
| **Policy as data** | Rules in YAML read by an engine, with invariants in code. `policies/`. |
| **Pydantic** | A validation library that checks data against typed models. |
| **Savepoint** | A marker inside a database transaction you can roll back to without losing earlier work. |
| **Slot / Day** | The MVP build schedule; labels in docstrings. |
| **State machine** | A fixed set of states and allowed transitions, here 18 states and 42 transitions. |
| **Strict loader** | A YAML reader that refuses anchors, aliases, tags and duplicate keys. |
| **Toolchain / bundle** | Data describing a language's tools / the image that carries a set of toolchains. |
| **Untrusted input** | Anything from a repository, a model or a human comment is data, never instructions. |
| **YAML** | An indentation-based data format with comments; used for policies, configs, compose and stack files. |
