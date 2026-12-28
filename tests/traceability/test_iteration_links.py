"""What links iteration N of the engineering loop to iteration N - 1.

Fast, database-level checks of ``previous_iteration_links`` (the fix for a CI-triggered correction
that linked to nothing of the iteration before it); the end-to-end proof is in
``test_full_chain.py``.
"""

from __future__ import annotations

from gtaf_factory.database.models.artefact import ArtefactType
from gtaf_factory.orchestrator.artefacts import ArtefactService
from gtaf_factory.orchestrator.engineer.iteration_links import previous_iteration_links
from tests.merge_request.support import review_world
from tests.validation_engine.support import record_ci

T = ArtefactType


def test_the_first_iteration_links_to_nothing_earlier(db):
    world = review_world(db, decision=None)

    links = previous_iteration_links(ArtefactService(db), world.workflow_id, 1, has_review=False)

    assert links.parents == [] and links.pins == {}


def test_a_ci_triggered_correction_links_to_the_previous_run_and_its_ci_result(db):
    world = review_world(db, decision=None)  # iteration 1: a run and a CI result, no review
    artefacts = ArtefactService(db)

    links = previous_iteration_links(artefacts, world.workflow_id, 2, has_review=False)

    assert links.parents == [world.run.artefact_id, world.ci.artefact_id]
    assert links.pins == {str(world.run.artefact_id): 1, str(world.ci.artefact_id): 1}


def test_a_review_triggered_correction_links_to_the_run_only_the_review_carries_the_ci(db):
    world = review_world(db, decision=None)

    links = previous_iteration_links(ArtefactService(db), world.workflow_id, 2, has_review=True)

    assert links.parents == [world.run.artefact_id]  # the review (a parent already) links the CI


def test_the_newest_ci_version_of_the_previous_iteration_is_the_one_linked(db):
    world = review_world(db, decision=None)
    record_ci(db, world.workflow, world.run, 1)  # CI ran again for iteration 1: version 2

    links = previous_iteration_links(ArtefactService(db), world.workflow_id, 2, has_review=False)

    assert links.pins[str(world.ci.artefact_id)] == 2


def test_only_the_iteration_directly_before_is_linked(db):
    world = review_world(db, decision=None)
    second = world.add_engineering_run(2)
    record_ci(db, world.workflow, second, 2)

    links = previous_iteration_links(ArtefactService(db), world.workflow_id, 3, has_review=False)

    assert second.artefact_id in links.parents
    assert world.run.artefact_id not in links.parents  # iteration 1 is reached through 2
    assert links.pins[str(second.artefact_id)] == 1


def test_a_run_missing_before_it_just_gives_no_link(db):
    world = review_world(db, decision=None)

    links = previous_iteration_links(ArtefactService(db), world.workflow_id, 5, has_review=False)

    assert links.parents == [] and links.pins == {}
