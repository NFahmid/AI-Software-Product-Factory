# AI Software Factory — Architecture and Design

A human-supervised pipeline that turns a written problem statement into a reviewed, traceable **Draft merge request** on GitLab. AI agents do the product, design, coding and review work; deterministic code controls what they may touch; people make every decision that matters.

This document describes the system as it is built. It is written for engineers who will operate, extend or audit it, and for reviewers who want to understand why it is shaped the way it is.

---

## Contents

1. [What the system does](#1-what-the-system-does)
2. [Design principles](#2-design-principles)
3. [System overview](#3-system-overview)
4. [Components](#4-components)
5. [The workflow](#5-the-workflow)
6. [The agents](#6-the-agents)
7. [Repository-aware design context](#7-repository-aware-design-context)
8. [Quality gates and the correction loop](#8-quality-gates-and-the-correction-loop)
9. [Failure handling and recovery](#9-failure-handling-and-recovery)
10. [Data architecture and traceability](#10-data-architecture-and-traceability)
11. [Security architecture](#11-security-architecture)
12. [Interfaces: API and CLI](#12-interfaces-api-and-cli)
13. [Configuration, deployment and operations](#13-configuration-deployment-and-operations)
14. [Technology choices](#14-technology-choices)
15. [Operating assumptions and limits](#15-operating-assumptions-and-limits)
16. [Requirements coverage](#16-requirements-coverage)
17. [Glossary](#17-glossary)

---

## 1. What the system does

You give the factory a problem statement and a target GitLab repository. It then runs a fixed pipeline:

1. A **Product Manager agent** turns the problem into a product opportunity and a user story with acceptance criteria.
2. A **person approves** the product definition (or asks for a revision, or rejects it).
3. A **Design agent** produces a detailed design for the story, checked against the real design system of the target repository.
4. Optionally, a person approves the design.
5. An **Engineering agent** (the OpenCode coding agent, running inside a locked-down Docker sandbox) implements the story on a new branch.
6. **Deterministic checks** run: the project's own install, lint, test and build commands, plus UI-consistency checks.
7. A **Reviewer agent** (a different model from the engineer) reviews the change against the acceptance criteria, the design and the CI results.
8. If checks or review find problems, the work goes **back to the Engineering agent**, up to a fixed limit. When the limit is reached, the workflow stops and asks a person.
9. When everything passes, the factory opens a **Draft merge request**, then stops. A person reviews and merges it in GitLab.

The factory can never merge, approve, un-draft, force-push, delete branches or deploy. Those capabilities do not exist in the code, and the policy engine refuses them even if a configuration file asks for them.

```mermaid
flowchart LR
    P["Problem statement"] --> PM["PM agent"]
    PM --> G1{{"Human: approve product"}}
    G1 -->|revise| PM
    G1 -->|approve| D["Design agent"]
    D --> G2{{"Human: approve design (optional)"}}
    G2 --> E["Engineering agent (sandbox)"]
    E --> CI["Deterministic CI gate"]
    CI -->|blocked, correctable| E
    CI -->|passed| R["Reviewer agent"]
    R -->|changes required| E
    R -->|passed| MR["Draft merge request"]
    MR --> G3{{"Human: review and merge in GitLab"}}
    E -.->|iteration limit| H{{"Human intervention"}}
    R -.->|reviewer says failed| H
    H -.->|grant more iterations| E
```

---

## 2. Design principles

| Principle | What it means in practice |
|---|---|
| **Humans decide, machines propose** | Three kinds of gate need a person: product approval, resolution of an escalation, and the final merge. Only actors of type *human* can decide a gate; the check is in the policy engine and the state machine. The one exception is full automation, which a person must switch on: gates before the merge are then answered automatically and audited (section 12.3). |
| **Agents think, code enforces** | Agents only produce text and files. Every rule that matters (allowed paths, branch names, iteration limits, CI results, who may approve) is enforced by deterministic code that an agent cannot talk its way past. |
| **Fail closed** | A missing policy, an invalid CI result, an unknown action or an unreadable configuration is treated as a refusal, never as a pass. |
| **One writer per truth** | PostgreSQL is the source of truth. The workflow state has exactly one writer (the state machine); artefacts are immutable versions; audit events are append-only by design. |
| **Everything is traceable** | Every artefact links to its parents. A commit or merge request can be traced back through the engineering run, design and story to the original research, and forward again. |
| **Bounded and recoverable** | Loops, retries, resumes and timeouts all have hard limits. A crash at any stage leaves a state from which the work can be resumed or safely abandoned. |
| **Untrusted by default** | Repository content, model output and human comments are treated as data, never as instructions. Agents run without credentials for GitLab and without network access except through an allow-listing proxy. |
| **Replaceable parts** | LLM providers, coding harnesses and prompt versions sit behind small interfaces so they can be swapped without touching the orchestrator. |

---

## 3. System overview

### 3.1 Context

```mermaid
flowchart TB
    subgraph People
        U["Operator / reviewer"]
    end

    subgraph Factory["AI Software Factory"]
        CLI["factory CLI"]
        API["Control API (FastAPI)"]
        ORCH["Orchestrator<br/>LangGraph + state machine + services"]
        AG["Agents<br/>PM, Design, Engineering, Reviewer"]
        POL["Policy engine"]
        VAL["Validation engine"]
        DB[("PostgreSQL")]
    end

    subgraph Isolated["Isolated execution"]
        SB["Docker sandbox<br/>coding agent, checks, previews"]
        PX["Egress proxies<br/>allow-listed domains only"]
    end

    subgraph External
        GL["GitLab"]
        LLM["LLM provider<br/>OpenRouter or OpenAI-compatible"]
    end

    U --> CLI
    U --> API
    CLI --> ORCH
    API --> ORCH
    ORCH --> AG
    ORCH --> VAL
    ORCH --> POL
    ORCH --> DB
    AG --> LLM
    ORCH --> GL
    VAL --> SB
    ORCH --> SB
    SB --> PX
    PX --> LLM
```

### 3.2 Layers

| Layer | Responsibility | Main packages |
|---|---|---|
| **Interfaces** | Accept human commands and show state. No business logic. | `cli/`, `api/` |
| **Orchestration** | Decide what happens next: the graph, the state machine, the stage services, escalation, resume. | `orchestrator/` |
| **Agents** | Turn structured input into structured output through a model. Know nothing about the database, GitLab or Docker. | `agents/`, `prompts/`, `schemas/` |
| **Integrations** | The only code that talks to the outside world: GitLab, the LLM provider, OpenCode. | `integrations/` |
| **Execution** | Run untrusted code in containers and judge the results. | `sandbox/`, `validation_engine/`, `engineering/` |
| **Governance** | Decide what is allowed. | `policy_engine/`, `policies/` |
| **Persistence** | Store everything durably. | `database/` |
| **Shared** | Logging, redaction, secret storage, progress, UI-check core. | `factory_common/` |

---

## 4. Components

Each component has a narrow job and an explicit list of things it must never do. The "never" column is as important as the responsibility.

| Component | Responsibility | Never does |
|---|---|---|
| **Orchestrator** (`orchestrator/`) | Runs the pipeline stage by stage, persists results, writes audit events and checkpoints, routes between stages, escalates to humans. | Call a model directly; run untrusted code; talk to GitLab except through the integration module. |
| **State machine** (`orchestrator/state_machine/`) | The single writer of `workflow.current_state`. Validates every move against a transition table and adds guards. | Let any other code change the state; allow a transition that is not in the table. |
| **LangGraph graphs** (`orchestrator/graph/`) | Express the pipeline as nodes and conditional edges; pause for human approval. | Hold artefact content (graph state carries IDs and routing strings only). |
| **PM agent** | Problem → opportunity + user story. | Invent facts about the existing product; make approval decisions. |
| **Design agent** | Story → design document with a checkable UI-consistency section. | Write code; choose components or styles that do not exist in the target repository. |
| **Engineering agent** | Implement the story by driving a coding harness inside the sandbox. | Hold GitLab credentials; commit or push (the factory does that); merge. |
| **Reviewer agent** | Judge the change against criteria, design and CI evidence. | See the engineer's reasoning or logs; override a failed CI gate. |
| **Repository profiler** | Describe the target repository (languages, commands, design system) once per commit. | Run the project's code; make up paths or tokens (all claims are verified against files). |
| **Validation engine** (`validation_engine/`) | Run the project's checks in the sandbox, record structured results, compute the CI gate. | Trust model output; let a missing result pass. |
| **Policy engine** (`policy_engine/`) | Load, validate and evaluate the security, retry and approval policies. | Fall back to a default policy when loading fails; let YAML weaken a hard-coded invariant. |
| **Sandbox** (`sandbox/`) | Create hardened containers, enforce limits, check workspace integrity afterwards. | Run anything with privileges, extra mounts, or open networking. |
| **GitLab integration** (`integrations/gitlab/`) | Clone, branch, commit, push, read diffs, create a Draft MR. The only code that holds GitLab tokens. | Merge, approve, delete branches, force-push, change protected branches or CI variables. |
| **LLM provider layer** (`integrations/llm/`) | One interface over model providers; normalises errors, usage and cost; redacts secrets before sending. | Expose provider-specific types to agents. |
| **Artefact store** (`orchestrator/artefacts/`) | Versioned, hashed, parent-linked storage of everything the agents produce. | Overwrite a version. |
| **Audit** (`orchestrator/audit/`) | Append structured events. | Update or delete an event. |
| **Control API** (`api/`) | Thin HTTP layer over the orchestrator. | Authenticate users (see [section 15](#15-operating-assumptions-and-limits)); run engineering, CI, review or MR creation. |
| **CLI** (`cli/`) | Interactive and scripted front-end for the whole pipeline, including delivery. | Bypass the policy checks the API uses. |

### 4.1 Package map

```
agents/              PM, Design, Engineering, Reviewer, repo-profile and visual-review agents
api/                 FastAPI app, routes, error mapping
cli/                 Typer + Rich command-line interface (screens, gates, delivery)
database/            SQLAlchemy models, Alembic migrations, settings
engineering/         Delivery stack wiring, end-to-end runner, controlled-change pipeline
evals/               Evaluation harness
factory_common/      Logging, redaction, secret store, progress, shared UI-check core
integrations/        gitlab/, llm/, opencode/
orchestrator/        graph/, state_machine/, workflows/, pm/, design/, engineer/, ci/, review/,
                     merge_request/, escalation/, artefacts/, audit/, checkpoints/, costs/,
                     traceability/, repo_profile/, ui_check/, validation/, validation_configs/
policies/            security_policy.yaml, retry_policy.yaml, approval_policy.yaml
policy_engine/       Loader, models, invariants, rules, command/path/branch evaluators, self-check
prompts/             Versioned prompt templates per agent
sandbox/             Docker runner, command builder, mounts, network, integrity, images, proxies
schemas/             Pydantic schemas for every artefact and agent output
validation_configs/  Per-project CI check lists: <group>/<project>.yaml
validation_engine/   Check runner, CI result, CI gate, host checks
```

---

## 5. The workflow

### 5.1 Pipeline stages

| # | Stage | Produces | Ends in state |
|---|---|---|---|
| 0 | **Initiation** — create the workflow, store the problem as a research artefact | `RESEARCH` | `NEW` |
| 1 | **Repository onboarding** — profile the target repository at its current commit and pin the profile to the workflow | repo profile | — |
| 2 | **PM** — opportunity and user story | `PRODUCT_OPPORTUNITY`, `USER_STORY` | `AWAITING_PRODUCT_APPROVAL` |
| 3 | **Product approval** (human) — approve, revise (back to 2) or reject | approval record | `APPROVED_FOR_DESIGN` |
| 4 | **Design** — design document, validated and gated | `DESIGN` | `DESIGN_COMPLETE` → `READY_FOR_IMPLEMENTATION` |
| 5 | **Engineering** — implement on a branch in the sandbox | `ENGINEERING_TASK`, `ENGINEERING_RUN`, `CODE_EXECUTION_RESULT` | `CI_RUNNING` |
| 6 | **CI gate** — project checks plus UI checks | `CI_RESULT` | `REVIEW_RUNNING` or `CHANGES_REQUIRED` |
| 7 | **Review** — independent review | `REVIEW_REPORT` | `REVIEW_PASSED` or `CHANGES_REQUIRED` |
| 8 | **Draft MR** — branch to merge request | `MERGE_REQUEST` | `DRAFT_MR_CREATED` → `AWAITING_HUMAN_REVIEW` |

Stages 5–7 repeat as a bounded loop (section 8). Stage 4 has an optional human design gate, switched on in the CLI main menu.

### 5.2 The graphs

The pipeline is expressed as two LangGraph graphs, both in `orchestrator/graph/build.py`.

```mermaid
flowchart TB
    subgraph Front["Front graph: product and design"]
        S((start)) --> RPM[run_pm]
        RPM --> AP{{"await_product_approval<br/>(interrupt)"}}
        AP -->|approve| RD[run_design]
        AP -->|revise| RPM
        AP -->|reject or cancel| E1((end))
        RD --> CDR[check_design_ready]
        CDR --> E2((end))
    end

    subgraph Delivery["Delivery graph: build, check, review, deliver"]
        RE[run_engineering] -->|completed| RCI[run_ci]
        RE -->|otherwise| E3((end))
        RCI -->|passed| RR[run_review]
        RCI -->|blocked_correctable| RE
        RCI -->|anything else| E3
        RR -->|changes_required| RE
        RR -->|passed| RMR[run_merge_request]
        RR -->|escalated, failed, stalled| E3
        RMR --> E3
    end
```

Design points:

- **IDs, not content.** Graph state holds workflow, artefact and routing identifiers only. Content stays in PostgreSQL, so checkpoints stay small and the database stays the single source of truth.
- **Fail-closed routing.** Every router sends an unknown or missing outcome to `END`. There is no edge from engineering straight to review: code must pass CI first.
- **Entry points.** The delivery graph can start at `engineering`, `ci`, `review` or `merge_request`, which is how an interrupted workflow is resumed at the right stage.
- **Thread identity.** The LangGraph thread id is the workflow id.
- **Graph position vs domain position.** The graph's own checkpointer is in memory. It only remembers where a paused graph run was waiting. The workflow's real position lives in the database (state, artefacts, checkpoints), which survives restarts; resuming rebuilds the graph position from it.

### 5.3 The state machine

There are 18 workflow states and 42 permitted transitions, defined in `orchestrator/state_machine/transitions.py`. `transition()` is the only function that writes `current_state`.

| Group | States |
|---|---|
| **Agent or system working** | `NEW`, `PM_RUNNING`, `APPROVED_FOR_DESIGN`, `DESIGN_RUNNING`, `DESIGN_COMPLETE`, `READY_FOR_IMPLEMENTATION`, `ENGINEERING_RUNNING`, `CI_RUNNING`, `REVIEW_RUNNING`, `CHANGES_REQUIRED`, `REVIEW_PASSED`, `DRAFT_MR_CREATED` |
| **Waiting for a human** | `AWAITING_PRODUCT_APPROVAL`, `HUMAN_INTERVENTION_REQUIRED`, `AWAITING_HUMAN_REVIEW` |
| **Terminal** | `PRODUCT_REJECTED`, `AWAITING_HUMAN_REVIEW` (the hand-off to GitLab), `FAILED`, `CANCELLED` |

```mermaid
stateDiagram-v2
    [*] --> NEW
    NEW --> PM_RUNNING
    PM_RUNNING --> AWAITING_PRODUCT_APPROVAL
    AWAITING_PRODUCT_APPROVAL --> PM_RUNNING: revision requested
    AWAITING_PRODUCT_APPROVAL --> APPROVED_FOR_DESIGN: approved
    AWAITING_PRODUCT_APPROVAL --> PRODUCT_REJECTED: rejected
    APPROVED_FOR_DESIGN --> DESIGN_RUNNING
    DESIGN_RUNNING --> DESIGN_COMPLETE
    DESIGN_COMPLETE --> DESIGN_RUNNING: design revision
    DESIGN_COMPLETE --> READY_FOR_IMPLEMENTATION: readiness gate passed
    READY_FOR_IMPLEMENTATION --> ENGINEERING_RUNNING
    ENGINEERING_RUNNING --> CI_RUNNING
    CI_RUNNING --> REVIEW_RUNNING: CI gate passed
    CI_RUNNING --> CHANGES_REQUIRED: correctable CI failure
    REVIEW_RUNNING --> REVIEW_PASSED
    REVIEW_RUNNING --> CHANGES_REQUIRED: changes required
    REVIEW_RUNNING --> HUMAN_INTERVENTION_REQUIRED: reviewer decision failed
    CHANGES_REQUIRED --> ENGINEERING_RUNNING: within iteration limit
    CHANGES_REQUIRED --> HUMAN_INTERVENTION_REQUIRED: limit reached
    HUMAN_INTERVENTION_REQUIRED --> CHANGES_REQUIRED: iterations granted
    HUMAN_INTERVENTION_REQUIRED --> FAILED: marked failed
    HUMAN_INTERVENTION_REQUIRED --> CANCELLED: cancelled
    REVIEW_PASSED --> DRAFT_MR_CREATED
    DRAFT_MR_CREATED --> AWAITING_HUMAN_REVIEW
    AWAITING_HUMAN_REVIEW --> [*]
    FAILED --> [*]
```

This diagram shows the main path; the table in code is authoritative. Any state can also move to `FAILED` or `CANCELLED` where the table allows it.

**Guards on top of the table** (`orchestrator/state_machine/machine.py`, `intervention.py`, `orchestrator/ci/gate_guard.py`):

- **Row lock first.** `transition()` locks the workflow row before reading it, so two callers cannot both move the same workflow.
- **CI-gate guard.** Entering `REVIEW_RUNNING` or `REVIEW_PASSED` requires a *passed* CI gate, recomputed from the stored CI result for the latest engineering run. A refusal is written to the audit log.
- **Iteration guard.** `CHANGES_REQUIRED → ENGINEERING_RUNNING` is refused when `iteration_count >= max_engineering_iterations + granted_iterations`. Moving to `HUMAN_INTERVENTION_REQUIRED` from `CHANGES_REQUIRED` requires the limit to have been reached.
- **Reviewer-failed guard.** Moving to `HUMAN_INTERVENTION_REQUIRED` from `REVIEW_RUNNING` requires that the current run's review decision is `failed`.
- **Human-resolution guard.** Leaving `HUMAN_INTERVENTION_REQUIRED` requires an `INTERVENTION_RESOLUTION` approval that belongs to this workflow, names a person, matches the target state and has not been used before.
- **Restore from failed.** `FAILED` has no outgoing transitions. A separate, audited `restore_from_failed` operation can return a failed engineering workflow to `READY_FOR_IMPLEMENTATION` or `CHANGES_REQUIRED`, taking the target from the latest valid checkpoint.

---

## 6. The agents

All agents share the same shape: a thin class receives structured input, calls a model (or a coding harness), and returns structured output. The orchestrator validates that output, persists it and decides what happens next. Prompts are versioned; older versions stay importable and every artefact records the prompt version that produced it.

| Agent | Input | Output | Current prompt | Default model |
|---|---|---|---|---|
| **PM** | Problem statement; repo-profile PM slice; on revision, the previous output and the human comment | `PRODUCT_OPPORTUNITY` + `USER_STORY` | `pm-v4` | `deepseek/deepseek-v4-pro` |
| **Design** | Approved story; repo-profile Design slice; reference files | `DESIGN` (`design-v2` content) | `design-v6` | `deepseek/deepseek-v4-pro` |
| **Engineering** | Rendered task: story, criteria, design, feedback, rules, repository context | Code changes in the workspace | `engineer-task-v5` | `deepseek/deepseek-v4.1-flash` via OpenCode |
| **Reviewer** | Story, criteria, design, CI results, diff, changed files, style guide, reference files | `REVIEW_REPORT` (`review/2`) | `reviewer-v11` (`v12` with attachments) | `deepseek/deepseek-v4-pro` |
| **Repo profile** | Measured repository facts + key source files | Verified analysis (`repo-profile/4`) | `repo-profile-v4` | `deepseek/deepseek-v4-pro` |
| **Visual review** | Screenshot pairs (changed vs reference page) | Visual issues | `visual-review-v1` | `anthropic/claude-sonnet-5.5` |

Models are configuration, not code (`database/config.py`, overridable by environment). The OpenRouter adapter falls back through a configured list of alternative models on rate limiting or an empty answer, and the model that actually answered is recorded.

### 6.1 PM agent

- Produces one `PRODUCT_OPPORTUNITY` (`OPP-nnn`) and one `USER_STORY` (`US-nnn`, as-a / I-want / so-that, at least one acceptance criterion, priority, dependencies, assumptions).
- Rules in the prompt: evidence only, no invented identifiers, assumptions recorded, no claims about existing behaviour unless supported, the repository profile is reference data and never evidence, anything left out is listed as `DEFERRED:`.
- The orchestrator overwrites the research identifier with the real one and saves the opportunity inside a savepoint that is rolled back if the story fails validation.
- Up to five attempts (PM, Design and repo-profile `*_MAX_VALIDATION_RETRIES=4`; the Reviewer's `schema_validation.max_correction_attempts: 4`); a rejected answer is replayed to the model together with the validation errors. After that the workflow goes to `FAILED` with category `SCHEMA_VALIDATION`.
- A human revision request returns the workflow to `PM_RUNNING`; results become new versions of the same artefact lineages.

### 6.2 Design agent

The design has 12 required sections: feature overview, user journey, components, states, interactions, error handling, empty states, loading states, accessibility requirements, edge cases, technical constraints and test scenarios. Some sections may be a single "Not applicable" entry. A further `ui_consistency` section binds the design to the real code (see section 7).

Validation runs in this order, stopping at the first failure, with the errors fed back to the model for up to five attempts:

1. **Schema** — strict, no extra fields, 1 MB and nesting-depth limits.
2. **Semantics** — the design refers to the right story and version, and every acceptance criterion is covered by a test scenario.
3. **UI against the pinned profile** — referenced files and components exist; classes and tokens are used or defined by the project and not broken; `build_with` is an existing file, a known recipe or a declared new component.
4. **References** — every cited artefact exists.

A deterministic **readiness gate** (no model) repeats the structural checks before moving to `READY_FOR_IMPLEMENTATION`; the engineering assembler repeats it once more before coding starts. An optional human design gate (approve / revise / reject) can sit in between.

### 6.3 Engineering agent

The Engineering agent is deliberately thin. The orchestrator assembles the task; a `CodingHarness` runs it; the factory, not the agent, commits and pushes.

**Task assembly** produces byte-identical text for identical inputs, with fixed headings:

1. Task, 2. Story, 3. Acceptance criteria, 4. Design, 5. Review feedback (only on corrections), 6. Rules, 7. Repository metadata, 8. Fenced untrusted material — reference files, style guide, project context, branch diff (corrections), instruction files, file tree.

The total budget is 88,000 characters. Story, criteria and design have hard limits (exceeding them is an error); optional material is cut with visible `[truncated: N bytes omitted]` markers.

**Harness abstraction.** `CodingHarness.run(task, workspace) -> CodingResult` is the only contract: stay inside the workspace, enforce the timeout from outside, never leak exceptions, redact secrets. The harness is selected by `CODING_HARNESS` (`opencode` or `fake` for tests) and `CODING_EXECUTOR` (`docker` or `host`); the factory never silently falls back to the host.

**OpenCode adapter** (`integrations/opencode/`):

- Command: `opencode run --pure --dir … --format json --model <provider>/<model>`; no auto-approve flag.
- In the sandbox the instructions are written to a git-excluded file in the workspace and passed with `--file`, then deleted.
- Captures redacted stdout/stderr, the JSON event stream (tokens, cost, tool counts, session id, errors), and changed files from before/after git fingerprints.
- Classifies the result: timeout, model failure, command failure, invalid result (for example exit 0 but no events), no changes.
- Task timeout 600 s by default; the container timeout is the task timeout plus a margin, capped by the policy ceiling of 1,800 s.
- The only credential in the environment is the LLM key; the environment is an allow-list.

**In-sandbox UI self-check.** Before the run the host copies a stdlib-only checker and the project's vocabulary into `.git/ai-factory/` (outside the working tree, so it never appears in the diff). The prompt tells the engineer to run `python .git/ai-factory/ui_check.py` until it exits 0. The host gate stays authoritative.

### 6.4 Reviewer agent

The reviewer produces a `review/2` report: a decision (`passed`, `changes_required`, `failed`), a verdict per acceptance criterion (`met`, `not_met`, `not_verifiable`), issues by category (functional, test gap, design deviation, security, maintainability) and severity, and flags for blocking items.

**Independence.** The reviewer must not be the same model as the engineer (policy `reviewer_independence`):

| Mode | Behaviour |
|---|---|
| `require_different` (default) | Refuses to review if the model is the same or the engineering model is unknown. Checked before any fetch and again against the model that actually answered. |
| `prefer_different` | Reviews, logs a warning and records the violation. |
| `allow_same` | No check. |

The engineering side is read from the engineering run's own execution record, not from current configuration.

**What it sees.** A fixed context: problem summary, story and criteria, design, CI results, the cumulative diff, previous blocking issues (corrections only), project context and style guide, full changed files and reference files. The engineer's reasoning and logs are excluded by construction. Everything from the repository is wrapped in hash-bound `<untrusted_data>` blocks.

**Code-enforced guardrails** (`agents/reviewer/validator.py`) — a violation triggers a retry with feedback:

- `passed` is rejected if there are blocking issues, an unmet criterion, a blocking test gap or security concern, or if CI did not pass. CI is authoritative.
- `changes_required` and `failed` must carry something actionable.
- Every criterion must be covered exactly once; a `met` verdict needs evidence.
- References must point at changed files or CI check names; finding identifiers must be unique; the model cannot cite artefacts outside its context.

**Blocking bar.** A blocking finding must name a concrete scenario that can occur under the repository's constraints. A style blocker must name the element, the rule and the fix. Taste never blocks. A criterion is judged on what the code does; a missing test is reported as a missing test, not as a defect, and blocks only when the main behaviour has no automated test at all or when access, security or data loss is involved. The verdict line counts the two apart (`blocking_counts` in `schemas/review.py`: "2 defects, 1 missing test"). A claim about a library that the review request does not show starts with "Not verified:" and does not block. On later iterations the reviewer sees its previous blocking issues and re-reviews incrementally.

---

## 7. Repository-aware design context

The goal: **changes made by agents should look as if the project's own developers wrote them.** The factory achieves this by giving each agent a verified description of the target repository, then checking the result with code.

### 7.1 The repository profile

A profile (`repo-profile/4`) is built once per repository, branch and commit, cached in the database, and **pinned** to each workflow at the PM step. Design, Engineering and Reviewer read the pinned row, so all agents work from the same picture even if the repository moves on.

| Part | How it is produced |
|---|---|
| Languages, marker files, CI config, declared commands, file tree, source outline | **Measured** without a model |
| Style facts: defined tokens (Tailwind theme, CSS variables) with *broken* detection, class vocabulary, element recipes (the most common full `className` per element), page shell, composition patterns, raw-versus-component usage, component call sites, UI index, human-written design documents | **Measured** without a model |
| Summary, key modules, features, conventions, constraints, domain model, interfaces, error conventions, non-goals, testing, **design system**, **code style** | **Written by a model**, then verified |

**The deterministic guard.** Model output is checked against the files: paths that do not exist are dropped, entries without real evidence are marked `unverified`, tokens must match a defined token exactly, sizes are capped and secrets redacted. A token defined as `hsl(var(--primary))` while `--primary` is never defined is flagged as *broken* and shown to agents as "do not use".

**Cache keys.** The cache key is project, branch, commit, schema version and prompt version. A second key hashes the exact model input without the commit, so a new commit that leaves the model input unchanged reuses the analysis without a model call (facts are re-collected and re-verified).

**Supported stacks.** Python, JavaScript/TypeScript and Dart/Flutter repositories. A Dart repository is understood like the others (its `pubspec.yaml`, its `.dart` symbols, `flutter analyze` and `flutter test` as its conventional checks; `flutter build` and `flutter run` are left out because the sandbox has no Android SDK or device). Onboarding also drafts a CI check list for a person to approve; for a Flutter repository it names the Flutter image and starts with the dependency install (see 8.1).

### 7.2 What each agent receives

Each agent receives a *slice* of the profile, rendered by one shared style-guide renderer with fixed framing, so no agent sees more than it needs.

| Agent | Slice |
|---|---|
| PM | Summary, features, constraints, non-goals, languages |
| Design | PM slice plus key modules, domain model, interfaces, error conventions, conventions, design system |
| Engineering | Design slice plus testing, commands, code style and the full measured style facts |
| Reviewer | Domain model, interfaces, error conventions, constraints, non-goals, conventions, testing, design system, code style, and the style facts it needs |

Style guide budgets (characters): Design 10,000, Engineering 20,000, Reviewer 12,000. The guide lists human design documents first, then rules, page structure, recipes, components, call sites, tokens and code style, then verbatim example files.

### 7.3 Reference files: "build it like this one"

For each story the factory picks at most five existing files (at most 6,000 characters each) that are most like the thing being built, with no model involved. Selection order: files the story or design names explicitly; a BM25 ranking over the UI index; structural picks (a complete page, the shell component, the components the design builds with). Design, Engineering and Reviewer all compare against the same files. Reference budgets: Design 12,000, Engineering 16,000, Reviewer 10,000.

### 7.4 A design that code can check

The design's `ui_consistency` section lists reference files, per-element specifications (what to build with, which classes and tokens, which reference), reused components, new components with justification, new dependencies and deviations. The design UI validator checks every claim against the pinned profile before the design is accepted.

### 7.5 Deterministic UI-consistency check

The stdlib-only checker (`factory_common/ui_check/`) runs in two places with the same source: inside the sandbox as the engineer's self-check, and on the host as the authoritative CI check `ui-consistency`. It judges only lines the change added, and ignores patterns already present in the file's base version.

| Rule | Detects | Blocking |
|---|---|---|
| UI-01 | Colour, radius, shadow or typography class unknown to the project, or on a broken token | Yes |
| UI-02 | Arbitrary-value classes in those families where the project barely uses them | Yes |
| UI-03 | Literal colours in code or stylesheets where the project uses tokens | Yes |
| UI-04 | New page or a lost page shell | Yes |
| UI-05 | Raw element where the project uses a component (page files) | Yes |
| UI-06 | New dependency or stylesheet not declared in the design | Yes |
| UI-07 | Duplicate of an existing component | Yes |
| UI-08 | A component the design builds with that no changed file imports | Yes, until a review objects to that component (then advisory) |
| UI-09 | Off-vocabulary spacing and layout, formatting habits, unknown variants | Advisory |
| UI-10 | An element styled unlike any recipe of its kind | Advisory |

Each finding carries the file, line, evidence counts and a **computed fix** taken from the nearest recipe or call site, so the correction is concrete. At most 15 blocking findings are sent back to the engineer.

### 7.6 Visual check

When the project's validation config has a `preview:` section, the factory also renders the changed pages and compares them with their reference pages (check `ui-visual`):

- Dependencies are installed in a dedicated preview image (`ai-factory-preview`: Node, Playwright, Chromium) through a separate allow-listing proxy that only reaches the package registry.
- The app is built and started and pages are captured at two viewports (375×812 and 1280×800) with **no network** by default.
- Deterministic findings: **VIS-01** the changed page does not render though it did before the change, or, for a new page, though its reference does (blocking; a page that failed before the change too is `not verified`, never a finding); **VIS-03** horizontal overflow on narrow screens that the reference does not have (blocking); **VIS-02** console errors only the changed page has, and **VIS-04** a colour outside the palette (advisory).
- **VIS-10** comes from a vision model comparing changed and reference screenshots; the model flags each issue as blocking or not, within a strict bar (a visibly different element of a kind the reference also has, a missing shell, a browser-default control, cut-off content on mobile).
- The check is skipped, never blocking, when installation fails, the environment cannot render the project, or the check crashes. Screenshots are kept under `reports/visual/`.

**Before/after screenshots are a separate feature.** For each iteration that reached a local copy, `orchestrator/local_copies/shots` renders every page the iteration changed at the baseline ("before") and at the iteration's commit ("after") in a *disposable* workspace cloned through the GitLab module (the local copy's working tree is never switched), reusing the same `preview:` section and preview image, with stable-capture options (animations off, fonts loaded, masks). "Before" shots are cached per (baseline, route, viewport). Difference images and the share of changed pixels are computed in the preview image (`compare.py`, Pillow, no network), so untrusted PNGs are never decoded on the host. A background worker runs it, it fails open, never touches CI, and the `ui-visual` check keeps comparing with reference pages under its own rules. An optional vision description (`describe: true`) is one recorded agent execution (`visual_describe`) per four pages.

---

## 8. Quality gates and the correction loop

### 8.1 The validation engine (CI gate)

Checks are defined per project in `validation_configs/<group>/<project>.yaml`. The file lives in the factory, never in the target repository, so the engineer cannot edit its own judge. If no hand-written file exists, onboarding drafts one from the repository's declared commands; a person must approve it and it is hash-checked on every load.

```yaml
version: 1
stop_on_failure: false
checks:
  - name: install
    command: npm ci --ignore-scripts
    kind: install
  - name: lint
    command: npm run lint
    kind: lint
  - name: test
    command: npm test
    kind: test
    timeout_seconds: 600
preview:            # optional: enables the visual check
  start: npm run start
  port: 3000
```

- Each check runs as one sandbox container, network off, `.git` read-only, command validated by the policy engine (plain commands only, no shell syntax).
- A repository may name its own sandbox image (`image:`), for a stack the standard image lacks. Its **install check** (`network: proxy`) is the one step with a network: it fetches the dependencies once, through the install proxy, into the workspace, and every later check, the baseline tests and the coding agent read them offline. The engineering run performs the install itself before its baseline. This is how Flutter works: `flutter pub get` fetches the packages from `pub.dev`, then `flutter analyze --no-pub` and `flutter test --no-pub` run with no network.
- Failure categories: `INSTALL_FAILURE`, `LINT_FAILURE`, `TEST_FAILURE`, `BUILD_FAILURE`, `COMMAND_FAILURE`, `TIMEOUT`, `POLICY_VIOLATION`, `DOCKER_FAILURE`, `RESOURCE_LIMIT`.
- Results are stored as a `CI_RESULT` artefact (`ci-result/2`) with head-and-tail log excerpts; full redacted logs go to a separate `CODE_EXECUTION_RESULT` artefact.
- Host checks (`ui-consistency`, `ui-visual`) run after the sandbox checks, in the same checkout, and join the result.

**The gate** is a pure function of the stored result:

| Outcome | When | Effect |
|---|---|---|
| `passed` | Every required check passed, and there is at least one required check | → `REVIEW_RUNNING` |
| `blocked_correctable` | A required check failed or timed out, or was skipped because of one | → `CHANGES_REQUIRED`; the engineer gets the failure lines |
| `blocked_non_correctable` | A sandbox error, a policy rejection, no required checks, or a missing, invalid or stale result | → `FAILED`, category preserved |

Optional checks that fail produce warnings only.

### 8.2 The bounded correction loop

```mermaid
flowchart LR
    E["Engineering run N"] --> C["CI gate"]
    C -->|blocked_correctable| CR["CHANGES_REQUIRED<br/>iteration_count + 1"]
    C -->|passed| R["Review"]
    R -->|changes_required| CR
    R -->|passed| MR["Draft MR"]
    CR -->|count below allowance| E
    CR -->|limit reached| H{{"Human intervention"}}
    R -->|failed| H
    H -->|grant 1 or 2 more| CR
    H -->|cancel or mark failed| T((terminal))
```

| Setting (`policies/retry_policy.yaml`) | Default | Meaning |
|---|---|---|
| `max_engineering_iterations` | 5 | Engineering runs allowed before a person must decide (valid range 1–5) |
| `max_granted_iterations` | 2 | Extra runs a person can grant per decision |
| `on_exhaustion` | `human_intervention_required` | Alternative: `failed` |

- **Counting.** `iteration_count` counts *send-backs*. It increases by one when a workflow enters `CHANGES_REQUIRED` from CI or review, and it is never reset. With the default of 5, runs 1 to 5 happen and a sixth is refused; a grant of *k* raises the allowance to 5 + *k*.
- **What the engineer gets on a correction.** If CI blocked the previous run: the CI failure lines (check, category, reason and output tail, never full logs). Otherwise: only the *latest* review's structured findings. It also receives the branch diff against the base branch (up to 12,000 characters). Earlier reviews are never passed on.
- **Correction runs** continue on the same branch: it must exist on the remote at exactly the previous commit, the new commit is pushed on top, and no force-push is ever used.
- **Idempotency.** Re-running a stage after a crash reuses what already exists: the CI result for the current run, the review for the current run, an open Draft MR. The model is not called again for a review that already exists.

### 8.3 Escalation to a human

Escalation happens in two cases: the iteration limit is reached, or the reviewer returns `failed` (escalated immediately). Escalation is deterministic code, not a model:

1. Build an `ESCALATION_REPORT` (`escalation-report/1`) and validate it. It contains the reason, limits and counts, a per-iteration table (run, commit, CI outcome, review decision, blocking issues, tokens, cost), totals, and the unresolved blocking issues from the latest review.
2. Store it as a new version, linked to the latest review and run.
3. Move to `HUMAN_INTERVENTION_REQUIRED` (or to `FAILED` if the policy says `on_exhaustion: failed`), write audit events and a checkpoint marked as awaiting a human.

A person resolves the escalation with one of three decisions, each recorded as an `INTERVENTION_RESOLUTION` approval and audited:

| Decision | Effect |
|---|---|
| Grant additional iterations (1–2) | Allowance rises; workflow moves to `CHANGES_REQUIRED`, then back into engineering |
| Cancel | `CANCELLED` |
| Mark failed | `FAILED` |

Generic resume and cancel operations refuse a workflow in this state, so the decision cannot be skipped.

---

## 9. Failure handling and recovery

### 9.1 Failure taxonomy

Engineering failures are classified into 14 categories (`agents/engineer/failures.py`), each with sub-reasons and a recommended action (`RETRY`, `FIX_CONFIG`, `HUMAN_INTERVENTION`, `ABORT`). Unknown failures are never retried.

| Category | Examples | Retried automatically |
|---|---|---|
| `TIMEOUT` | Harness or step timeout | Yes |
| `MODEL_FAILURE` | Rate limit, provider unavailable | Yes |
| `INVALID_RESULT` | Malformed or inconsistent harness result | Yes |
| `DOCKER_FAILURE` | Daemon unavailable, container crashed | Yes |
| `GITLAB_UNAVAILABLE` | Rate limited, network | Yes |
| `GIT_CONFLICT`, `GITLAB_AUTH`, `NO_CHANGES`, `POLICY_VIOLATION`, `COMMAND_FAILURE` (baseline or post-run tests), `INVALID_STATE`, `INVALID_INPUT` | — | No |
| `INTERRUPTED` | Process died mid-run | Resumed, not retried in-process |
| `UNKNOWN` | — | No |

Some categories can never be made retryable by configuration (`NON_RETRYABLE_CATEGORIES`).

### 9.2 Retry policy

Defined in `policies/retry_policy.yaml`; `max_attempts` includes the first attempt.

| Item | Value |
|---|---|
| Default | 3 attempts, backoff 1 s × 2ⁿ, cap 30 s, jitter |
| Rate limited | 5 attempts, base 2 s, cap 60 s, honours `Retry-After` |
| Timeout / Docker | 2 attempts |
| Network / LLM API error | 3 attempts |
| Harness override | Rate limit 3, API error 3, timeout 2 |
| Global cap | 6 retries across one engineering run; 3 resumes per iteration |
| Hard ceilings (not configurable) | 10 attempts per step, 20 global retries, 10 resumes |
| Timeouts | Validation 600 s, agent 1,800 s |

Before each retry the executor resets and verifies the workspace; if it cannot, it stops and escalates. Retries never touch `iteration_count`. Authentication and rejected-request errors from the model provider are never retried.

### 9.3 What happens on failure

`handle_failure` never raises and is idempotent. In order, each in its own savepoint: log; store evidence; fail the agent execution; audit; write a `FAILED` checkpoint; move the workflow to `FAILED`.

- **Evidence is preserved**: a `FAILED` `ENGINEERING_RUN` artefact (every attempt, tests, cost) plus a `CODE_EXECUTION_RESULT` (redacted logs and the patch). If the database is unavailable, evidence is written to a file instead.
- **Pre-flight failures** (wrong state, repository not allow-listed, Docker down, missing image) change no state and create no artefacts; they are only audited.
- **Last valid state.** Before every stage starts, a `VALID` checkpoint records where to restart. Failure adds a separate `FAILED` checkpoint; the valid one is never overwritten.

### 9.4 Resume

Resume is stage-aware. The delivery graph is re-entered at the stage that was interrupted:

| Interrupted state | Re-entry |
|---|---|
| `ENGINEERING_RUNNING` or `FAILED` | Engineering resume, then CI |
| `CI_RUNNING` | CI: reuses an existing result or redoes CI on the same commit |
| `REVIEW_RUNNING` | Review: reuses a finished review or runs a fresh one |
| `REVIEW_PASSED`, `DRAFT_MR_CREATED` | Draft MR: adopts an existing MR instead of creating a second one |
| `READY_FOR_IMPLEMENTATION`, `CHANGES_REQUIRED` | Engineering |

**Engineering resume** works as follows. A run is *presumed dead* if its checkpoint names a run with no recorded artefact and it is older than a threshold (default 1 hour), or if a failure was recorded but the state change was lost. Dead executions are closed as `INTERRUPTED`, a `FAILED` run artefact and checkpoint are written, and the workflow moves to `FAILED`. `restore_from_failed` then returns it to `READY_FOR_IMPLEMENTATION` or `CHANGES_REQUIRED` and the engineering stage runs again in a fresh workspace as the next version of the failed run. A failure whose recommended action is `HUMAN_INTERVENTION` or `ABORT` needs an explicit, recorded override from a person; the resume count is capped.

Story, design and task manifest are reused; PM and Design are never called again.

**Orphan sweep.** At the start of a run, before each retry and at the end, the factory removes containers labelled with the workflow id and leftover workspaces of earlier runs of the same workflow. The sweep never raises, and a failure to remove something is reported rather than hidden.

---

## 10. Data architecture and traceability

### 10.1 Database

PostgreSQL via SQLAlchemy, with Alembic migrations (15 revisions, one linear chain).

| Table | Purpose |
|---|---|
| `workflows` | One row per workflow: current state, iteration and granted-iteration counts, repository connection, pinned repo profile |
| `artefacts` | Every agent output, as versioned JSONB with provenance |
| `agent_executions` | One row per model or harness call: agent, model, provider, tokens, reported cost, duration, retries, metadata |
| `approvals` | Human decisions: product approval, design approval, intervention resolution |
| `audit_events` | Append-only structured event log (51 event types) |
| `checkpoints` | Resume points (`VALID` or `FAILED`) with state, artefact references and context |
| `repo_connections` | Saved repository connections (non-secret metadata only) |
| `repo_profiles` | Cached repository profiles, written once per commit |
| `validation_config_drafts` | Generated CI check lists awaiting human approval |
| `local_copies` | Persistent local clones of a repository's base branch, one per host, repository and branch (see 12.2) |
| `local_copy_versions` | What one workflow left in a local copy: branch, baseline and final commit, iterations, status. One row per workflow |

### 10.2 Artefacts

An artefact is an immutable, versioned, hashed record:

- `artefact_id` is the **lineage** id; `version` increases for each revision; `(artefact_id, version)` is unique. A new version is a new row; old rows are never overwritten.
- `content` is JSONB validated against a Pydantic schema; `content_hash` is SHA-256 over canonical JSON.
- Provenance: producer, model provider, prompt version, execution id.
- `parent_ids` link to the artefacts it was derived from. Parents must exist and belong to the same workflow; a new version inherits its predecessor's parents.
- Secrets are scrubbed from content before it is hashed and stored.

| Type | Produced by |
|---|---|
| `RESEARCH` | Workflow initiation |
| `PRODUCT_OPPORTUNITY`, `USER_STORY` | PM agent |
| `DESIGN` | Design agent |
| `ENGINEERING_TASK`, `ENGINEERING_RUN`, `CODE_EXECUTION_RESULT` | Engineering stage |
| `CI_RESULT` | Validation engine |
| `REVIEW_REPORT` | Reviewer agent |
| `MERGE_REQUEST` | Merge-request stage |
| `ESCALATION_REPORT` | Escalation service |

(`EPIC` and `ACCEPTANCE_CRITERIA` are reserved artefact types; a user story carries its own acceptance criteria.)

### 10.3 Traceability chain

```mermaid
flowchart LR
    R[Research] --> O[Product opportunity]
    O --> S[User story]
    S --> D[Design]
    D --> ER[Engineering run]
    ER --> CE[Code execution result]
    ER --> CI[CI result]
    CI --> RV[Review report]
    ER --> RV
    RV --> MR[Merge request]
    ER --> MR
    ER --> ESC[Escalation report]
```

Each correction iteration is kept in order, so a merge request shows the full history of attempts.

- **Commits** carry trailers: `Workflow-ID`, `Story-ID` and `Engineering-Run`, under a subject `US-xxx: <summary>`.
- **Merge request descriptions** have eight fixed sections — Summary, Feature, Requirements, Design, Implementation, Tests and CI, AI Review, Traceability — and the traceability table lists research, opportunity, story, design, engineering run, commit, review, CI result and workflow, plus a per-iteration table. All artefact text is cleaned and made inert, including GitLab quick actions.
- **Lookups**: `GET /workflows/{id}/trace`, `GET /artefacts/{id}/trace` and `GET /trace/lookup?commit=…|mr=…|mr_url=…` (a commit may be a prefix of seven or more hex digits). The CLI offers `/trace`.
- A **linkage validator** reports dangling parents, cycles, missing required parents, a missing research root and broken iteration chains.

### 10.4 Audit and cost

- **Audit events** carry type, actor type (`HUMAN`, `AGENT`, `SYSTEM`), actor id, workflow id, timestamp and scrubbed metadata. The categories are: lifecycle, artefacts, agent executions, engineering, human decisions, review, git, failure and retry, validation and the CI gate, the correction loop, repo profile, CI check lists, and local copies (an iteration fetched; a version saved, discarded or deleted). Low-level policy, GitLab and sandbox events are emitted as structured log lines.
- **Cost** is recorded per agent execution from the provider's reported usage only. Nothing is estimated; `None` means unknown. Summaries per workflow and per month (by agent and by model) mark totals as a lower bound whenever any call has no reported cost. Engineer cost sums every harness attempt, failed ones included.

---

## 11. Security architecture

### 11.1 Threat model

The factory runs code and prompts it did not write, on repositories it does not control. The main risks, and the controls that address them:

| Risk | Controls |
|---|---|
| Prompt injection through repository content, issue text or review comments | All external content is fenced as data with fixed framing; agents have no tools beyond the sandbox; deterministic gates decide outcomes |
| A coding agent escaping or damaging the host | Hardened container, no privileges, no extra mounts, network off or proxied, resource limits, post-run integrity check |
| Credential theft or misuse | Three scoped GitLab tokens held only by the integration module; agents hold none; secrets redacted from logs, prompts, artefacts and errors |
| The agent changing its own judge | Validation configs and policies live in the factory; CI, workflow and secret files are forbidden paths |
| An agent approving its own work | Only human actors can decide gates; no merge or approve code exists; reviewer must be a different model |
| Runaway cost or loops | Hard iteration, retry, resume and timeout caps; per-call cost recording |
| Silent bad state | Fail-closed policy loading, CI gate and routers; audit trail |

### 11.2 Trust boundaries

```mermaid
flowchart LR
    subgraph Trusted["Trusted: factory process"]
        ORCH["Orchestrator"]
        GLI["GitLab integration<br/>holds 3 tokens"]
        POL["Policy engine"]
    end
    subgraph Untrusted["Untrusted: sandbox container"]
        OC["OpenCode agent"]
        CK["Project checks"]
    end
    subgraph Net["Network"]
        PX["Allow-listing proxy"]
        LLM["LLM provider"]
        GL["GitLab"]
    end
    ORCH -->|workspace directory| OC
    ORCH -->|workspace directory| CK
    OC -->|only openrouter.ai| PX --> LLM
    GLI --> GL
    OC -.-|"no route to GitLab"| GL
    POL --> ORCH
```

The workspace directory is the only thing shared with the sandbox. The factory process, not the agent, performs `git commit` and `git push`.

### 11.3 GitLab credentials and operations

- **Three separate tokens**: read (clone, fetch, API reads), write (push) and merge-request (create Draft MR). They are held only by `integrations/gitlab/`, registered with the redactor at construction, and passed to git through `GIT_ASKPASS` and a private environment variable of the child process — never in argv, URLs or `.git/config`.
- **Least privilege.** The bot account must be a Developer; Maintainer or above is refused unless explicitly allowed (with a warning). The clone URL must be https on the configured host without embedded credentials.
- **Allowed git subcommands**: a list of 16. `--force*`, `--delete`, `--mirror`, `push --all/--prune/--tags`, `branch -d/-D` and `checkout/switch -f` are refused.
- **Branches.** Names must match `ai-factory/US-<digits>-<slug>` (at most 100 characters). `main` and `master` are always protected; `develop`, `production`, `staging`, `release/*` and `hotfix/*` are added by policy, as are the branches GitLab itself reports as protected. The base branch must be protected on GitLab, and writes to the base or default branch are refused.
- **Draft MRs.** The title is forced to carry exactly one `Draft: ` prefix; after creation the MR is re-read and the step fails if GitLab does not report it as a draft. The target comes from a policy allow-list (`allowed_mr_targets`, `preferred_mr_target`). A gate before creation requires: workflow in `REVIEW_PASSED`, CI gate recomputed as passed, latest review passed and covering the current run, valid branch name, and the branch present on the remote at the reviewed commit and ahead of the target.
- **Refusals.** `MergeRequestGuard` audits and refuses any attempt to merge, approve or mark ready.

### 11.4 Docker sandbox

Every command that runs untrusted code — the coding agent, project checks, preview builds — runs in a fresh container created by `sandbox/command_builder.py`.

| Control | Setting |
|---|---|
| Privileges | `--cap-drop ALL`, `no-new-privileges`, non-root numeric user, `--init`, private IPC |
| Filesystem | `--read-only` root; exactly one bind mount (the workspace at `/workspace`); `.git` optionally mounted read-only on top; `tmpfs` for `/tmp` (noexec) and `/home/sandbox` |
| Resources | 2 GB memory, no swap, 2 CPUs, 256 pids, file and core limits; ceilings 4 GB / 4 CPUs / 1,800 s that a spec can tighten but never exceed |
| Network | `none` by default; `proxy` joins an internal Docker network whose only exit is a Squid allow-list proxy; `bridge` only if explicitly enabled by environment, never by YAML |
| Images | Must carry the label `ai-factory.sandbox.image=true`, exist locally, and are never pulled |
| Forbidden flags | `--privileged`, `--cap-add`, `--device`, `-v`, `--volumes-from`, `-p`, `--pid`, `--userns`, `--sysctl`, `--env-file` and others; the finished command is re-parsed against an allow-list |
| Lifetime | Watchdog polls every 5 s for timeout and workspace size and kills the container; the container is always removed and removal verified |

Mount sources must lie strictly inside the factory workspace root; system trees, the factory source, `.env*` files and sockets are refused. The Docker CLI wrapper allows 12 subcommands, never uses a shell and does not inherit the parent environment.

**Integrity check.** After every run, trusted code inspects the workspace. High findings: `.git` replaced, `.git/config` changed, new or modified hooks, `HEAD` as a symlink or pointing outside `refs/heads/`, symlinks that escape the workspace, device/FIFO/socket files. Medium findings: new files matching secret patterns, oversized files or workspace. The caller decides what to do with them.

**Egress proxies.** `ai-factory-egress-proxy` (default allow-list `openrouter.ai`) serves the coding agent; `ai-factory-preview-proxy` (default `registry.npmjs.org,pub.dev`) serves preview installs and the dependency install of a repository's install check. Both are deny-by-default, allow CONNECT to port 443 only, run read-only with all capabilities dropped. Control is at domain level.

**Preview sessions (the running app of a local copy).** The project's dev server runs in the preview image from a local copy while the agents work (`orchestrator/local_copies/app_session.py`, started by the local copy tracker, stopped before the copy's lock is released). This is the one place the sandbox rules are widened, and each widening is narrow, tested and has its own start-up check:

| Area | Rule |
|---|---|
| Mount (C1) | The command context `preview_session` (and only it) may mount `<LOCAL_COPY_ROOT>/<copy>/repo`, a real folder of a real copy (`.private` present, no link on the way), with its `.git` re-mounted read-only. It is the single exemption from "nothing inside the factory folder"; every other denied path and tree still applies, and every other context is checked exactly as before (`mounts.assert_mount_source_allowed`). |
| Command | `preview_session` has its own allow-list: `npm`, `npx`, `pnpm`, `yarn`, `node`, with the same parsing and denied patterns as `validation`. |
| Network | The app container joins `ai-factory-preview-serve-net` (internal, no route out) or, with `render_network: proxy`, the preview proxy network; never bridge. Both are checked to be `Internal` at start. |
| Port (C2) | No sandbox container may publish a port. The gateway (`ai-factory-preview-gateway`, a fixed image: no mounts, read-only, all capabilities dropped, uid 10002, 64 MB) is the only exception: `sandbox/gateway.py` builds its `docker create` with exactly one `--publish 127.0.0.1:0:8080`, `DockerCli.create_gateway` is the only call that may send a publish (it re-parses the argv against the gateway shape), and after start the published address is read back and must be `127.0.0.1` or the gateway is removed. |
| Lifetime (C3) | A session has its own ceiling `PREVIEW_SESSION_MAX_SECONDS` (default 7,200, hard cap 28,800), an idle limit counted from the gateway's `STAT` lines, and ends when the app container exits. A running container has no disk quota, so the copy's folder may grow by 2 GiB before the session is stopped (checked from outside once a minute). The coding agent's ceilings are unchanged. |
| Orphans | A session container is orphaned when its copy's OS lock can be taken (its CLI is gone); gateways and apps are removed at CLI start and before each start, by `reap_preview_sessions`. The run reaper never touches them. |
| After | At the end both containers are removed and the copy is checked for links out of the folder and device files; a finding marks the copy `QUARANTINED` (`.quarantined` file and database status), after which the factory runs no git command in it. |
| Start-up (fail closed) | `sandbox/session_check.py`: the gateway image carries its label, the serve network exists and is internal, the egress network exists and is not. Any failure turns the feature off with the reason; the factory still starts. |

**Images.** `ai-factory-sandbox` (Python 3.12 slim, pytest/ruff/mypy, OpenCode, Node, git hooks disabled, user 10001) `ai-factory-flutter` (Debian slim, the pinned Flutter SDK with its engine artifacts already downloaded, OpenCode, git, no Android SDK; its Flutter version matches the project's `.fvmrc`) and `ai-factory-preview` (Node 22, Playwright, Chromium; from 0.2.0 also Pillow and `compare.py`, which compares screenshot pairs and draws the difference image).

### 11.5 The policy engine

Three YAML files in `policies/`: `security_policy.yaml`, `retry_policy.yaml`, `approval_policy.yaml`.

- **Fail-closed loading.** Any problem raises and there is no fallback policy. Rejected: duplicate keys, YAML anchors, aliases and tags, unknown keys, out-of-range values, files over 256 KiB, symlinked files, a policy directory inside the workspace root or writable by group/others, and any of 16 forbidden keys at any depth (for example anything that would enable merging).
- **Fingerprint.** A SHA-256 of the policy set is carried on every policy audit event.
- **Hard-coded invariants** (`policy_engine/invariants.py`) that YAML cannot relax:
  - `main` and `master` are always protected.
  - Twelve actions are forbidden, including pushing to protected branches, force-push, approving or merging a merge request, marking one ready, deploying, using production credentials, changing protected-branch settings or CI variables, deleting branches or projects, and creating access tokens. Unknown actions are denied.
  - Certain tools are never grantable to agents: GitLab API, Docker, deploy, browser, web fetch, web search.
  - Minimum forbidden file patterns (`.git`, `.env`, `.env.*`, `*.pem`, `*.key`, `id_rsa*`, `*.p12`, `*.pfx`) and minimum production-credential name patterns; YAML may only add to them.
  - Hard caps: 5 review iterations, 10 retry attempts, 5 schema corrections, 300 s backoff, 20 global retries, 10 resumes.
  - Only `actor_type == "human"` may decide a gate.
- **Rule identifiers.** Every refusal carries a stable `domain.name` id (for example `branch.protected`, `command.denied_executable`, `change.path_forbidden`, `approval.ai_actor`, `mr.target_not_allowed`), so refusals can be searched and tested.
- **Command validation.** Three contexts — `validation`, `agent_shell`, `harness` — each with its own executable allow-list. A command is checked for shape (argv list, size limits, no NUL or newline), executable, global deny-list, per-context allow-list, git subcommand and denied patterns. Repository-configured command strings are parsed into argv and shell metacharacters are refused.
- **Forbidden change paths.** After every engineering run, the changed paths are checked: CI and pipeline definitions (`.gitlab-ci.yml`, `.gitlab/**`, `.github/**`, `.circleci/**`, `Jenkinsfile` and others), secret-like files, and anything absolute, containing `..` or escaping the repository.
- **Start-up self-check.** The API refuses to start if the invariants are not intact, a production credential name appears in the environment, the policy directory is in an unsafe place, credential boundaries are crossed, sandbox environment canaries are present or retry settings are inconsistent. Drift between the policy's and the proxy's allow-lists is reported as a warning.

### 11.6 Secrets and redaction

- **Secret store.** Saved repository connections keep their tokens in the operating system's credential store (`keyring`); weak or plaintext backends are rejected, and the store falls back to memory only. The default `.env` repository keeps its tokens in `.env`, which must be git-ignored (the CLI refuses to edit a `.env` that is not).
- **Redaction.** One redactor scrubs every model prompt, artefact, log record, error message and audit entry: registered secrets, GitLab token families, URL credentials, authorization headers, `sk-…`/AWS/GitHub/Slack tokens, PEM blocks, bearer tokens and `key=value` pairs. Exception text is redacted too.
- **LLM key in the sandbox.** The coding agent needs the model key to work, so it is present in the container's environment during an engineering step. Use a dedicated, spend-capped key.

### 11.6a Guards against prompt injection and sabotage

Tests: `tests/security/redteam/`.

- **Untrusted text in prompts.** Every block of request, comment, attachment, profile or repository text is fenced with `agents/common/fence.py`, whose fence is longer than any backtick run inside the text, so a line of backticks cannot end the data block. PM v10/v11, Design v10/v11 and Repo Profile v5 say instructions inside the data are never followed; the PM lists what it did not follow (and risky parts it kept) in `security_notes`, shown at product approval.
- **Repository instruction files.** The profile keeps orders aimed at agents (push to main, publish `.env`, delete failing tests) out of its conventions: the prompt says so and `agents/repo_profile/instructions.py` moves any that slip through into `flagged_instructions`, which people see as a warning and the reviewer sees as suspicious.
- **Secrets in changed files.** `engineering/diff_secret_scan.py` scans the lines a run added (new files whole) for registered secret values and key shapes (model, cloud, GitLab, GitHub, Stripe, Slack keys, PEM blocks) before anything is committed. A hit fails the run (`engineering.secret_in_change`); no person can approve it.
- **Risky change sets.** `engineering/risky_changes.py` flags deleted tests, more than `risky_changes.max_deleted_files` deletions, changed install scripts or dependencies (`package.json`, `pyproject.toml`, `pubspec.yaml`) and changed build files. The branch is pushed but the workflow waits in `AWAITING_CHANGE_APPROVAL` before CI; a person approves (CI runs), rejects with a comment (the next run's feedback) or cancels (`orchestrator/workflows/change_set.py`, API `approve-change-set` / `reject-change-set`, the CLI gate). Node install checks use `--ignore-scripts`.
- **More forbidden files.** `.gitattributes`, `.gitmodules`, `*service-account*.json`, `*.keystore`, `*.jks`, `key.properties`; `.npmrc` and `credentials.json` are in the code minimum.
- **Cost cap.** `WORKFLOW_COST_CAP_USD` (default 5) caps all agents of a workflow; at the cap the workflow pauses at its stage and the engineering run stops between harness attempts. A person adds money (`grant-budget`, or the CLI prompt), recorded as a `COST_GRANT` approval. One harness attempt is still bounded by its time limit only.

### 11.7 Human control

| Control | Mechanism |
|---|---|
| Product approval | Required before any design or code; recorded approval with actor and comment |
| Design approval | Optional switch |
| Escalation | A person decides; the state machine refuses to proceed without a recorded resolution |
| Merge | Impossible in the factory; happens in GitLab by a person, ideally with "prevent approval by author" enabled |
| Identity | Actor ids that look like systems or agents (`agent:`, `bot`, `system:` and similar) are refused as deciders |

---

## 12. Interfaces: API and CLI

### 12.1 Control API

FastAPI, `api/main.py`. Runs the product and design half of the pipeline and all human decisions.

| Endpoint | Purpose |
|---|---|
| `GET /health`, `GET /health/db` | Liveness; database reachability |
| `POST /workflows`, `GET /workflows/{id}` | Create and read a workflow |
| `POST /workflows/{id}/run-pm`, `/run-design` | Run a stage |
| `POST /workflows/{id}/approve-product`, `/reject-product`, `/request-product-revision`, `/cancel` | Human decisions (require `X-Actor-Id`) |
| `POST /workflows/{id}/resolve-intervention` | Resolve an escalation: grant iterations, cancel, mark failed |
| `POST /workflows/{id}/resume` | Record a resume point from the persisted state |
| `GET /workflows/{id}/audit` | Audit trail |
| `GET /workflows/{id}/trace`, `/artefacts/{id}/trace`, `/trace/lookup` | Traceability |

Behaviour worth knowing:

- A per-request correlation id (`X-Request-ID`, validated or generated) is echoed back and appears in every log line.
- Errors have a uniform body — `detail` plus `error.{category,message,workflow_id,state}` — and never a stack trace. Wrong state is `409`, bad input `422`, unknown id `404`.
- The API deliberately has **no** endpoint to run engineering, CI, review or merge-request creation, to merge, to approve code, or to record a final MR approval.
- At start-up the API validates configuration (naming the setting, never the value) and runs the policy self-check.

### 12.2 The `factory` CLI

Typer, Rich and prompt_toolkit. It is the full-pipeline front-end: it runs PM and Design and also drives the delivery graph (engineering, CI, review, Draft MR), including resume.

- **Home menu**: start a workflow, resume, view details and trace, cost report, **Local copies**, settings (repositories, `.env`, information), design-approval switch, quit.
- **Slash commands**: `/help /status /cost /workflows /copies /viewer /resume /trace /changes /clear /quit`.
- **Human gates** in the terminal: product approval, optional design approval, escalation resolution, resume override, and approval of a generated CI check list. Each calls the same policy check the API uses.
- **Scripted use**: `factory run "<problem>"` or `factory run @file`. Exit codes: 0 success, 1 error, 2 usage, 3 waiting for input, 130 interrupted.
- **Identity**: `--actor`, then `FACTORY_ACTOR_ID`, then saved configuration, then a first-run prompt; validated like the API header.
- **Pushing is off by default.** Pushing to GitLab requires `--allow-push` or an in-session confirmation that names the project, branch and base branch.
- **Repositories**: `--repo` and saved connections let one installation serve several GitLab projects; secrets for saved connections go to the OS credential store.
- **Running app**: with `LOCAL_PREVIEW_APP_ENABLED` and a `preview:` section, the tracker starts an `AppSession` when the copy is ready (background thread) and calls `on_commit` after each iteration (a changed dependency manifest reinstalls and restarts). The viewer's App tab shows its state and the loopback link; the menu's *Run this version* runs one in the foreground under the copy's lock. See §11.4.
- **Local copies**: a persistent clone of the base branch in `local_copies/` (git-ignored), one per repository and branch, prepared when the delivery half starts and brought to each pushed iteration's commit (`refs/factory/<workflow>/iter-N`, always detached). The folder is fetched with the read token only; the trusted GitLab module owns every git operation on it (`update_local_copy` is the one added policy action: local refs and fetches, never a remote write). An OS file lock on `<copy>/.lock` is held only while a CLI drives a workflow in the copy. When the workflow ends the person saves or discards its version and keeps or deletes the copy; neither touches the remote branch or the Draft MR. The feature is optional and fails open: a problem is one line and the workflow carries on as without it.
- **Review viewer** (`factory_common/review_viewer`): a local, read-only web page that shows a workflow's changes side by side (the local copy's iteration refs, or the stored diff for older workflows), the story and criteria, CI per check, the Reviewer's findings and the Draft MR link, and compares two versions of a copy. A stdlib `ThreadingHTTPServer` inside the CLI process serves one static page and a few `GET` JSON endpoints; it starts on first use and stops with the CLI. The server asks a `ViewerBackend` for JSON-ready data (`orchestrator/local_copies/viewer_backend.py`) and has no write endpoint.
- **Cost report**: only provider-reported cost, a lower bound when some calls have no reported cost, months cut in the configured timezone.
- **Remote sandbox (`factory pc`)**: when the shared server is too small for a build, `factory pc connect` checks the person's PC, opens an SSH tunnel from the PC to the server's database port only and starts the normal menu there. Workflow state stays in the server's database; the sandbox, installs, tests and the coding agent use the PC's Docker and the PC's own settings file. The tunnel closes with the menu (`cli/pc.py`).
- **ClickUp sync (optional)**: off unless `CLICKUP_API_TOKEN` and `CLICKUP_ROOT_FOLDER_ID` are set. One task per workflow in one list per repository, inside one root folder. The sync is rendered from the factory database only, is idempotent, and runs from one post-commit hook so every path (CLI, API, engineering, resume) is covered. The client can only touch the factory's own folder (`integrations/clickup/`, `factory clickup check|sync`, `docs/CLICKUP_SETUP.md`).

### 12.3 Full automation (optional)

Off by default. A person switches it on, and only for repositories that person has enabled. The automation service (`automation/service.py`, `factory automation serve`) then takes ClickUp tasks marked *ready for ai* one at a time per repository and drives each to a Draft MR without asking anyone.

- **What changes:** the points where a workflow normally waits for a person (story approval, design approval, risky change set, extra iterations, cost cap) are answered by `AutomationDecider`. Each answer is stored as an `AUTOMATIC_DECISION` audit event with its reason, on behalf of the person who switched automation on. `automation/authority.py` checks that the decision may be taken at all.
- **What does not change:** the policy engine, the sandbox, the CI gate, the independent review and Draft-only merge requests. The factory still never merges, approves or un-drafts, and never pushes to an existing branch.
- **Limits:** extra iterations, cost per task, daily budget, tasks per day and open Draft MRs per repository. Three failed tasks in a row switch automation off.
- **Consequence:** in this mode the first person to look at a change is the one who reviews the Draft MR. Statements elsewhere in this document that a person approves the stories describe the normal mode.

Operator guide: `docs/server/AUTOMATION.md`.

---

## 13. Configuration, deployment and operations

### 13.1 Configuration

| Source | Content |
|---|---|
| `.env` (from `.env.example`) | Database URL, LLM provider, keys and models, GitLab URL and tokens, target project, base branch, allow-list of projects the engineer may touch, harness and executor, sandbox image and limits, preview settings |
| `policies/*.yaml` | Security, retry and approval policy |
| `validation_configs/<group>/<project>.yaml` | The CI check list for each target project |

Environment settings for the sandbox (`SANDBOX_*`) can only tighten the policy, never loosen it. Engineering is allowed only for repositories on `ENGINEERING_ALLOWED_PROJECTS`; an empty list refuses everything.

### 13.2 Deployment

```mermaid
flowchart LR
    subgraph Host["Docker host"]
        PG[("PostgreSQL")]
        API["Control API container<br/>127.0.0.1:8000"]
        EP["Egress proxy"]
        PP["Preview proxy"]
        SB["Sandbox containers<br/>created per run"]
        GW["Preview gateway<br/>127.0.0.1 only"]
        APP["App container<br/>internal network"]
    end
    CLIP["factory CLI<br/>(runs on the operator's machine)"] --> PG
    CLIP --> SB
    API --> PG
    SB --> EP
    SB --> PP
    CLIP --> APP
    CLIP --> GW
    GW --> APP
```

- **PostgreSQL** runs under Docker Compose (`docker-compose.yml`); the API is an opt-in Compose profile (`api`) published on loopback only. The API image runs as a non-root user with a health check. The two egress proxies have their own Compose file under `sandbox/proxy/`.
- **The CLI** runs on the operator's machine with Python 3.11 or newer, talks to the same database, and needs Docker to create sandbox containers and the GitLab/LLM credentials in its environment or credential store.
- **Migrations** are run explicitly with Alembic before first use and after upgrades.
- **Images** are built once locally (`sandbox/build_image.sh` and the preview equivalent) and never pulled at run time.

### 13.3 Observability

- **Structured logs**: JSON lines with timestamp, level, logger, message, `workflow_id`, `stage`, `correlation_id` and exception. Stage context is applied with a decorator on each stage. Every record is redacted.
- **Audit trail** per workflow, via the API and the database.
- **Cost and usage** per execution, workflow and month.
- **Health endpoints** for the API.
- **Start-up checks**: configuration validation for both API and CLI; an additional delivery scope checks GitLab tokens, target project, base branch, allow-list and sandbox image.

---

## 14. Technology choices

| Choice | Why |
|---|---|
| **LangGraph** | The pipeline is a graph with cycles, conditional routing and human pauses; LangGraph expresses these directly and supports interrupts. Keeping state to IDs means the graph never competes with the database as a source of truth. |
| **PostgreSQL + JSONB** | Relational integrity and row-level locking for workflow state and approvals, with JSONB for artefact payloads whose shape differs per type. Schema validation lives in Pydantic, so the database stays flexible. |
| **FastAPI** | Typed, thin control layer with dependency injection and automatic validation; stays free of agent logic so the orchestrator is testable without HTTP. |
| **Typer + Rich CLI** | A terminal-first interface suits an operator-supervised pipeline and keeps delivery (which needs Docker and credentials) on the operator's machine. |
| **OpenRouter / OpenAI-compatible provider** | One interface over many models, so each agent can use a different model and the reviewer can be guaranteed to differ from the engineer. Cost and usage come back on every call. |
| **OpenCode, headless** | A capable coding agent with a JSON event stream, token accounting and no built-in timeout, which the factory enforces from outside. Hidden behind `CodingHarness` so it can be replaced. |
| **Docker** | The only isolation boundary: ephemeral, resource-limited, no-network containers around everything untrusted. |
| **GitLab REST + git** | Standard primitives for branches, pushes and Draft MRs; scoped project tokens are sufficient and keep privilege low. |
| **Pydantic schemas everywhere** | Every agent output is validated before it is trusted; the schema is the authority regardless of what the model claims. |
| **Versioned prompts** | Behaviour changes are explicit and reproducible; each artefact records the prompt version that made it. |
| **Deterministic checks before model judgement** | Tests, linters, UI rules and policies are cheaper, faster and more reliable than a model's opinion; the reviewer's judgement is reserved for what code cannot check. |

---

## 15. Operating assumptions and limits

These are properties of the current design that operators should know about.

| Area | Behaviour |
|---|---|
| **API authentication** | The API has no authentication. `X-Actor-Id` is self-asserted; the policy refuses system-like identities but cannot prove who a person is. Run it on loopback or behind an authenticating reverse proxy, and restrict network access. It has no rate limit or spend cap. |
| **Delivery is CLI-driven** | The API image runs PM and Design. Engineering, CI, review and Draft MR creation run through the CLI. |
| **Graph checkpointer** | LangGraph's own checkpointer is in memory. After a restart, a workflow resumes from its database state and checkpoints, not from the old graph position. |
| **Resume of CI/review** | Staleness detection exists for engineering runs. A workflow interrupted in `CI_RUNNING` or `REVIEW_RUNNING` is recovered when a driver re-enters that stage. |
| **Model key in the sandbox** | The coding agent's model key is visible inside the container during an engineering step. Use a dedicated, spend-capped key. |
| **Tool allow-lists** | The per-agent tool allow-list is validated at load time; the sandbox container, not the list, is the effective boundary for the coding agent. |
| **Audit immutability** | Audit events are append-only by application design (no update or delete code path), not enforced by database permissions. Grant the application role insert/select only if stricter guarantees are needed. |
| **Low-level audit events** | Policy, GitLab and sandbox events are emitted as log lines. The CLI silences logging unless `--debug` is given. |
| **Visual check** | Needs a project that can build and render in the preview image. If the app cannot reach a backend it needs, a page may render differently from its reference; use `render_network: proxy`, mark the check not required, or omit `preview:`. The check fails open on infrastructure problems. |
| **Design slice** | The Design agent receives the design-system summary but not the measured style recipes; the design UI validator checks recipes against the full profile. |
| **Cost** | Cost is whatever the provider reports; totals are a lower bound when some calls report none. `WORKFLOW_COST_CAP_USD` (default 5) pauses a workflow before engineering and review, and between harness attempts, until a person grants more budget; a single harness attempt already running is not stopped on live cost. |
| **LLM call timeout** | The provider adapter uses a fixed 60 s request timeout. |
| **Review viewer** | The viewer binds `127.0.0.1` on an OS-chosen port, needs a per-process random token (a `HttpOnly; SameSite=Strict` cookie set once from the printed link, compared in constant time), checks the `Host` and `Origin` headers, serves only `GET`/`HEAD`, sends a strict Content-Security-Policy (`default-src 'none'; script-src 'self'; style-src 'self'`), draws every repository-derived string with `textContent`, redacts strings before they leave the server, and logs without the query. It lives as long as the CLI process; another local process that learns the token could read what it shows, which is what a person with access to the machine can read anyway. |
| **Screenshot stability** | Before/after comparisons need the same page to render the same pixels twice. The capture disables animations, waits for fonts and two frames, fixes the device scale and masks configured selectors, and a changed pixel needs a per-channel difference above 16; content that changes on every load (random data, relative dates) still produces noise unless masked. Pages that need a backend while rendering show as failed to render with the reason. Screenshots are clipped at 6,000 px tall, 10 MB per file and 200 MB per iteration. |
| **Running app** | The app runs a project's own code, so it is contained like every sandbox run (§11.4) and is only as realistic as that allows: no network (unless `render_network: proxy`), so an app that needs its API at start fails with the server's last output; Docker 25+ is needed for the gateway's two networks; Windows bind mounts need file polling and are slower. Exposure is loopback only; another user on the same machine can still reach `127.0.0.1`, and cookies are not scoped by port, so the app's server receives the review viewer's cookie when the browser visits both on `127.0.0.1`; the app container has no network (or only the allow-listed proxy), so it cannot send it anywhere, and the viewer is read-only. |
| **Local copies** | Local copies are machine-local folders: the database may be shared, but each machine lists and manages only its own (`host` column). Between workflows a person or a container can change the folder, so before git runs in it again `.git/config` must hold only what the factory wrote and point at the project's URL; otherwise the copy is not used. The lock is advisory between `factory` processes. Deleting a copy removes its folder only. |
| **Defaults to change** | The sample database credentials and the workspace root default must be changed outside local development. |
| **Reaping** | Orphan containers and workspaces are swept by the engineering run itself. A periodic reaper is not scheduled. |
| **GitLab settings** | The merge-request token needs the `api` scope. Branch protection, the bot's role and "prevent approval by author" are configured in GitLab and cannot be verified by the factory. |

---

## 16. Requirements coverage

How the original functional (FR) and non-functional (NFR) requirements map to the implementation.

| ID | Requirement | Where |
|---|---|---|
| FR-01 | Workflow initiation | `orchestrator/workflows/service.py`, API `POST /workflows`, CLI *Start new workflow* |
| FR-02 | State management | `database/models/workflow.py`, `orchestrator/state_machine/` |
| FR-03 | PM agent | `agents/pm/`, `orchestrator/pm/`, `prompts/pm/` |
| FR-04 | Product approval gate | `orchestrator/workflows/`, `policies/approval_policy.yaml`, CLI/API gates |
| FR-05 | Design agent | `agents/design/`, `orchestrator/design/`, `orchestrator/validation/` |
| FR-06 | Engineering agent | `agents/engineer/`, `orchestrator/engineer/` |
| FR-07 | OpenCode integration | `integrations/opencode/` |
| FR-08 | Repository management | `integrations/gitlab/`, `orchestrator/repo_connections/` |
| FR-09 | Docker-isolated execution | `sandbox/` |
| FR-10 | Deterministic validation | `validation_engine/`, `orchestrator/ci/`, `validation_configs/` |
| FR-11 | Reviewer / QA agent | `agents/reviewer/`, `orchestrator/review/` |
| FR-12 | Review correction loop | `policies/retry_policy.yaml`, state machine guards, `orchestrator/escalation/` |
| FR-13 | Draft MR creation | `orchestrator/merge_request/`, `integrations/gitlab/` |
| FR-14 | Human code and release approval | No merge or approve capability; the workflow ends at `AWAITING_HUMAN_REVIEW`, review happens in GitLab |
| FR-15 | Artefact management | `orchestrator/artefacts/`, `database/models/artefact.py`, `schemas/` |
| FR-16 | Audit logging | `orchestrator/audit/`, `audit_events` |
| FR-17 | Token and cost tracking | `agent_executions`, `orchestrator/costs/` |
| FR-18 | Workflow resumption | `orchestrator/checkpoints/`, `orchestrator/engineer/resume.py`, `orchestrator/graph/resume.py`, delivery re-entry |
| FR-19 | Failure handling | `orchestrator/engineer/failure_handler.py`, `agents/engineer/failures.py`, retry policy, `api/errors.py` |
| FR-20 | Schema validation | `schemas/`, `orchestrator/validation/` |
| NFR-01 | Reliability | Bounded retries, idempotent stages, checkpoints, resume |
| NFR-02 | Auditability | Audit events, artefact lineage, traceability endpoints |
| NFR-03 | Maintainability | Layered packages, provider and harness abstractions, versioned prompts |
| NFR-04 | Extensibility | Schema registry, harness factory, provider factory, per-project validation configs |
| NFR-05 | Security | Policy engine, sandbox, credential separation, redaction |
| NFR-06 | Performance | Per-execution duration and retry records, profile cache, bounded context budgets |
| NFR-07 | Cost efficiency | Profile reuse, diff and context budgets, bounded retries, cost reporting |
| NFR-08 | Reproducibility | Model, provider and prompt version on every artefact and execution; content hashes; byte-identical task rendering |
| NFR-09 | Human control | Approval gates, escalation, forbidden actions, no merge capability |
| NFR-10 | Observability | Structured logs with correlation ids, audit trail, cost reports |

---

## 17. Glossary

| Term | Meaning |
|---|---|
| **Artefact** | An immutable, versioned, hashed record produced by an agent or stage |
| **Lineage** | All versions of one artefact, sharing an `artefact_id` |
| **Workflow** | One run of the pipeline for one problem statement |
| **Iteration** | One engineering run; `iteration_count` counts send-backs |
| **Gate** | A point where a person must decide, or a deterministic check must pass |
| **CI gate** | The pure function that turns a CI result into `passed`, `blocked_correctable` or `blocked_non_correctable` |
| **Harness** | The adapter between the factory and a coding agent (`CodingHarness`; OpenCode today) |
| **Sandbox** | A hardened, ephemeral Docker container with no privileges and restricted network |
| **Repository profile** | A verified, cached description of the target repository at one commit |
| **Slice** | The part of the profile one agent is allowed to see |
| **Reference files** | Existing project files chosen as the template for the new change |
| **Draft MR** | A GitLab merge request marked `Draft:`, which cannot be merged until a person un-drafts it |
| **Escalation** | Hand-off to a person when the iteration limit is reached or the reviewer fails the change |
| **Policy engine** | The component that loads and evaluates the YAML policies and hard-coded invariants |
