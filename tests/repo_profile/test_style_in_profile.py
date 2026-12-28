"""A UI repository, profiled end to end: real git on a local remote, a real database, a scripted
model. The style evidence reaches the model, the answer is checked against the files, and each
agent is pinned the slice it should see."""

from __future__ import annotations

import json
import os
import subprocess

from sqlalchemy import select
from sqlalchemy.orm import Session

from gtaf_factory.database.models.audit_event import AuditEvent, AuditEventType
from gtaf_factory.database.models.repo_profile import RepoProfile
from gtaf_factory.orchestrator.repo_profile.context import pinned_context
from gtaf_factory.schemas.repo_profile import PROFILE_SCHEMA_VERSION
from tests.fakes.llm_provider import FakeLLMProvider
from tests.repo_profile.support import Env, analysis_json, make_workflow

TAILWIND = "module.exports = { theme: { extend: { colors: { primary: { 6: '#6b4f2a' } } } } };\n"
LAYOUT = """\
const Layout = ({ children }) => (
  <div className="flex flex-col h-screen text-primary-6 md:px-4">{children}</div>
);

export default Layout;
"""
NOT_FOUND = """\
import Layout from '@/components/layout';

const Custom404 = () => {
  return (
    <Layout>
      <div className="flex items-center justify-center gap-4 text-primary-6">404</div>
    </Layout>
  );
};

export default Custom404;
"""

DESIGN = {
    "styling_approach": "Tailwind utility classes with a palette in tailwind.config.js",
    "tokens": [
        {
            "category": "color",
            "name": "primary-6",
            "value": "#6b4f2a",
            "usage": "text",
            "evidence_paths": ["tailwind.config.js"],
        },
        {
            "category": "color",
            "name": "invented-9",
            "value": "#abcdef",
            "usage": "nothing",
            "evidence_paths": ["tailwind.config.js"],
        },
    ],
    "layout_patterns": ["Pages are wrapped in Layout"],
    "components": [
        {
            "name": "Layout",
            "path": "components/layout.jsx",
            "purpose": "page wrapper",
            "props": ["children"],
            "usage": "<Layout>...</Layout>",
        },
        {"name": "Ghost", "path": "components/ghost.jsx", "purpose": "does not exist"},
    ],
    "interaction_states": [],
    "responsive_rules": [],
    "accessibility_rules": [],
    "asset_rules": [],
    "rules": ["Always wrap a page in Layout"],
    "avoid": [],
}


def push_files(env: Env, files: dict[str, str]) -> str:
    clone = env.tmp_path / f"work-ui-{len(list(env.tmp_path.glob('work-ui-*')))}"
    identity = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    full = {**os.environ, **identity}
    subprocess.run(["git", "clone", "-q", str(env.bare), str(clone)], check=True, env=full)
    for rel, text in files.items():
        path = clone / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=clone, check=True, env=full)
    subprocess.run(["git", "commit", "-qm", "ui"], cwd=clone, check=True, env=full)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=clone, check=True, env=full)
    return env.head()


def ui_env(env: Env) -> Env:
    push_files(
        env,
        {
            "package.json": json.dumps(
                {
                    "dependencies": {"next": "13", "react": "18"},
                    "devDependencies": {"tailwindcss": "3"},
                }
            ),
            "tailwind.config.js": TAILWIND,
            "components/layout.jsx": LAYOUT,
            "pages/404.jsx": NOT_FOUND,
        },
    )
    return env


def test_the_model_is_shown_the_measured_style_and_the_answer_is_checked(
    db: Session, env: Env
) -> None:
    ui_env(env)
    workflow = make_workflow(db)
    fake = FakeLLMProvider(responses=[analysis_json(design_system=DESIGN, code_style=None)])

    ref = env.service(db, fake).onboard(workflow.workflow_id)

    user = next(m.content for m in fake.calls[0] if m.role == "user")
    assert "## Style evidence" in user and "text-primary-6" in user
    assert "## Style source file: tailwind.config.js" in user
    assert "## Example file written in this project: components/layout.jsx" in user
    system = next(m.content for m in fake.calls[0] if m.role == "system")
    assert "design_system" in system and "never invent" in system.lower().replace("\n", " ")

    row = db.get(RepoProfile, ref.profile_id)
    assert row is not None and row.schema_version == PROFILE_SCHEMA_VERSION
    style = row.content["facts"]["style"]
    assert style["uses_tailwind"] and style["ui_files_scanned"] == 2
    assert {c["path"] for c in style["components"]} == {"components/layout.jsx"}
    assert [e["path"] for e in style["exemplars"]][0] == "components/layout.jsx"

    design = row.content["analysis"]["design_system"]
    verified = {t["name"]: not t["unverified"] for t in design["tokens"]}
    assert verified == {"primary-6": True, "invented-9": False}
    assert [c["name"] for c in design["components"]] == ["Layout"]  # the Ghost has no file

    event = db.scalars(
        select(AuditEvent).where(
            AuditEvent.workflow_id == workflow.workflow_id,
            AuditEvent.event_type == AuditEventType.REPO_PROFILE_GENERATED,
        )
    ).one()
    meta = event.event_metadata or {}
    assert (meta["design_tokens"], meta["unverified_design_tokens"]) == (2, 1)
    assert meta["ui_components"] == 1


def test_each_agent_is_pinned_its_own_slice_of_the_style(db: Session, env: Env) -> None:
    ui_env(env)
    workflow = make_workflow(db)
    fake = FakeLLMProvider(responses=[analysis_json(design_system=DESIGN, code_style=None)])
    env.service(db, fake).onboard(workflow.workflow_id)

    design = pinned_context(db, workflow.workflow_id, "design")
    engineer = pinned_context(db, workflow.workflow_id, "engineer")
    reviewer = pinned_context(db, workflow.workflow_id, "reviewer")

    assert design is not None and engineer is not None and reviewer is not None
    assert "design_system" in design.data and "style" not in design.data
    assert "style" in engineer.data and engineer.data["style"]["exemplars"]
    assert "design_system" in reviewer.data and "style" in reviewer.data
    assert "exemplars" not in reviewer.data["style"]  # structure, not the verbatim files


def test_an_unchanged_ui_reuses_the_analysis_and_a_changed_one_asks_again(
    db: Session, env: Env
) -> None:
    ui_env(env)
    first = make_workflow(db)
    fake = FakeLLMProvider(
        responses=[analysis_json(design_system=DESIGN), analysis_json(design_system=DESIGN)]
    )
    env.service(db, fake).onboard(first.workflow_id)

    # a commit that changes nothing the model reads (a function body: the outline is unchanged)
    # costs a clone, not a model call
    push_files(env, {"src/streaks.py": "def streak():\n    return 1\n"})
    second = make_workflow(db)
    ref = env.service(db, fake).onboard(second.workflow_id)
    assert len(fake.calls) == 1 and ref.reused

    # a commit that changes the styling is new evidence: the model is asked again
    push_files(env, {"components/layout.jsx": LAYOUT.replace("md:px-4", "md:px-8 rounded-lg")})
    third = make_workflow(db)
    env.service(db, fake).onboard(third.workflow_id)
    assert len(fake.calls) == 2
