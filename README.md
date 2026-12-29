# AI Software Product Factory

An AI-driven, human-supervised software delivery pipeline. You describe a problem; specialised
agents turn it into a user story, a design and a code change, a deterministic CI gate and an
independent AI review check that change, and the result arrives in GitLab as a **Draft merge
request** for a person to review.

Two rules hold everywhere: a human decides at every approval gate, and the factory has no
ability to approve or merge anything. (An optional automation mode, off by default, can answer the
approval gates on behalf of the person who switched it on. It still cannot merge.)

[![Watch the overview video: from a backlog task to a Draft merge request](docs/video/factory-overview.png)](https://github.com/NFahmid/AI-Software-Product-Factory/blob/main/docs/video/factory-overview.mp4)

**[Watch the overview](https://github.com/NFahmid/AI-Software-Product-Factory/blob/main/docs/video/factory-overview.mp4)**
(under 4 minutes, with narration): how a task in ClickUp becomes a Draft merge request in GitLab. The app
shown is a made-up example and its screens are simplified. [Captions](docs/video/factory-overview.srt)

> **Developed at [Greentech Apps Foundation (GTAF)](https://gtaf.org).** Built by
> [Nuren Fahmid](https://github.com/NFahmid) during an internship there. The project belongs to GTAF,
> which agreed to release it as open source. See [About this project](#about-this-project).

> **Before you run it:** the factory runs code written by AI models, calls paid model APIs and pushes
> branches to the GitLab project you connect. Start with a disposable test repository and a
> spend-limited model key, and review every Draft merge request.

## Contents

- [Highlights](#highlights)
- [How it works](#how-it-works)
- [Matching your project's look and conventions](#matching-your-projects-look-and-conventions)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Using the factory](#using-the-factory)
- [Optional components](#optional-components)
- [Testing and development](#testing-and-development)
- [Troubleshooting](#troubleshooting)
- [Security model](#security-model)
- [Repository layout](#repository-layout)
- [Contributing](#contributing)
- [About this project](#about-this-project)
- [License](#license)

## Highlights

- **End-to-end delivery.** Problem statement, Product Manager agent, product approval, Design
  agent, Engineering agent, CI, Reviewer agent, a bounded correction loop and a Draft merge
  request, all driven by one orchestrated workflow with checkpoints.
- **Human in control.** Product approval (and, if you turn it on, design approval) is always an
  explicit decision at a prompt. Nothing is auto-approved, and the final merge happens in GitLab.
- **Deterministic CI is authoritative.** The Reviewer agent only runs after the CI gate has
  passed, and a passing AI review can never override a failing build or test.
- **Isolated code generation.** The Engineering agent (OpenCode) runs in a locked-down Docker
  sandbox: disposable workspace, resource limits, a timeout, no network except an allow-listed
  proxy to the LLM provider, and a read-only `.git`.
- **Show, not only tell.** A request can carry mockups, bug screenshots and text files; the
  agents work from them, and your written words still win (see [Attaching files](#attaching-files)).
- **Native-looking changes.** The factory measures how the target repository is styled and checks
  new UI against it, in the Engineer's sandbox, in CI and, optionally, in rendered screenshots.
- **Full traceability.** Research, opportunity, user story, design, engineering run, commit and
  merge request are linked, so any merge request can be traced back to the problem that started it.
- **Auditable and cost-aware.** Every decision, transition and model call is recorded, with token
  and cost reporting per workflow.

## How it works

```
Problem statement
      |
  Product Manager agent  --->  user story + acceptance criteria
      |
  [ Human: approve / reject / request revision ]
      |
  Design agent  --->  implementation-ready design specification
      |
  ( optional: human design approval )
      |
  Engineering agent (OpenCode, in the Docker sandbox)  --->  commit on an ai-factory/ branch
      |
  CI gate  --->  the repository's own install / lint / test / build checks, plus UI checks
      |
  Reviewer agent  --->  findings against the story, the design and the diff
      |
  Correction loop  --->  back to Engineering with the findings (at most 3 engineering runs)
      |
  Draft GitLab merge request
      |
  [ Human review and merge in GitLab ]
```

- **Product Manager** turns the problem into a user story with acceptance criteria.
- **Design** produces a design specification covering the user journey, components, states,
  interactions, error, empty and loading states, accessibility and acceptance-test scenarios.
- **Engineering** implements the design in a throw-away clone of the repository, runs the
  repository's tests, and pushes a branch whose name starts with `ai-factory/`.
- **CI** runs the checks listed for the repository in a sandbox container. A failing required
  check sends the change back to Engineering.
- **Reviewer** is a separate model that checks the change against the acceptance criteria and the
  design. Blocking findings send the change back; the loop is limited, and when the limit is
  reached the workflow waits for a human decision.
- **Draft merge request** is created with a traceability section listing every artefact the
  change was built from.

Before the PM stage the factory profiles the target repository at its current commit (stack,
layout, features, contracts, commands and style). Every agent of the workflow works from that
same pinned snapshot, so they agree about what the repository contains.

## Matching your project's look and conventions

A change that is functionally right but looks foreign to the product (the browser's default blue
link, a missing page shell, a hand-rolled button next to an existing `Button` component) is a
poor change. The factory therefore treats the project's existing UI as something to **measure and
enforce**, not just describe.

1. **Learn.** For a UI repository the profile includes facts read directly from the code, with no
   model involved: the design tokens the Tailwind configuration and stylesheets define (and
   tokens that point at an undeclared CSS variable, which render as nothing), every utility class
   in use, how each kind of element is styled, the wrapper component most pages use, which
   components exist and how real pages call them. A model then summarises these facts, and every
   claim it makes is checked against the files.
2. **Choose examples.** For each story the factory picks the 3 to 5 existing files closest to it
   (the page being changed, how the project builds the control the story mentions, a typical page,
   the shared layout) and shows them to the agents.
3. **Design against the facts.** The Design agent's output names, for every visible element, the
   existing component or measured style to build it with. A validator checks that every
   component, class and token it names exists, and sends the design back if not.
4. **Build and self-check.** The Engineer receives the same facts and a small checker inside its
   workspace, so it can find violations before it finishes.
5. **Enforce in CI.** The same checker runs on the pushed branch. Serious violations (a colour
   or class the project never uses, a page missing its wrapper, a raw control where a component
   exists, a new dependency or duplicate component) fail CI and go back to the Engineer with the
   fix taken from the project itself.
6. **Look at the result (optional).** For repositories configured with a `preview:` section, the
   changed pages are rendered in a separate sandbox image, screenshotted, and compared with
   existing pages by a vision-capable model. See [Visual check](#visual-check-optional).

The class and token checks assume Tailwind-style utility classes. For other styling approaches the
structural checks (page wrapper, raw controls, dependencies, duplicate components) still apply.

## Architecture

| Component | Responsibility |
|---|---|
| **Orchestrator** (LangGraph) | Workflow graph, state machine, checkpoints, the bounded correction loop |
| **Agents** | PM, Design, Engineering, Reviewer and repository-profile agents; each returns schema-validated artefacts and holds no credentials |
| **Artefact store** (PostgreSQL) | Versioned artefacts with parent/child links, workflow state, audit trail, cost records |
| **GitLab integration** | The only code that holds GitLab tokens: branches, commits, Draft merge requests; never merges or approves |
| **LLM provider layer** | One interface for all models (OpenRouter by default, or any OpenAI-compatible endpoint) |
| **Docker sandbox** | Disposable, resource-limited containers for the coding agent and for CI checks, plus an allow-listing egress proxy |
| **Validation engine** | Runs a repository's configured checks (install, lint, test, build) and records the result |
| **Policy engine** | Loads and enforces the security, retry and approval policies, failing closed |
| **CLI** (`factory`) | The interactive terminal front end: start, approve, watch, resume, cost |
| **Control API** (FastAPI) | Optional HTTP surface for the PM and Design stages, workflow inspection, audit and traceability |

| Layer | Technology |
|---|---|
| Orchestration | LangGraph |
| API | FastAPI, Uvicorn |
| Data and settings | Pydantic v2, pydantic-settings |
| Database | PostgreSQL 16, SQLAlchemy 2, Alembic, psycopg 3 |
| LLM access | OpenRouter or any OpenAI-compatible endpoint |
| Coding agent | OpenCode (headless) |
| Source control | GitLab (python-gitlab) |
| Sandboxing | Docker |
| Terminal UI | Typer, Rich, prompt_toolkit |
| Quality | pytest, Ruff, mypy |

Default models (all configurable): `deepseek/deepseek-v4-pro` for the PM, Design, repository
profile and Reviewer agents, `deepseek/deepseek-v4.1-flash` for the Engineering agent, and
`anthropic/claude-sonnet-5.5` for the optional visual check, which needs a model that can read
images.

## Requirements

| Need | Details |
|---|---|
| Python | 3.11 or newer (3.11, 3.12, 3.13 and 3.14 are verified) |
| Git | Any recent version |
| Docker | Docker Desktop, or Docker Engine with the Compose plugin; the daemon must be running |
| Resources | About 4 GB of memory available to Docker and about 6 GB of free disk space for images and build cache |
| OpenRouter key | From [openrouter.ai](https://openrouter.ai). Use a **dedicated key with a spend limit**: it is present inside the sandbox container while the coding agent runs |
| GitLab project | The repository to work on, and a **bot user** for the factory (see [GitLab bot](#gitlab-bot)). Not needed to try the PM and Design stages |

Platform support:

| Platform | Status |
|---|---|
| Ubuntu 24.04, x86-64 | Verified from a clean machine: install, database, sandbox, proxies, API container, preflight and the test suite |
| Python 3.11, 3.13, 3.14 on Linux | Verified: install, migrations and the core test suites |
| Linux arm64 (the architecture Docker Desktop uses on Apple Silicon) | Verified under emulation: install, tests, and the sandbox image with its arm64 OpenCode binary |
| Windows 11, PowerShell, Docker Desktop | Primary development platform; a clean install was re-verified |
| macOS | Not verified on a Mac. The steps below follow from the Linux and arm64 results; the `/tmp` to `/private/tmp` symlink layout was verified in Linux |

## Installation

The steps are the same on every platform except for the first one (installing prerequisites and
activating the virtual environment). **Run every command from the repository root**: settings are
read from the `.env` in the current directory.

### Install as a package (no clone)

The factory is a normal Python package (Python 3.11+, Docker required). Build the wheel in a
checkout with `python -m build --wheel` (`pip install build`), then in any virtual environment:

```bash
pip install gtaf_product_factory-0.1.0-py3-none-any.whl
factory setup        # creates the settings file, starts PostgreSQL in Docker, runs migrations, builds images
factory              # connect a repository and start working
```

Where its files live (nothing is written into the package folder):

| What | Where |
|---|---|
| Settings file | the first of `$GTAF_FACTORY_ENV`, `./.env`, `<home>/.env` |
| Home (local copies, validation configs) | `$GTAF_FACTORY_HOME`, else your user data folder |
| Personal overrides (bring your own keys) | `$GTAF_FACTORY_USER_ENV`, else `<user config folder>/gtaf-factory/.env`; wins over the shared file |

Inside a source checkout nothing changes: the checkout is the home and `./.env` is the settings file.
`factory setup` starts its own PostgreSQL container (`gtaf-factory-postgres`, port `GTAF_PG_PORT`,
default 5432) unless `DATABASE_URL` already points at one.

**Shared server.** `gtaf_factory/scripts/deploy_wheel.sh user@host` installs the wheel for everyone on
the machine: Python and the virtualenv under `/opt/gtaf-factory`, one shared settings file at
`/etc/gtaf-factory/env` (group `docker`), the home at `/var/lib/gtaf-factory`, and a `factory`
command in `/usr/local/bin` that runs inside the server's capped slice. Run it again to upgrade; the
settings file and the home are kept and migrations run. To stop sharing keys, a person creates their
own personal file (above); nobody else is affected.

### 1. Get the code and install it

**Linux (Debian / Ubuntu)**

```bash
sudo apt-get update
sudo apt-get install -y git python3 python3-venv python3-pip
# Docker Engine with the Compose plugin: https://docs.docker.com/engine/install/
sudo usermod -aG docker "$USER"      # then log out and back in, so docker works without sudo

git clone https://github.com/NFahmid/AI-Software-Product-Factory.git
cd AI-Software-Product-Factory
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

`python3-venv` is a separate package on Debian and Ubuntu; without it `python3 -m venv` fails.
On other distributions install Python 3.11+, Git and Docker Engine with the Compose plugin from
your package manager.

**macOS**

```bash
brew install python@3.12 git
# Install Docker Desktop: https://docs.docker.com/desktop/setup/install/mac-install/

git clone https://github.com/NFahmid/AI-Software-Product-Factory.git
cd AI-Software-Product-Factory
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

The `python3` that ships with macOS is older than 3.11 and cannot be used; call the Homebrew
Python explicitly as shown. Docker Desktop shares your home folder with containers by default, so
set `FACTORY_WORKSPACE_ROOT` (step 4) to a folder inside it.

**Windows (PowerShell)**

Install [Python 3.11+](https://www.python.org/downloads/), [Git](https://git-scm.com/download/win)
and [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/) (WSL 2
backend), then:

```powershell
git clone https://github.com/NFahmid/AI-Software-Product-Factory.git
cd AI-Software-Product-Factory
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # if scripts are blocked: Set-ExecutionPolicy -Scope Process Bypass
pip install -e ".[dev]"
```

If you use WSL instead, clone into the Linux file system (for example `~/`) and not under
`/mnt/c`: the factory refuses to start when its `policies/` folder is writable by group or
others, which is how `/mnt/c` presents files.

The install takes one to four minutes and adds the `factory` command to the virtual environment.
Check it:

```bash
factory --version
```

**Shortcut for steps 2 and 3:** `factory setup` checks Docker (running, enough memory and disk),
creates `.env` from `gtaf_factory/resources/env.example` if it is missing (and un-pins any sandbox image version the
stack registry has moved past), starts PostgreSQL and migrates it, starts the egress proxies and
builds the default sandbox image. It fixes only what is wrong, so running it again changes nothing;
`factory setup --check` reports and changes nothing. You still set the keys and tokens in `.env`
(step 4). The images for a repository's own stacks (Node with npm / pnpm / yarn / bun, Python 3.10
to 3.13, Flutter, Kotlin / Android) are built, after the check list is approved, the first time a
repository that needs them is connected: from 10 to 30 minutes on a new PC (the Flutter and
Android images are about 3 GB each).

### 2. Start PostgreSQL and create the tables

```bash
docker compose up -d
alembic upgrade head          # or: python -m alembic upgrade head
```

This starts PostgreSQL 16 on `127.0.0.1:5432` with the development credentials in
`docker-compose.yml` (user `gtaf`, password `gtaf`, database `gtaf_product_factory`; the port is
published on this machine only). Do not reuse that password anywhere else. The migration reads
`DATABASE_URL` from the environment or from `.env`; its built-in default points at this same
database, so it works before you create `.env` (step 4).

### 3. Build the sandbox image and start the egress proxies

The Engineering agent and the CI checks run in a locked-down container with no network. The
coding agent still has to reach the LLM provider, which it does through a small allow-listing
proxy. A second proxy, used only by the optional visual check, allows the npm registry.

```bash
bash gtaf_factory/sandbox/build_image.sh
docker compose -f gtaf_factory/sandbox/proxy/docker-compose.sandbox-proxy.yml up -d --build
```

On Windows without Git Bash, build the image directly:

```powershell
docker build --build-arg SANDBOX_VERSION=0.5.0 -t ai-factory-sandbox:0.5.0 gtaf_factory/sandbox
docker compose -f gtaf_factory/sandbox/proxy/docker-compose.sandbox-proxy.yml up -d --build
```

The image takes a minute or two to build. Its tag must match `ENGINEERING_SANDBOX_IMAGE` and
`SANDBOX_IMAGE` in `.env` (`0.5.0` in `gtaf_factory/resources/env.example`). The factory does not start the proxies for
you and preflight does not check them: if the proxy is down, the engineering step fails with
"proxy network does not exist".

To use the **running app** of a local copy (see [Running the app](#running-the-app)), also build the
gateway image; `docker compose ... up` above creates the two networks it needs
(`ai-factory-preview-serve-net`, internal, and `ai-factory-preview-gateway-egress`):

```bash
bash gtaf_factory/sandbox/preview_gateway/build_image.sh
```

### 4. Configure `.env`

```bash
cp gtaf_factory/resources/env.example .env   # Windows: Copy-Item gtaf_factory/resources/env.example .env
```

`.env` is git-ignored; never commit it. Open it and set at least the following. Use absolute
paths and `127.0.0.1` rather than `localhost` for the database (on Windows `localhost` can stall
for seconds on every connection because of IPv6).

| Setting | Value |
|---|---|
| `DATABASE_URL` | `postgresql+psycopg://gtaf:gtaf@127.0.0.1:5432/gtaf_product_factory` |
| `OPENROUTER_API_KEY` | Your key. Needed by every agent |
| `GITLAB_URL` | `https://gitlab.com` or your own instance |
| `GITLAB_TARGET_PROJECT` | `group/project` path of the repository to work on |
| `GITLAB_BASE_BRANCH` | The branch work starts from and the Draft MR targets, for example `main`. Required (it is never guessed) and must be a protected branch |
| `ENGINEERING_ALLOWED_PROJECTS` | The same project path; a comma-separated list. Empty means every repository is refused |
| `GITLAB_READ_TOKEN` | Scopes `read_repository` and `read_api` |
| `GITLAB_WRITE_TOKEN` | Scope `write_repository` |
| `GITLAB_MR_TOKEN` | Scope `api` (GitLab has no narrower scope for creating merge requests) |
| `FACTORY_WORKSPACE_ROOT` | An absolute folder Docker can mount, for per-run clones. The default `/tmp/ai-factory-workspaces` suits a single-user Linux machine; on macOS use a folder under your home directory such as `/Users/<you>/ai-factory-workspaces`; on Windows an absolute path like `C:/ai-factory-workspaces` |

Everything else has a safe default and is documented in `gtaf_factory/resources/env.example`.

**To try the factory without GitLab**, set only `DATABASE_URL` and `OPENROUTER_API_KEY`. The PM
and Design stages then run without repository context; Engineering, CI, Review and the merge
request need the GitLab settings.

#### GitLab bot

Create a bot user (the three tokens can be project access tokens or personal access tokens of that
user) and:

- give it the **Developer** role on the target project (preflight refuses Maintainer and Owner);
- protect the base branch and any other long-lived branch such as `dev` or `main` (push: no one,
  or Maintainers);
- turn on "Prevent approval by author" and set a token expiry.

The factory only creates `ai-factory/US-...` branches and **Draft** merge requests. It contains
no code that merges or approves, but the MR token's `api` scope would technically allow it, so the
role and the branch protection above are what enforce that on the GitLab side.

#### Checks for the target repository

CI runs the repository's own checks, listed in
`validation_configs/<group>/<project>.yaml` (the GitLab project path). Add a file for your
project, or connect the repository from the `factory` menu, which profiles it and proposes a check
list for you to approve. The format is described in [Validation configs](#validation-configs).

### 5. Check the setup

```bash
python -m gtaf_factory.scripts.preflight --budget-usd 1
python -m gtaf_factory.policy_engine validate
```

Preflight checks the environment variables, the database migrations, Docker, the sandbox image,
OpenCode inside the image, the three GitLab tokens, the bot's role, the base branch and the branch
rules. It makes no LLM call and changes nothing. Every line should read `PASS`.
Interpreting the output:

- `FAIL environment variables` lists exactly which settings are missing or invalid.
- `FAIL gitlab tokens` means GitLab rejected a token or it lacks a scope.
- `SKIP` means an earlier check failed; fix that one first.
- The "loop limit and budget" line wants an explicit spend cap, which is what `--budget-usd`
  provides for `scripts.run_e2e`; it does not limit the `factory` command.

### 6. Run your first workflow

```bash
factory
```

It should bring up the interactive cli menu, configure the gitlab repository. A gitlab bot account is required to be setup to the target repo, add the bot account to your target repo and set the access token to that bot repo in the .env of this project.

### Stopping and cleaning up

```bash
docker compose --profile api down                                           # database and API
docker compose -f gtaf_factory/sandbox/proxy/docker-compose.sandbox-proxy.yml down       # proxies
```

Add `-v` to the first command to also delete the database volume.

## Configuration

Settings come from environment variables or `.env`. The ones you are most likely to change:

| Area | Settings |
|---|---|
| Models | `LLM_MODEL`, `LLM_FALLBACK_MODELS`, `REVIEWER_LLM_MODEL`, `OPENCODE_MODEL`, `VISUAL_REVIEW_MODEL` |
| Reviewer independence | `REVIEWER_INDEPENDENCE_POLICY`: `require_different` (default) refuses to review with the same model that wrote the code |
| Reviewer endpoint | `REVIEWER_LLM_PROVIDER`, `REVIEWER_LLM_API_KEY`, `REVIEWER_LLM_BASE_URL` for a separate provider or any OpenAI-compatible endpoint |
| Sandbox | `SANDBOX_MEMORY`, `SANDBOX_CPUS`, `SANDBOX_TIMEOUT_SECONDS`, `SANDBOX_MAX_WORKSPACE_BYTES` (each can only tighten the policy limits) |
| Context size | `ENGINEER_CONTEXT_TOTAL_MAX_CHARS` and the per-section `ENGINEER_CONTEXT_*` budgets |
| Repository profile | `REPO_PROFILE_ENABLED` |
| Visual check | `UI_PREVIEW_ENABLED`, `PREVIEW_SANDBOX_IMAGE`, `PREVIEW_PROXY_NETWORK`, `PREVIEW_PROXY_URL`, `PREVIEW_EGRESS_ALLOWLIST`, `UI_PREVIEW_REPORT_DIR` |
| Running app | `LOCAL_PREVIEW_APP_ENABLED` (default `false`), `PREVIEW_SESSION_MAX_SECONDS`, `PREVIEW_SESSION_IDLE_SECONDS`, `PREVIEW_GATEWAY_IMAGE`, `PREVIEW_SERVE_NETWORK`, `PREVIEW_GATEWAY_EGRESS_NETWORK` |
| Credentials store | `FACTORY_SECRET_STORE=memory` keeps saved repository credentials in memory only |
| Spending | `WORKFLOW_COST_CAP_USD` (default `5`; `0` = no cap): most one workflow may spend on models before a person must add more |
| ClickUp | `CLICKUP_ENABLED=false` turns the ClickUp sync off without removing the token |
| Network outages | `NETWORK_WAIT_ENABLED` (default `true`), `NETWORK_WAIT_BASE_SECONDS`, `NETWORK_WAIT_MAX_DELAY_SECONDS`, `NETWORK_WAIT_MAX_TOTAL_SECONDS` (0 = wait as long as it takes), `NETWORK_PROBE_HOSTS` |

### Policies

Behaviour that must not depend on a prompt lives in YAML under `policies/` and is loaded and
enforced in code. The factory refuses to start if a policy file is invalid or its directory is
writable by group or others.

| File | Controls |
|---|---|
| `security_policy.yaml` | Protected branches and the `ai-factory/` branch prefix, allowed commands per context, sandbox limits and network rules, forbidden file patterns and change paths, credential scoping |
| `retry_policy.yaml` | Timeouts, retry limits and the correction-loop limit (`max_engineering_iterations: 3`) |
| `approval_policy.yaml` | Which human decisions each approval gate accepts and when a comment is required |

Five rules are hard-coded and cannot be relaxed by configuration: no push to `main` or `master`,
no merge-request approval, no merge, no production deployment, no production credentials.

### Validation configs

`validation_configs/<group>/<project>.yaml` lists the commands CI runs for a repository, each as
one simple command (no shell syntax):

```yaml
version: 1
stop_on_failure: false

checks:
  - name: lint
    command: ruff check .
    timeout_seconds: 120
  - name: test
    command: pytest -q -p no:cacheprovider
    required: true                # the default
    timeout_seconds: 300
    working_directory: .          # relative to the repository root
    kind: test                    # install | lint | test | build | other
```

The sandbox image carries Python (with pytest, Ruff and mypy) and Node.js, and has no network, so
a check that downloads dependencies cannot run there. For a JavaScript project with
dependency-free modules, `node --test` works. Check names, the allowed executables and the timeout
ceiling (600 seconds by default) are enforced when the file is loaded; an invalid file stops the
run instead of being guessed around.

**Flutter and Dart repositories** run in their own image, which has the Flutter SDK (build it once
with `bash gtaf_factory/sandbox/bundles/dart-flutter/build_image.sh`; it needs about 3 GB). The repository's config names it
with `image: ai-factory-flutter:0.2.0` and starts with an `install` check
(`flutter pub get`, `network: proxy`) that fetches the packages through the install proxy, so
`pub.dev` must be in `PREVIEW_EGRESS_ALLOWLIST` (it is by default). Analysis and tests then run
offline. A drafted check list for a Flutter repository looks like that. The reference is in
`docs/validation-engine.md`.

## Using the factory

### The `factory` command

```bash
factory                                       # the interactive menu
factory run "<problem>" --actor you@example.com
factory run "<problem>" --actor you@example.com --allow-push
factory run "<problem>" --attach mockup:home.png --attach notes.md
factory --help
```

| Option | Meaning |
|---|---|
| `--actor` | Who you are; recorded on every decision (or set `FACTORY_ACTOR_ID`) |
| `--attach` | `factory run` only, repeatable: a file to go with the request; see [Attaching files](#attaching-files) |
| `--allow-push` | Also run Engineering, CI, Review and create the Draft MR. Without it a run is a dry run: everything except the push |
| `--repo` | Work on a saved repository connection (its name or `group/project`), or `default` for the `.env` repository |
| `--local-fixture` | Work on a local bare repository instead of GitLab |
| `--plain` | No colour, animation or symbols |
| `--debug` | Show tracebacks and full error details |
| `--discard-version` | `factory run` only: discard the workflow's local version when it ends (see [Local copies](#local-copies)) |
| `--delete-local-copy` | `factory run` only: delete the workflow's local copy when it ends |
| `--run-app` | Run the project's app while the agents work, in a scripted (non-interactive) session too; see [Running the app](#running-the-app) |

The menu lets you start a workflow, resume one that is in progress, view a workflow with its
traceability chain, see the cost report (this month and all time), manage your **local copies**,
open the settings and information screen (including whether this session may push), and switch
**design approval** on or off.

What a run looks like:

1. The PM agent writes a user story; you **approve, reject or request a revision**.
2. The Design agent follows and its design is shown in full. With design approval on, you also
   approve, reject or send it back with a comment before implementation starts.
3. Without `--allow-push` the workflow stops after Design and nothing is pushed.
4. With push on, Engineering, CI, the Reviewer and the bounded correction loop lead to a Draft
   merge request on an `ai-factory/US-...` branch. You review and merge it in GitLab.
5. Pressing Ctrl+C asks whether to stop and leave the workflow resumable.

Saved repository connections keep their credentials in your operating system's credential store
(Keychain on macOS, Credential Manager on Windows, a Secret Service keyring such as GNOME Keyring
on Linux). On a machine without one, such as a server or container, the factory keeps them in
memory for the session only; put the tokens in `.env` or install a keyring to persist them.

### Attaching files

A request can carry files: PNG, JPEG or WebP images and `.txt` or `.md` text. Give them with
`--attach` on `factory run`, or answer the file question on the **New workflow** screen (an empty
answer skips it; `clear` removes what you added). Say what a file is by prefixing the path:
`mockup:` (how it should look), `bug:` (what is wrong now) or `reference:` (anything else, the
default).

Each image is **described in words before the workflow is created** (by `VISUAL_REVIEW_MODEL`,
which costs money): on the screen you accept the text, edit it or cancel; if it fails you can try
again, continue without it or cancel. `factory run` prints each description and creates nothing
if one fails. What it cost appears in the workflow's cost report; if you cancel, it is shown on
screen only.

The **product and design agents** read the files: a text file as it is, an image through its
description. They treat them as part of your request, not as instructions; a mockup shows how the
requested change should look and never widens it, a bug screenshot is never the target, and where
a file disagrees with what you wrote, your words win and the story asks you. The approval screens
list the files.

The **coding agent** gets the files themselves, attached to its session in the sandbox (the
configured `OPENCODE_MODEL` must accept images), with copies in `.ai-factory/attachments/` that
git ignores and that are removed after each run. They are for reference: a change that contains an
exact copy of one is refused before anything is committed.

The **reviewer** gets the same text and descriptions, to understand what was asked; a file alone
never makes a change fail review. When the factory previews the changed screens (see the visual
check), up to 3 mockup images are compared with them in an extra vision-model call, which costs
money on each round. Its findings are **advisory only** and never block. The merge request lists
each file's name, purpose and hash, never its contents, and says when a mockup was not compared
with any screen.

Files go to the model provider, and images cannot be checked for secrets, so attach nothing
private. Secret-looking strings in text files and descriptions are masked.

At most 5 files, 4 MB per image and 40 kB for all text files together
(`ATTACHMENT_MAX_FILES`, `ATTACHMENT_MAX_IMAGE_BYTES`, `ATTACHMENT_MAX_TEXT_BYTES`); anything
over a limit is refused. A description is at most 4,000 characters (`ATTACHMENT_MAX_NOTES_CHARS`).
An image that is cut off or half-saved is refused too, because it would fail the coding run later;
damage inside a complete file is not detected. With `factory pc` the paths are on your PC; over
ssh on the server, copy the files there first.

The files are stored in the factory's database, which needs the current migrations
(`alembic upgrade head`), and are removed when the workflow is deleted. They cannot be added or
changed after the workflow is created.

### Local copies

When a workflow reaches Engineering, the factory keeps a **local copy** of the repository's base
branch in `local_copies/` (inside the factory folder, ignored by git). After every pushed
engineering iteration it fetches that iteration's commit into the copy and checks it out, so when
the workflow ends you have a folder at exactly the commit that was reviewed: open it in your IDE
and run it yourself.

- **One copy per repository and base branch**, shared by its workflows. While a `factory` process
  is driving a workflow in a copy it holds a lock on it; another workflow on the same repository
  is told which one and carries on without a copy.
- **One version per workflow.** A version is the workflow's branch kept as local git refs
  (`refs/factory/<workflow>/iter-N`), plus a change report. The working tree is always a detached
  checkout; the factory creates no branches.
- **When the workflow ends** you choose *save* or *discard* the version, then *keep* or *delete*
  the copy. Without a terminal (`factory run`) the version is saved and the copy kept, unless you
  pass `--discard-version` / `--delete-local-copy`. Discarding and deleting only remove local
  files and refs: **the remote branch and the Draft MR are never touched**.
- **Main menu → Local copies** (or `/copies`) lists the copies with their size, versions and
  whether one is in use or missing. For a copy you can update it, open its folder, see its
  versions, discard your edits or delete it; for a version you can see its details, check it out
  into the folder, delete it or open its Draft MR. *Clean up* forgets copies whose folder was
  removed by hand.
- **Your edits are safe.** If you edit files in a copy, the factory asks before touching them
  (keep your edits and skip the copy for this run, or discard them) and never overwrites them
  silently.
- **Safe by construction.** Copies are fetched with the read token only (never stored in the
  copy), nothing is ever pushed from them, git hooks are disabled, `.git/config` is checked
  before each use, and a problem with a copy never stops a workflow: it is reported in one line.

#### The review viewer

While the agents work, and afterwards, you can review a workflow the way you would review a merge
request, in your browser. The first time a workflow's first iteration reaches its local copy the
factory opens the **review viewer** and prints its link; you can open it any time with `/viewer`
(or `/viewer <id>`), from a workflow's screen (*Open in the review viewer*) or from *Local copies →
Versions*.

- **Changes side by side**: every changed file of an iteration with line numbers, against the base
  branch or against the previous iteration (`j` / `k` move between files), taken from the local
  copy; workflows from before local copies show the stored diff instead.
- **The context to judge them by**: the story and acceptance criteria (each with the Reviewer's
  verdict), the CI result per check, the Reviewer's decision and findings, and the Draft MR link.
- **It follows the workflow**: the page polls every few seconds and updates when a new iteration,
  CI result or review appears.
- **Compare two versions** of one copy from *Local copies → Versions → Compare with another
  version*, including the last screenshots of each.
- **Before / after screenshots** of the pages an iteration changed (needs a `preview:` section,
  see [Visual check](#visual-check-optional)): for each affected page and screen size you see
  the page before the change, after it, and a difference image with the share of pixels that
  changed, side by side or as a slider. A new page is shown as *New page*; a page that stopped
  rendering is shown with its "before" and what went wrong. They are taken in the background
  while CI and the review run, and never affect them.
- **Read-only and local.** The page is served by the `factory` process itself, on `127.0.0.1` and a
  random port, behind a one-time token in the link; it has no button that changes anything, only
  `GET` requests exist, and it stops when the CLI exits. Its **App** tab shows the running app
  (state, link, reason when it failed), see [Running the app](#running-the-app).

#### Running the app

With `LOCAL_PREVIEW_APP_ENABLED=true`, a project whose validation config has a `preview:` section
(see [Visual check](#visual-check-optional)) runs **its own dev server from the local copy, in the
sandbox, while the agents work**, and you open it in your browser at `http://127.0.0.1:<port>`. Edits
an iteration makes show up by hot reload; a changed dependency manifest (`package.json`, a lock file)
reinstalls and restarts it. From *Local copies → Versions → Run this version* you can run any saved
version the same way (it is checked out first; *Stop the app* ends it).

What to know:

- **It needs three things:** the gateway image (`gtaf_factory/sandbox/preview_gateway/build_image.sh`), the two
  compose networks (`docker compose -f gtaf_factory/sandbox/proxy/docker-compose.sandbox-proxy.yml up -d`), and
  Docker 25 or newer (more than one `--network` on `docker create`). When one is missing the factory
  says so once and the feature stays off; nothing else is affected. Interactive sessions start the
  app by themselves, scripted ones only with `--run-app`.
- **The app cannot reach anything.** It runs in the preview image on an internal network with no
  route out (`render_network: proxy` lets it use the same npm-registry-only proxy as the visual
  check, plus whatever you put in `PREVIEW_EGRESS_ALLOWLIST`), as a non-root user, with `.git`
  read-only and no secrets. Only the copy's `repo/` folder is mounted.
- **Only you can open it.** A small gateway container forwards one port, bound to `127.0.0.1`, to
  the app; the app container publishes nothing. The page of the review viewer links to it.
- **It stops by itself** when the delivery ends, when the CLI exits, after
  `PREVIEW_SESSION_IDLE_SECONDS` (default 900) with no browser connected, and at
  `PREVIEW_SESSION_MAX_SECONDS` (default 7200, at most 28800). Containers left by a crashed CLI are
  removed at the next start.
- **The dev server must listen on all interfaces** inside its container (Next.js does by default; for
  Vite use `--host`). `HOST`, `HOSTNAME`, `PORT` and file polling (`WATCHPACK_POLLING`,
  `CHOKIDAR_USEPOLLING`) are set for it; Windows bind mounts deliver no file events, so polling is
  what makes hot reload work there.
- **Installs on Windows are slower** (a bind mount is about three times slower than a Linux path; the
  first start of a big project can take several minutes). Dependencies are installed once and again
  only when a manifest changes.
- **A copy the app left unsafe is quarantined.** After the app stops the factory checks the copy for
  links pointing out of the folder and device files; if it finds one the copy is marked
  *quarantined*, the factory runs no git command in it, and you delete it from the Local copies menu.

Settings (all optional, in `.env`): `LOCAL_COPY_ENABLED` (default `true`), `LOCAL_COPY_ROOT`
(default `local_copies`, relative to the factory folder) and `LOCAL_COPY_SOFT_LIMIT_GB` (default
`5`, only warns). The feature turns itself off, and says why, if the root is not git-ignored,
overlaps `FACTORY_WORKSPACE_ROOT` or the policy directory, or is a symbolic link. Copies live on
the machine that made them; with a shared database each machine lists only its own.

### Control API (optional)

The FastAPI service covers the PM and Design stages, workflow inspection, the audit trail and
traceability. It cannot run Engineering, CI, Review or the Draft MR: those start sandbox
containers and run from the `factory` command on a machine with Docker.

```bash
docker compose up -d postgres
docker compose --profile api build
docker compose --profile api run --rm api alembic upgrade head     # once, and after upgrades
docker compose --profile api up -d api

curl http://127.0.0.1:8000/health            # {"status":"ok"}
curl http://127.0.0.1:8000/health/db         # {"status":"ok","database":"reachable"}
docker compose --profile api logs -f api     # structured JSON logs
```

The container runs as an unprivileged user, has a healthcheck and publishes its port on
`127.0.0.1` only. Interactive documentation is at <http://127.0.0.1:8000/docs>. Without Docker:

```bash
python -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```

| Method and path | Purpose |
|---|---|
| `POST /workflows` | Create a workflow |
| `GET /workflows/{id}` | Inspect a workflow |
| `POST /workflows/{id}/run-pm` | Run the Product Manager agent |
| `POST /workflows/{id}/approve-product`, `reject-product`, `request-product-revision` | Decide the product gate |
| `POST /workflows/{id}/run-design` | Run the Design agent |
| `POST /workflows/{id}/resume`, `cancel`, `resolve-intervention` | Resume, cancel or unblock a workflow |
| `GET /workflows/{id}/audit` | The workflow's audit history |
| `GET /workflows/{id}/trace`, `GET /artefacts/{id}/trace`, `GET /trace/lookup` | Traceability, including lookup by commit or merge request |
| `GET /health`, `GET /health/db` | Liveness and database reachability |

The API refuses to start when the security policy or the configuration is invalid (for example
without `OPENROUTER_API_KEY`); the reason is in the container log.

**The API has no authentication.** The `X-Actor-Id` header on the approval endpoints is a name the
caller types. Keep it on your own machine or a private network, or put an authenticating proxy
in front of it.

### End-to-end script

`python -m gtaf_factory.scripts.run_e2e` drives one real workflow from a problem statement to a Draft merge
request, with an enforced spend cap (`--budget-usd`), a model guard and the same human gates. It
stops at the human review and never approves, rejects or merges.

### When a server runs out of memory

If the factory runs on a small server and a build or test run is stopped for lack of memory (the watchdog stops the
factory's containers when free memory runs low), move the run to your own PC. Install the
same factory version on the PC, run `factory setup` there, then:

```bash
factory pc check ubuntu@<server>        # Docker, memory, disk and SSH on this PC
factory pc connect ubuntu@<server> --actor <your-name> --allow-push
```

`connect` repeats the checks, asks you to confirm that Docker is installed and running with enough
memory and disk, opens an SSH tunnel from your PC to the server's database (only that port, only
from your PC) and starts the normal menu. Resume the workflow from there: its state is in the
server's database, and the sandbox, installs, tests and builds run in your PC's Docker. Your PC's
settings file supplies the model key and the GitLab tokens. Close the menu and the tunnel closes.
Do not run the same workflow on the server and on the PC at the same time.

## Optional components

### Visual check (optional)

For UI repositories the factory can render the pages a change touches and compare them with
existing pages. Enable it per repository by adding a `preview:` section to its validation config:

```yaml
preview:
  install: npm ci --ignore-scripts --no-audit --no-fund   # runs through the preview proxy
  start: npx next dev -p 3000                              # started inside the capture container
  port: 3000
  ready_path: /
  route_params: {bookId: "1"}      # values for dynamic route segments
  viewports: [[375, 812], [1280, 800]]
  env: {}                          # non-secret, UPPER_CASE names
  render_network: none             # "proxy" if the app calls an API while rendering
  vision: true                     # one vision-model call per CI iteration
  required: true                   # false: findings only inform the Reviewer
```

Build the preview image (Node, npm, Chromium; about 2 GB and several minutes) and make sure the
proxies from step 3 are running:

```bash
bash gtaf_factory/sandbox/preview/build_image.sh
# Windows without Git Bash:
# docker build --build-arg PREVIEW_VERSION=0.2.0 -t ai-factory-preview:0.2.0 gtaf_factory/sandbox/preview
```

Dependencies are installed through the preview proxy, which only allows `registry.npmjs.org`
(set `PREVIEW_EGRESS_ALLOWLIST` to add hosts); pages are then rendered and screenshotted with no
network. The check records whether each page renders, console errors, horizontal overflow on a
phone-sized screen, and whether colours come from the palette, and a vision model compares the
changed page with an existing one. With `vision: true`, a request that has
[mockups attached](#attaching-files) gets a second vision call per iteration that compares the
changed screens with them (up to 3 mockups, 8 pictures in all); what it finds (`VIS-11`) never
blocks. If the project cannot be rendered at all (the install fails
or the server never starts) the check is skipped and says why. Screenshots are kept under `reports/visual/<workflow>/iteration-<n>/`. A vision call typically costs a couple of
cents; the model is set with `VISUAL_REVIEW_MODEL` and must be able to read images.

Pages that need a backend while rendering (for example a Next.js page that fetches data in
`getStaticProps`) cannot reach it with the default `render_network: none`, and the check reports
them as not rendering. For such repositories give the server what it needs through `env` (the
API base URL), set `render_network: proxy` and add the API host to `PREVIEW_EGRESS_ALLOWLIST`, or
set `required: false` so the findings inform the Reviewer without blocking a change.

This image has been verified on x86-64 Linux; it has not been verified on arm64.

#### Before/after screenshots

The same `preview:` section also drives the **before/after screenshots** in the review viewer
(see [Local copies](#local-copies)). They use image `ai-factory-preview:0.2.0` or newer (it adds
a comparison script; rebuild the image if you built 0.1.0) and these optional settings:

```yaml
preview:
  mask: [".clock", "#random-id"]   # CSS selectors painted over, so a clock or random data
                                    # does not show up as a difference
  max_routes: 5                     # most changed pages captured per iteration (the rest are listed)
  describe: false                   # true: a vision model writes a short "what changed" per page
```

Pages are captured in a disposable checkout (your local copy's folder is never switched to the
baseline), with animations disabled and fonts loaded, so the same page renders the same pixels
twice. "Before" screenshots are cached per baseline commit and reused by later iterations. A
dynamic route such as `/books/[bookId]` needs a value in `route_params`, otherwise it is listed
as not captured. With `describe: true` each iteration costs one vision-model call per four
changed pages, recorded like every other agent run; without it no model is called.

### ClickUp backlog sync (optional)

The factory can keep one ClickUp task per workflow, in one list per repository, inside a folder you
choose. It is off until `CLICKUP_API_TOKEN` and `CLICKUP_ROOT_FOLDER_ID` are set;
`CLICKUP_ENABLED=false` switches it off again without removing the token. The client can only touch
that folder. Setup steps: `docs/CLICKUP_SETUP.md`.

```bash
factory clickup check     # settings and access to the folder
factory clickup sync      # bring every workflow's task up to date
```

### Full automation (optional)

With the main-menu switch **Full automation** on, the factory takes ClickUp backlog tasks marked
`ready for ai` (one "Backlog" list per enabled repository) one by one and runs each to a Draft MR
without asking anyone. It approves the stories, the design and risky change sets, grants extra
runs and retries failures by itself, on behalf of the person who turned it on. Every such decision
is in the audit trail and in the MR description. Limits (budget per task and per day, open Draft
MRs per repository, a fail-safe after failures in a row) end a task as failed instead of waiting.
It never merges. Switched off, nothing changes: people run and decide workflows by hand.

```bash
factory automation status                     # on/off, the service, today's spend, open tasks
factory automation link-backlog <repo>        # create or adopt the repository's Backlog list
factory automation enable-repo <repo> --actor "<your name>"
factory automation enable-repo --all --actor "<your name>"   # every repository, backlog lists included
factory automation on --actor "<your name>"   # asks first; the menu has the same switch
factory automation log                        # every decision taken on someone's behalf
factory automation serve                      # the service (systemd: gtaf-factory-automation)
```

It is meant for a dedicated machine (`gtaf_factory/scripts/server/provision_vm.sh`). Setup and
operation: `docs/server/AUTOMATION.md`.

## Testing and development

```bash
python -m pytest -m "not integration and not docker and not docker_proxy and not opencode and not live_llm and not e2e" --ignore=tests/e2e
ruff check .
```

- The suite needs the PostgreSQL container from step 2 and runs for about 25 minutes. Run it
  **before creating `.env`**, or with a `.env` that has no GitLab settings: some CLI tests read
  that file and, with GitLab settings present, contact the configured project.
- **Keep the marker filter.** The `integration`, `docker`, `docker_proxy`, `opencode`, `live_llm`
  and `e2e` suites talk to a real GitLab project, Docker or a paid model. With real tokens in
  `.env`, an unfiltered run pushes branches and opens merge requests on that project. Each of
  those suites is opt-in; the markers are listed in `pyproject.toml`.
- Test-suite requirements beyond Python: `git` must be installed, and the repository's
  `policies/` folder must not be writable by group or others.
- Format the files you change with `ruff format <file>`. Ruff and mypy settings live in
  `pyproject.toml`.
- CI (`.github/workflows/ci.yml` and `.gitlab-ci.yml`) runs ruff, the format check, mypy and this
  unit suite on every pull or merge request. Development conventions: `CONTRIBUTING.md`.

## When the network drops

A workflow runs for many minutes and uses the network all the time (the model, GitLab, package
registries). If the computer's connection is lost for a while, the workflow does not fail: it
**pauses**, tells you ("Network lost during ... Paused: waiting for the connection."), checks again
after 2 s, 4 s, 8 s, ... (never more than `NETWORK_WAIT_MAX_DELAY_SECONDS`, 60 s by default) and,
as soon as the connection is back, repeats the call that failed and carries on ("Network is back
after 1m 12s. Continuing."). The waiting attempts are not counted against the retry limits, so a long
outage cannot use up a stage's retries.

How it decides: after a call fails in a way a lost connection can cause (the model or GitLab could
not be reached, a timeout, a stalled download), the factory checks whether the machine can reach
the internet at all (a TCP connection to the model host and the GitLab host, plus any in
`NETWORK_PROBE_HOSTS`; one reachable host is enough). If it can, the failure is handled exactly as
before: a wrong token or a rejected request is not a network problem and is not waited for.

It applies to the model calls of every agent, GitLab (the API and `git`), the engineering step
(including the coding agent's own model calls), and the dependency install of the CI step. The
workflow keeps its state while it waits (it is not written as paused in the database); the pause and
the resume are recorded in the audit trail of the engineering run (`network_lost`,
`network_restored`). Press Ctrl+C to stop waiting. Set `NETWORK_WAIT_MAX_TOTAL_SECONDS` to give up
after a fixed time, or `NETWORK_WAIT_ENABLED=false` to switch it off.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `python3 -m venv` fails on Ubuntu or Debian | Install the `python3-venv` package |
| `gtaf_factory/sandbox/build_image.sh: Permission denied` | The scripts are not marked executable; run them as `bash gtaf_factory/sandbox/build_image.sh` |
| `permission denied` talking to the Docker daemon (Linux) | Add your user to the `docker` group and log in again, or use `sudo` |
| Docker commands fail with "cannot connect to the daemon" | Start Docker Desktop or the Docker service first |
| The CLI or tests hang on database connections (Windows) | `DATABASE_URL` uses `localhost`; use `127.0.0.1` |
| `The configuration is not valid for this step` | Fix the settings named in the details. If you did set them, run the command from the repository root: `.env` is read from the current directory |
| `factory: Who are you?` | Give `--actor you@example.com` or set `FACTORY_ACTOR_ID` |
| Engineering fails with "proxy network does not exist" | Start the egress proxies (installation step 3) |
| Preflight: "sandbox image ... missing" | The tag in `.env` does not match the image you built. Build `0.5.0` and keep `gtaf_factory/resources/env.example`'s `ENGINEERING_SANDBOX_IMAGE` and `SANDBOX_IMAGE`; a `.env` without them falls back to an older built-in tag |
| `policy directory ... is group- or world-writable` | Run `chmod -R go-w policies`, and do not keep the checkout on a shared or `/mnt/c` mount |
| Preflight: "GitLab rejected the credential" | A token is wrong, expired or lacks its scope (see the table in step 4) |
| Preflight: bot role | The bot must be Developer (access level 30), not Maintainer or Owner |
| Engineering refuses the repository | The project is not in `ENGINEERING_ALLOWED_PROJECTS`, or its base branch is not protected |
| `GIT_CONFLICT / BRANCH_EXISTS` | An `ai-factory/...` branch for that story title already exists; a person decides whether to remove it |
| Saved repository credentials are gone after restarting | No OS credential store was available (typical on servers and containers); they are kept in memory only. Use `.env` or install a keyring |
| "The running app is not available: the gateway image ... is not built" (or "the network ... does not exist") | Build `gtaf_factory/sandbox/preview_gateway/build_image.sh` and run `docker compose -f gtaf_factory/sandbox/proxy/docker-compose.sandbox-proxy.yml up -d`; the app needs both (see [Running the app](#running-the-app)) |
| The app "did not answer within 300 s" | The dev server did not start: the message ends with its last output. Check the `preview.start` command, that it listens on all interfaces, and that an API it needs at start is reachable (`render_network: proxy`) |
| The visual check reports a page "did not render (HTTP 500)" | The page needs something the preview cannot reach, usually an API. Configure `env` and `render_network: proxy` (see [Visual check](#visual-check-optional)), set `required: false` so it does not block, or remove the `preview:` section for that repository |

## Security model

- **Humans decide.** Only a human actor can pass an approval gate; this is enforced in code. The one
  exception is [full automation](#full-automation-optional), which a person must switch on and which
  records every decision it takes on that person's behalf.
- **No merge capability.** The factory creates `ai-factory/US-...` branches and Draft merge
  requests. It never pushes to a protected branch and has no code path that approves or merges.
- **Least privilege for credentials.** Only the GitLab integration holds GitLab tokens; agents
  hold none. The model key is held by the LLM client and, during an engineering step, passed to
  the sandbox container. Secrets are redacted from logs, stored artefacts and prompts.
- **Sandboxed execution.** The coding agent and CI checks run in containers with a disposable
  workspace, memory, CPU and process limits, a timeout, a read-only `.git`, forbidden file
  patterns, and no network except the allow-listed proxy. The model key is visible inside the
  container while the coding agent runs, so use a dedicated, spend-limited key.
- **The running app is contained.** The project's dev server runs in a container with no route out,
  a read-only `.git`, no secrets and only its copy's folder mounted; the one port that reaches it is
  published by a separate fixed gateway container, on `127.0.0.1` only, and is refused if Docker
  reports any other address. The coding agent and CI never get these mounts or ports.
- **Fail closed.** Invalid policy, invalid validation config or missing approvals stop the run;
  they are not worked around.
- **Audit everything.** State transitions, approvals, model calls and gate decisions are recorded
  in the database, and each merge request lists the artefacts it was built from.
- **Protect the GitLab side too.** Use a bot with the Developer role, protected base branches and
  "Prevent approval by author"; these are what ultimately stop a merge by anyone but a person.

## Repository layout

```
.
├── gtaf_factory/        The installable package (everything below lives inside it)
│   ├── agents/          PM, Design, Engineering, Reviewer, repository-profile and visual-review agents
│   ├── api/             FastAPI control API
│   ├── cli/             The interactive `factory` command
│   ├── database/        SQLAlchemy models, session handling and Alembic migrations
│   ├── device_testing/  Device/emulator test layer for mobile repositories
│   ├── engineering/     Delivery pipeline wiring, local fixtures, bot access check
│   ├── evals/           Evaluation harness and datasets
│   ├── factory_common/  Shared utilities: redaction, logging, secret store, the UI check, home/paths
│   ├── integrations/    GitLab, ClickUp, LLM providers and the OpenCode adapter
│   ├── orchestrator/    Workflow graph, state machine and services
│   ├── policies/        security_policy.yaml, retry_policy.yaml, approval_policy.yaml
│   ├── policy_engine/   Loads and enforces the policies
│   ├── prompts/         Versioned agent prompts
│   ├── resources/       env.example and the PostgreSQL compose file that `factory setup` copies out
│   ├── sandbox/         Docker runner, sandbox image, egress proxy, preview image
│   ├── schemas/         Artefact and content schemas
│   ├── scripts/         preflight, the end-to-end run, deploy scripts
│   ├── stacks/          Stack registry
│   ├── validation_engine/  Runs a repository's checks in the sandbox
│   └── alembic.ini      Migration settings
├── tests/               pytest suite
├── devtools/            Developer-only tools (the `factory demo` playground); not shipped in the wheel or image
├── docs/                Architecture, codebase guide, operations and setup guides
├── validation_configs/  Per-repository check lists, by GitLab project path (checkout home)
├── Dockerfile           The control API image
├── docker-compose.yml   PostgreSQL and the optional API service
├── CONTRIBUTING.md      Development workflow and conventions
├── LICENSE, NOTICE      Apache License 2.0 and the copyright notice
├── SECURITY.md          How to report a vulnerability
└── pyproject.toml       Packaging and tool configuration
```

## Contributing

Issues and pull requests are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) first, and the
[code of conduct](CODE_OF_CONDUCT.md). Report security problems privately, as described in
[SECURITY.md](SECURITY.md).

## About this project

The AI Software Product Factory was built by [Nuren Fahmid](https://github.com/NFahmid) during an
internship at **Greentech Apps Foundation (GTAF)**, a non-profit technology organisation. The project
belongs to GTAF, and GTAF agreed to release it as open source.

| | |
|---|---|
| Website | [gtaf.org](https://gtaf.org) |
| Email | [contact@gtaf.org](mailto:contact@gtaf.org) |
| GitHub | [github.com/GreentechApps](https://github.com/GreentechApps) |
| GitLab | [gitlab.com/greentech](https://gitlab.com/greentech) |
| This project | [GitHub](https://github.com/NFahmid/AI-Software-Product-Factory) and [GitLab](https://gitlab.com/greentech/ai-software-product-factory) |

## License

Copyright 2026 Greentech Apps Foundation. Released under the [Apache License 2.0](LICENSE); see also
[NOTICE](NOTICE).
