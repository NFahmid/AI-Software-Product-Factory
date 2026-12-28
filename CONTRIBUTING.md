# Contributing

How to set up a development machine, change the factory safely and get the change merged. Read
`README.md` (installation and use) first; `docs/architecture.md` section 15 lists the known limits.

By contributing you agree that your contribution is licensed under the [Apache License 2.0](LICENSE).

## 1. Development setup

Requirements: Python 3.11 or newer, Git, Docker (Docker Engine with the Compose plugin, or Docker
Desktop with at least 4 GB of memory for containers).

```bash
python -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cp gtaf_factory/resources/env.example .env
docker compose up -d                   # PostgreSQL (database gtaf_product_factory, user gtaf)
alembic upgrade head
bash gtaf_factory/sandbox/build_image.sh
docker compose -f gtaf_factory/sandbox/proxy/docker-compose.sandbox-proxy.yml up -d --build
factory setup --check                  # reports what is missing, changes nothing
```

`factory setup` can do the database, migration and image steps for you; see the README.
Use the virtual environment's Python for every tool (`pytest`, `ruff`, `mypy`, `alembic`).

## 2. Running the tests safely

**Never run tests against the development database.** Many tests read `DATABASE_URL` from `.env`.
Create a throwaway database and point the tests at it:

```bash
docker exec gtaf-postgres createdb -U gtaf gtaf_test
export DATABASE_URL=postgresql+psycopg://gtaf:<password>@localhost:5432/gtaf_test
alembic upgrade head
python -m pytest -m "not integration and not docker and not docker_proxy and not opencode and not live_llm and not e2e" --ignore=tests/e2e
```

- **Keep the marker filter and `--ignore=tests/e2e`.** The excluded suites talk to a real GitLab
  project, Docker or a paid model. With real tokens in `.env`, an unfiltered run pushes branches
  and opens merge requests on the configured project.
- The full unit suite takes 30 minutes or more and has no parallel runner. While working, run the
  test folder that mirrors the package you changed (`tests/<package>/`).
- Each opt-in marker is described in `pyproject.toml`; enable one only when you mean to use the
  real service it names.
- `policies/` must not be writable by group or others, or the policy tests (and the factory) refuse
  to load it.

## 3. Code style and static checks

```bash
ruff check gtaf_factory tests devtools
ruff format <the files you changed>
mypy gtaf_factory
```

- The same checks and the unit suite run in CI (`.github/workflows/ci.yml`, `.gitlab-ci.yml`) on every
  pull or merge request and on `main`.
- Format only the files you change; do not reformat whole folders in an unrelated change.
- Line length 100. Rules and exclusions are in `pyproject.toml`.
- Comments and docstrings say what the code does and why, in the present tense. Do not describe
  the history of a change, a schedule or a ticket number; that belongs in the commit message.
- New code goes under `gtaf_factory/` in the package that owns the concern (see
  `docs/CODEBASE_GUIDE.md` section 4). Agents only call models; the orchestrator owns state;
  integrations are the only code that talks to external services.

## 4. Common changes

| Change | How |
|---|---|
| **Prompt** | Prompts are versioned Python modules: `gtaf_factory/prompts/<agent>/vN.py`. Never edit a released version; add `vN+1`, register it in the package's `__init__.py` and switch the agent to it. Stored workflows record the version they used. |
| **Database schema** | Change the model under `gtaf_factory/database/models/`, then `alembic revision --autogenerate -m "describe the change"`. Review the generated file, give it a descriptive name, and test `upgrade` and `downgrade` on a throwaway database. Migrations ship inside the wheel. |
| **Policy** | Security, retry, approval and quality-gate rules are YAML in `gtaf_factory/policies/`. Code may tighten them, never loosen them; loading fails closed. |
| **Checks for a target repository** | `validation_configs/<group>/<project>.yaml`; format in `docs/validation-engine.md`. |
| **New tech stack** | `docs/stack-onboarding.md`. |
| **New CLI command or screen** | `gtaf_factory/cli/`; every refusal must tell the person what to do next. |

## 5. Safety rules when testing against real repositories

- Use a disposable test repository, not a production one, unless the owner agreed.
- The factory's GitLab bot must be a **Developer**; the target branch must be protected.
- The factory creates its own branch (`ai-factory/...`); never point it at an existing branch.
- Never commit `.env`, tokens, keys or files from `local_copies/` or `reports/`.

## 6. Branches, commits and pull requests

- Fork or branch from `main`; pull and merge requests target `main`. Never force-push `main`.
- Commit message: `type(scope): imperative title` (`feat`, `fix`, `refactor`, `test`, `docs`,
  `chore`), then for anything non-trivial:

  ```
  Why: the problem or need.
  What: the change, in a few lines.
  Impact: who or what is affected; migrations, settings or follow-ups.
  ```

- Keep commits coherent: one capability per commit, with its tests, migration and docs.
- Stage files selectively and review the staged diff before committing.
