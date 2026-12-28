"""Design artefact schema (SRS §3 FR-05, artefact type ``DESIGN``).

The model is the canonical structured contract for the Design Agent. The
orchestration validation layer adds checks that need the source User Story,
such as acceptance-criterion coverage and source-reference consistency.

``design-v2`` adds ``ui_consistency``: how the design fits the target project's
existing UI, element by element, in terms the code can check (the existing
component or measured recipe each visible element is built with, the classes
and tokens it uses, the existing files to build it like, and every new
component, dependency or deviation with its reason). It is validated against
the pinned repository profile (``gtaf_factory.orchestrator.validation.design_ui_validator``)
and checked again on the Engineer's change (``gtaf_factory.factory_common.ui_check``).
``design-v1`` artefacts (no section) stay valid.
"""

from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field

from gtaf_factory.schemas.base import ArtefactContentModel

# A non-blank string, for list sections where every entry must carry actual
# content (an LLM stating "Not applicable: <reason>" is a normal non-empty
# entry and satisfies this; the schema does not special-case that prefix).
NonBlankStr = Annotated[str, Field(min_length=1)]


def _as_text(value: Any) -> Any:
    """Models write sample values as JSON numbers or booleans; they are kept as text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return value


#: A list entry that may arrive as a number or boolean and is stored as text.
TextItem = Annotated[str, BeforeValidator(_as_text)]


class ComponentRequirement(ArtefactContentModel):
    """A single screen/component the feature requires."""

    name: str = Field(..., min_length=1, description="Screen or component name.")
    purpose: str = Field(..., min_length=1, description="Why this component is needed.")
    responsibilities: list[str] = Field(
        default_factory=list, description="Responsibilities owned by this component."
    )
    inputs: list[str] = Field(default_factory=list, description="Inputs consumed by the component.")
    outputs: list[str] = Field(
        default_factory=list, description="Outputs produced by the component."
    )
    data: list[str] = Field(default_factory=list, description="Relevant data represented or used.")
    dependencies: list[str] = Field(
        default_factory=list, description="Other components or services this depends on."
    )
    implementation_requirements: list[str] = Field(
        default_factory=list, description="Important implementation requirements."
    )


class RuntimeStep(ArtefactContentModel):
    """One step a runtime driver performs (``validation_engine.runtime.models``)."""

    action: Literal[
        "launch",
        "goto",
        "request",
        "run",
        "tap",
        "input",
        "back",
        "kill_restart",
        "switch_scope",
        "wait_idle",
        "expect_text",
        "expect_absent",
        "expect_status",
    ]
    target: str = ""
    value: str = ""


class DataContract(ArtefactContentModel):
    """A stored field the design reads or shows, as the repository declares it."""

    field_id: str = Field(..., min_length=1, description="Profile fact id, e.g. fld:Event.year.")
    type: str = Field(..., min_length=1, description="The type the profile gives the field.")
    format_via: str | None = Field(
        default=None, description="The formatter the field is shown through (fmt:...), if any."
    )
    sample_values: list[TextItem] = Field(default_factory=list)
    boundaries: list[TextItem] = Field(default_factory=list)


class TestScenario(ArtefactContentModel):
    """A single acceptance-test scenario the design implies."""

    scenario_id: str = Field(..., min_length=1, description="Stable scenario identifier.")
    description: str = Field(..., min_length=1, description="What is being verified.")
    acceptance_criteria_ref: str = Field(
        ..., min_length=1, description="Acceptance criterion from the source User Story."
    )
    preconditions: list[str] = Field(
        default_factory=list, description="Conditions that must hold before the scenario."
    )
    steps: list[str] = Field(
        ..., min_length=1, description="Ordered actions performed by the test."
    )
    expected_result: str = Field(
        ..., min_length=1, description="Observable result that makes the scenario pass."
    )
    # How the scenario is tested, and with what.
    level: Literal["unit", "component", "integration", "e2e"] | None = None
    #: ``new_behaviour``: must fail on the code before the change; ``preserved_behaviour``: must
    #: pass on it (checked by the tests-discriminate check).
    intent: Literal["new_behaviour", "preserved_behaviour"] | None = None
    #: Values the test uses, taken from the profile's real data where it has them.
    fixture_values: list[TextItem] = Field(default_factory=list)
    #: Structured steps a runtime driver can execute (``validation_engine.runtime``).
    runtime_steps: list[RuntimeStep] = Field(default_factory=list)


class ReferenceFile(ArtefactContentModel):
    """An existing file the new UI is built like."""

    path: str = Field(..., min_length=1, description="Repository path, as in the profile.")
    why: str = Field(..., min_length=1, description="What to take from it.")


class ElementSpec(ArtefactContentModel):
    """How one visible element is built, so no visual decision is left to the Engineer."""

    element: str = Field(..., min_length=1, description="The element, e.g. 'Go to Home link'.")
    screen: str = Field(default="", description="The screen or component it belongs to.")
    build_with: str = Field(
        ...,
        min_length=1,
        description=(
            "An existing component's path (components/button.jsx), 'recipe:<element>' for a "
            "measured recipe (recipe:h1), or 'new:<Name>' for a component in new_components."
        ),
    )
    classes: list[str] = Field(
        default_factory=list, description="Utility classes, each one the project uses or defines."
    )
    tokens: list[str] = Field(default_factory=list, description="Design tokens, as defined.")
    reference: str = Field(
        default="", description="'path:line' of an existing element built the same way."
    )


class ComponentRef(ArtefactContentModel):
    name: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)


class NewComponent(ArtefactContentModel):
    name: str = Field(..., min_length=1)
    justification: str = Field(
        ..., min_length=1, description="Why no existing component can serve."
    )
    composed_from: list[str] = Field(
        default_factory=list, description="Existing components and recipes it is built from."
    )


class Deviation(ArtefactContentModel):
    rule: str = Field(..., min_length=1, description="The style-guide rule not followed.")
    justification: str = Field(..., min_length=1)


class DesignSystemReference(ArtefactContentModel):
    profile_id: str = Field(default="", description="The pinned repository profile.")
    commit_sha: str = Field(default="", description="The commit the profile describes.")


class UiConsistency(ArtefactContentModel):
    """How the design extends the project's existing UI (``design-v2``)."""

    design_system_reference: DesignSystemReference = Field(default_factory=DesignSystemReference)
    reference_files: list[ReferenceFile] = Field(default_factory=list)
    element_specs: list[ElementSpec] = Field(default_factory=list)
    components_reused: list[ComponentRef] = Field(default_factory=list)
    new_components: list[NewComponent] = Field(default_factory=list)
    new_dependencies: list[str] = Field(default_factory=list)
    deviations: list[Deviation] = Field(default_factory=list)


