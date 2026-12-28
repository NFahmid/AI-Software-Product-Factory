"""PM Agent input types.

The PM Agent supports exactly two input
shapes — a human-authored problem statement, or a Research artefact —
and must keep context focused rather than passing unrelated workflow
history into the model. These dataclasses are the only two ways to
construct a ``PMAgentRequest``; there is no generic "extra context"
escape hatch, so a caller cannot smuggle arbitrary untrusted data into
the prompt outside these declared, evidence-scoped fields.

``PMRevisionContext`` and ``RepoProfileContext`` below are the only supplements, with
``agents.common.attachments.RequestAttachments``, each a declared type with fixed fields: a human's
revision request, the PM slice of a generated repository profile, and the files attached to the
request. None replaces the input; all are rendered as separately labelled DATA.
"""

from dataclasses import dataclass, field

from gtaf_factory.agents.common.attachments import RequestAttachments


@dataclass(frozen=True, slots=True)
class ProblemStatementInput:
    """A human-authored problem statement with no backing research artefact.

    ``context`` is optional free text the human supplied alongside the
    statement (e.g. ``Workflow.description``/``context`` at creation) —
    still human-authored, not agent- or research-derived. ``attachments``
    are the files the person attached to it; None when there are none.
    """

    title: str
    description: str
    context: str | None = None
    attachments: RequestAttachments | None = None


@dataclass(frozen=True, slots=True)
class ResearchArtefactInput:
    """A validated Research artefact used as the PM Agent's input.

    ``research_id`` is the artefact's own human-readable ID (e.g.
    ``"R-001"``, ``ResearchArtefact.research_id``) — the only ID the
    prompt is allowed to cite in ``source_research_ids`` (see prompts/pm
    Rule 4: never invent a research ID that was not given).
    """

    research_id: str
    problem: str
    evidence: list[str]
    affected_users: list[str]
    confidence: str
    opportunities: list[str] = field(default_factory=list)


PMAgentInput = ProblemStatementInput | ResearchArtefactInput


@dataclass(frozen=True, slots=True)
class PMRevisionContext:
    """A human's request to revise the PM Agent's previously generated output.

    Distinct from ``PMAgentInput``: this does not replace the original
    problem/research input (which is still passed to ``PMAgent.generate``
    unchanged, preserving the original traceability chain) — it *supplements* it with what the PM Agent
    generated last time and what a human said should change about it, so
    the agent revises rather than starts over from a blank slate.

    ``previous_opportunity``/``previous_user_story`` are the exact
    content dicts of the artefact versions the human was looking at when
    they requested the revision — not re-derived from anywhere else, so
    the agent sees precisely what the human saw.
    """

    previous_opportunity: dict[str, object]
    previous_user_story: dict[str, object]
    revision_comment: str


@dataclass(frozen=True, slots=True)
class RepoFeature:
    """A capability the target repository already has, according to the generated profile."""

    name: str
    description: str
    # False: none of the paths the profile gave as evidence exists in the repository.
    verified: bool = True


@dataclass(frozen=True, slots=True)
class RepoProfileContext:
    """The PM Agent's slice of the target repository's profile: what exists and what limits it.

    The profile is generated (by a model, from the repository's file tree and docs) and can be
    wrong, so it is rendered as labelled reference data with the commit it describes; the PM
    Agent must not treat it as authoritative. It is deliberately only the feature inventory,
    constraints and a stack summary: conventions, commands and module layout belong to the agents
    that write code, not to the one that writes requirements.

    ``reference`` identifies the stored profile (id, commit SHA, versions) so the run can record
    which one it saw; it is never shown to the model.
    """

    project_path: str
    branch: str
    commit_sha: str
    languages: tuple[str, ...]
    summary: str
    features: tuple[RepoFeature, ...]
    constraints: tuple[str, ...]
    reference: dict[str, str] = field(default_factory=dict)
    #: What the repository says it does not do (profile v2); empty for an older profile.
    non_goals: tuple[str, ...] = ()
    #: The entities the code stores, with their fields as the code declares them, one line each
    #: (``Event (id: int): title: String, year: int?``); `` [unverified]`` when no evidence path
    #: exists. Empty for an older profile.
    domain_model: tuple[str, ...] = ()
    #: How users reach the code (screens, routes, commands), one line each.
    interfaces: tuple[str, ...] = ()
    #: Profile v5 grounding facts as text (fields, formatters, invariants, glossary, entry points),
    #: each line starting with the id a story cites (``fld:Event.year``, ``term:bookmark``).
    grounding: str = ""
