"""How iteration N of the engineering loop is linked to iteration N - 1.

Every correction must be reachable, in order, from the one before it, whatever sent the workflow
back. A correction that a *review* asked for already links to that review, and the review's own
parents link on to the earlier run and its CI result. A correction that a *CI failure* asked for
has no review, so before this module it linked to nothing of the earlier iteration: the chain
``run 1 -> CI 1 -> run 2`` was broken. Both cases now link to the earlier iteration's engineering
run, and the CI case also to that iteration's CI result.

``pins`` records which *version* of a lineage a link means. ``parent_ids`` only names lineages, and
the review and CI result lineages gain a version per iteration, so without a pin a later reader
could not tell which iteration's review a correction was built on
(see ``gtaf_factory.orchestrator.traceability``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.artefacts.service import ArtefactService
from gtaf_factory.orchestrator.ci.gate_guard import current_engineering_run


@dataclass(frozen=True)
class IterationLinks:
    parents: list[uuid.UUID] = field(default_factory=list)
    pins: dict[str, int] = field(default_factory=dict)


def previous_iteration_links(
    artefacts: ArtefactService, workflow_id: uuid.UUID, iteration: int, *, has_review: bool
) -> IterationLinks:
    """Parents and version pins that tie iteration ``iteration`` to the one before it."""
    if iteration < 2:
        return IterationLinks()
    parents: list[uuid.UUID] = []
    pins: dict[str, int] = {}
    previous = current_engineering_run(artefacts, workflow_id, iteration - 1)
    if previous is not None:
        parents.append(previous.artefact_id)
        pins[str(previous.artefact_id)] = previous.version
    if not has_review:
        # The CI result is what sent the workflow back: link it (a review would have carried it).
        results = [
            a
            for a in artefacts.get_for_workflow(workflow_id)
            if a.type is ArtefactType.CI_RESULT and a.content.get("iteration") == iteration - 1
        ]
        if results:
            newest = max(results, key=lambda a: a.version)
            parents.append(newest.artefact_id)
            pins[str(newest.artefact_id)] = newest.version
    return IterationLinks(parents, pins)