class DesignArtefact(ArtefactContentModel):
    """Content schema for a ``DESIGN`` artefact."""

    schema_version: str = Field(
        default="design-v1", min_length=1, description="Version of the Design content contract."
    )
    design_id: str = Field(
        ..., pattern=r"^DS-\d{3,}$", description="Stable human-readable ID, e.g. 'DS-001'."
    )
    feature_overview: str = Field(..., min_length=1, description="Section 1: Feature Overview.")
    user_journey: list[NonBlankStr] = Field(
        ...,
        min_length=1,
        description="Section 2: User Journey, as an ordered list of steps.",
    )
    components: list[ComponentRequirement] = Field(
        ..., min_length=1, description="Section 3: Screen/Component Requirements."
    )
    states: list[NonBlankStr] = Field(..., min_length=1, description="Section 4: UI States.")
    interactions: list[NonBlankStr] = Field(
        ..., min_length=1, description="Section 5: Interaction Behaviour."
    )
    error_handling: list[NonBlankStr] = Field(
        ...,
        min_length=1,
        description=(
            "Section 6: Error Handling. If the feature has no error states, state that "
            "explicitly with a single entry beginning with 'Not applicable:'."
        ),
    )
    empty_states: list[NonBlankStr] = Field(
        ...,
        min_length=1,
        description=(
            "Section 7: Empty States. If the feature has no empty states, state that "
            "explicitly with a single entry beginning with 'Not applicable:'."
        ),
    )
    loading_states: list[NonBlankStr] = Field(
        ...,
        min_length=1,
        description=(
            "Section 8: Loading States. If the feature has no loading states, state that "
            "explicitly with a single entry beginning with 'Not applicable:'."
        ),
    )
    accessibility_requirements: list[NonBlankStr] = Field(
        ...,
        min_length=1,
        description=(
            "Section 9: Accessibility Requirements. If none apply, state that explicitly "
            "with a single entry beginning with 'Not applicable:'."
        ),
    )
    edge_cases: list[NonBlankStr] = Field(..., min_length=1, description="Section 10: Edge Cases.")
    technical_constraints: list[NonBlankStr] = Field(
        ...,
        min_length=1,
        description=(
            "Section 11: Technical Constraints. If none apply, state that explicitly "
            "with a single entry beginning with 'Not applicable:'."
        ),
    )
    test_scenarios: list[TestScenario] = Field(
        ..., min_length=1, description="Section 12: Acceptance-Test Scenarios."
    )
    source_story_id: str = Field(
        ...,
        description=(
            "The User Story's artefact lineage ID (Artefact.artefact_id, a UUID) "
            "this design implements — resolvable via the artefact store."
        ),
    )
    source_story_version: int | None = Field(
        default=None, ge=1, description="Persisted source User Story version, when available."
    )
    source_artefact_ids: list[str] = Field(
        default_factory=list,
        description="Additional relevant source artefact lineage IDs.",
    )
    assumptions: list[str] = Field(
        default_factory=list, description="Explicit assumptions made by the design."
    )
    limitations: list[str] = Field(
        default_factory=list, description="Known limitations or unresolved questions."
    )
    ui_consistency: UiConsistency | None = Field(
        default=None,
        description=(
            "design-v2: how the design fits the project's existing UI; required when the "
            "repository profile has UI files."
        ),
    )
    # The stored fields the design reads or shows, as the repository declares them.
    data_contracts: list[DataContract] = Field(default_factory=list)
    #: Written by the system (``orchestrator.impact``): what the touched code reaches.
    impact: dict[str, Any] | None = None
