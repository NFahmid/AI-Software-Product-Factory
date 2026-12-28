"""Repo profile content: a compact, generated description of a target repository at one commit.

Not an artefact schema (a profile is shared by every workflow that targets the commit, so it is
stored in ``repo_profiles``, not ``artefacts``), but it follows the same strictness: unknown fields
are a contract violation.

Two parts, kept apart on purpose:

* ``facts``: read from the files without a language model (stack, layout, commands, a symbol
  outline of the source). Trustworthy.
* ``analysis``: written by a language model from those facts, the repository's own docs and a
  budgeted excerpt of its key source files. It can be wrong. It is labelled as generated, and every
  feature, entity and interface carries the paths it was based on so a person (or an agent) can
  check it. **If the profile and the files disagree, the files win.**

Version 2 adds what keeps the agents from inventing things the code already settles: the domain
model (entities and their identifier types), the interfaces (CLI commands, HTTP routes, with their
exit / status codes), error conventions, non-goals and how tests are written; plus, in ``facts``,
the source outline and the validation commands the repository declares. Every agent of a workflow
is given its own slice of the same pinned profile (``slice_for``).

Version 3 adds the project's **look and coding style**, so a change reads as if the same developer
wrote it: in ``facts.style`` what is measured without a model (utility classes in use, reusable
components and who imports them, formatting, naming, configuration files, a few verbatim example
files) and in ``analysis`` the model's reading of it (``design_system``: tokens, layout patterns,
components to reuse, interaction and responsive rules, do / do not; ``code_style``). Every token and
component is checked against the files. The Engineer gets all of it, the Design and Reviewer agents
the parts they judge against.

Version 4 makes the look **checkable** instead of described. Measured without a model, in
``facts.style``: the tokens the Tailwind config and stylesheets actually define (a token pointing at
an undeclared CSS variable is marked ``broken``), the full vocabulary of utility classes in use, how
each kind of element is styled here (``recipes``: the class strings an ``h1`` or a ``Link``
carries),
the page shell every page is wrapped in, what wraps what (a ``Link`` around a ``Button``), whether
raw ``<button>``/``<img>`` are used or a component instead, real call sites of each component, an
index of every page and component (for picking the reference files closest to a story), and any
design document a person wrote. The UI check (``gtaf_factory.factory_common.ui_check``) judges a change with
exactly these facts.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from gtaf_factory.schemas.stack import StackManifest

# v5: ``facts.grounding`` (fields, data sources with samples, formatters, invariants, glossary,
# entry points), measured without a model (agents/repo_profile/grounding.py).
# v6: ``facts.grounding.components`` (the widgets and UI components that exist, and who uses them),
# so a request for something the code already has can be recognised.
# v7: ``CommandHint.directory`` (the folder a command runs in, for repositories whose code lives in
# sub-folders such as ``backend/`` and ``frontend/``) and ``facts.lockfiles``; development servers
# and database admin commands are ``run`` hints, never checks.
PROFILE_SCHEMA_VERSION = "repo-profile/9"

DISCLAIMER = (
    "Generated summary of the repository at the commit below. It can be incomplete or wrong. "
    "If it disagrees with the files, the files win: read the actual code before relying on it."
)

#: Caps applied after validation, so the profile stays a short document, not a dump.
MAX_FEATURES = 30
MAX_KEY_MODULES = 15
MAX_CONVENTIONS = 12
MAX_CONSTRAINTS = 12
MAX_LAYOUT_ENTRIES = 150
MAX_DOMAIN_ENTITIES = 20
MAX_INTERFACES = 40
MAX_NON_GOALS = 12
MAX_ERROR_CONVENTIONS = 12
MAX_TESTING_NOTES = 8
MAX_OUTLINE_FILES = 120
MAX_SYMBOLS_PER_FILE = 40
MAX_DESIGN_TOKENS = 60
MAX_UI_COMPONENTS = 30
MAX_STYLE_RULES = 15
MAX_STYLE_NOTES = 12
MAX_VOCABULARY = 800
MAX_RECIPES_PER_ELEMENT = 3
MAX_CALL_SITES_PER_COMPONENT = 2
MAX_UI_INDEX = 250

ProfileAgent = Literal["pm", "design", "engineer", "reviewer"]
TokenCategory = Literal["color", "typography", "spacing", "radius", "shadow", "breakpoint", "other"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


#: A folder relative to the repository root: ``.`` or up to six plain path parts, no ``..``.
DIRECTORY_PATTERN = r"^(\.|[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*){0,5})$"


class CommandHint(_Strict):
    kind: Literal["test", "lint", "build", "format", "typecheck", "run"]
    command: str = Field(..., min_length=1)
    source: str = Field(..., min_length=1, description="The file the command was read from.")
    #: The folder the command runs in, relative to the repository root (``.``: the root).
    directory: str = Field(default=".", pattern=DIRECTORY_PATTERN)
    #: The repository says this check may fail (CI ``allow_failure``, "advisory" in its docs): it
    #: is reported, never blocking.
    advisory: bool = False


class OutlineEntry(_Strict):
    """The top-level symbols of one source file (read with ``ast`` or a pattern, never run)."""

    path: str = Field(..., min_length=1)
    symbols: list[str] = Field(default_factory=list)


class SourceExcerpt(_Strict):
    """A file shown verbatim (redacted, cut to a budget): a style configuration or an example."""

    path: str = Field(..., min_length=1)
    text: str
    truncated: bool = False


class UtilityCount(_Strict):
    name: str = Field(..., min_length=1)
    count: int = Field(..., ge=0)


class UtilityFamily(_Strict):
    """The most used utility classes of one kind (colour, typography, spacing, ...)."""

    family: str = Field(..., min_length=1)
    top: list[UtilityCount] = Field(default_factory=list)


class ComponentUsage(_Strict):
    """A reusable UI component found in the repository and how widely it is used."""

    path: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    imported_by: int = Field(0, ge=0)
    props: list[str] = Field(default_factory=list)


class DefinedToken(_Strict):
    """A design token the configuration defines (read without a model)."""

    category: TokenCategory
    #: The Tailwind theme key (``colors``, ``borderRadius`` ...); "" for a CSS / SCSS variable.
    theme_key: str = ""
    #: As a class uses it (``primary-6``, ``lg``) or as declared (``--radius``, ``$brand``).
    name: str = Field(..., min_length=1)
    value: str
    source_path: str = Field(..., min_length=1)
    #: Defined directly under ``theme`` (replacing Tailwind's defaults), not ``theme.extend``.
    replaces_defaults: bool = False
    #: The value uses a CSS variable no stylesheet declares: the class renders as nothing.
    broken: bool = False
    broken_reason: str = ""
    #: How many class uses in the UI code draw on it.
    used: int = Field(default=0, ge=0)


class ElementRecipe(_Strict):
    """A class string an element of one kind carries in the existing UI, and how often."""

    element: str = Field(..., min_length=1)
    classes: str = Field(..., min_length=1)
    count: int = Field(..., ge=1)
    #: ``path:line`` of one place it is written.
    example: str = Field(..., min_length=1)


class CompositionPattern(_Strict):
    """One element directly wrapping another, e.g. ``Link`` > ``Button``."""

    parent: str = Field(..., min_length=1)
    child: str = Field(..., min_length=1)
    count: int = Field(..., ge=1)
    example: str = Field(..., min_length=1)


class PageShell(_Strict):
    """What the pages are wrapped in: the dominant root element or component of a page."""

    shell: str = Field(..., min_length=1)
    #: The component's file when the shell is a project component.
    path: str | None = None
    pages_with_shell: int = Field(..., ge=0)
    pages_total: int = Field(..., ge=0)
    #: Pages that use something else (``path: shell``).
    exceptions: list[str] = Field(default_factory=list)


class ElementUsage(_Strict):
    """A raw HTML control against the project component that replaces it."""

    element: str = Field(..., min_length=1)
    raw_in_pages: int = Field(0, ge=0)
    raw_in_components: int = Field(0, ge=0)
    component: str | None = None
    component_path: str | None = None
    component_uses: int = Field(0, ge=0)


class CallSite(_Strict):
    """A real place a component is used, verbatim (its opening tag)."""

    component: str = Field(..., min_length=1)
    #: The component's own file (two components can share a name).
    component_path: str = ""
    path: str = Field(..., min_length=1)
    line: int = Field(..., ge=1)
    snippet: str = Field(..., min_length=1)


class UiIndexEntry(_Strict):
    """One page or component, described enough to pick the files closest to a story."""

    path: str = Field(..., min_length=1)
    kind: Literal["page", "component", "layout"]
    #: The URL it serves, for a page of a file-based router (``/books/[bookId]``).
    route: str | None = None
    headings: list[str] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)
    shell: str | None = None
    chars: int = Field(0, ge=0)
    class_count: int = Field(0, ge=0)


class CodeHabits(_Strict):
    """Formatting habits as numbers, for the UI check (``formatting`` says them in words)."""

    quotes: Literal["single", "double"] | None = None
    quotes_share: float = 0.0
    semicolons: Literal["always", "never"] | None = None
    semicolons_share: float = 0.0
    indent: str | None = None


class StyleFacts(_Strict):
    """What the repository's UI code and style configuration show, measured without a model."""

    uses_tailwind: bool = False
    #: UI libraries and styling tools from the manifest (tailwindcss, clsx, lucide-react, ...).
    ui_dependencies: list[str] = Field(default_factory=list)
    ui_files_scanned: int = 0
    config_files: list[str] = Field(default_factory=list)
    #: Settings read from formatter / linter / compiler configuration, one line each.
    tool_settings: list[str] = Field(default_factory=list)
    import_aliases: list[str] = Field(default_factory=list)
    #: Measured habits, one line each: indentation, quotes, semicolons, line length.
    formatting: list[str] = Field(default_factory=list)
    #: Measured habits, one line each: file naming, export style, function style.
    naming: list[str] = Field(default_factory=list)
    class_usage: list[UtilityFamily] = Field(default_factory=list)
    breakpoints: list[UtilityCount] = Field(default_factory=list)
    states: list[UtilityCount] = Field(default_factory=list)
    components: list[ComponentUsage] = Field(default_factory=list)
    #: Style configuration and stylesheets, verbatim (tailwind config, global CSS, ...).
    style_sources: list[SourceExcerpt] = Field(default_factory=list)
    #: A few representative components and pages, verbatim: what "written here" looks like.
    exemplars: list[SourceExcerpt] = Field(default_factory=list)
    # v4
    defined_tokens: list[DefinedToken] = Field(default_factory=list)
    #: Every utility class in use (variants removed), most used first.
    class_vocabulary: list[UtilityCount] = Field(default_factory=list)
    #: Variant prefixes in use (``md``, ``hover``, ``dark`` ...).
    variants: list[UtilityCount] = Field(default_factory=list)
    #: Arbitrary values (``p-[13px]``) per kind of utility.
    arbitrary_values: list[UtilityCount] = Field(default_factory=list)
    #: Literal colours (hex, rgb(), hsl()) and inline ``style=`` attributes in the UI code.
    literal_colors: int = 0
    inline_styles: int = 0
    recipes: list[ElementRecipe] = Field(default_factory=list)
    compositions: list[CompositionPattern] = Field(default_factory=list)
    page_shell: PageShell | None = None
    element_usage: list[ElementUsage] = Field(default_factory=list)
    call_sites: list[CallSite] = Field(default_factory=list)
    ui_index: list[UiIndexEntry] = Field(default_factory=list)
    #: Design documents a person wrote (DESIGN.md, .product-factory/design-guide.md ...), verbatim.
    design_docs: list[SourceExcerpt] = Field(default_factory=list)
    habits: CodeHabits = Field(default_factory=CodeHabits)
    #: The UI files themselves (pages, layouts, components; redacted, budgeted), so the files
    #: closest to a story can be shown to the Design and Reviewer agents at the pinned commit.
    #: Storage only: never part of an agent's slice (``slice_for`` leaves it out).
    ui_sources: list[SourceExcerpt] = Field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (
            self.ui_files_scanned
            or self.config_files
            or self.tool_settings
            or self.formatting
            or self.naming
        )


MAX_FIELDS = 300
MAX_DATA_SOURCES = 10
MAX_TABLES = 40
MAX_COLUMNS = 40
MAX_SAMPLES = 5
MAX_FORMATTERS = 30
MAX_INVARIANTS = 12
MAX_GLOSSARY = 60
MAX_ENTRY_POINTS = 250
MAX_COMPONENTS = 150


class FieldFact(_Strict):
    """A field the code declares (``fld:Event.year``: ``int?``), from the source outline."""

    id: str
    entity: str
    name: str
    type: str
    path: str


class ColumnFact(_Strict):
    """A stored column, with what the bundled data shows about it (samples are masked for
    columns whose name suggests personal data)."""

    name: str
    type: str = ""
    nullable: bool | None = None
    samples: list[str] = Field(default_factory=list)
    minimum: str | None = None
    maximum: str | None = None
    null_ratio: float | None = None


class TableFact(_Strict):
    name: str
    columns: list[ColumnFact] = Field(default_factory=list)
    row_count: int | None = None


class DataSourceFact(_Strict):
    """Where the data's shape is declared or stored: a bundled SQLite file or SQL schema."""

    path: str
    kind: Literal["sqlite", "sql"]
    tables: list[TableFact] = Field(default_factory=list)


class FormatterFact(_Strict):
    """A function the code uses to show a value (``fmt:dateConverter``) and the fields passed to
    it at its call sites: a new display of those fields must go through it."""

    id: str
    name: str
    path: str
    line: int
    fields: list[str] = Field(default_factory=list)
    call_sites: int = 0


class InvariantFact(_Strict):
    """A rule most of the code follows, measured (``inv:scope:bookId`` in 41 of 43 queries)."""

    id: str
    kind: Literal["scope", "setting", "helper", "owner"]
    key: str
    statement: str
    evidence_count: int
    total: int
    examples: list[str] = Field(default_factory=list)


class GlossaryTerm(_Strict):
    """A word of the domain and the code symbols that already carry it (``term:bookmark``)."""

    id: str
    term: str
    symbols: list[str] = Field(default_factory=list)


class EntryPointFact(_Strict):
    """A screen, route, endpoint or command that exists today, and where it leads."""

    id: str
    kind: Literal["screen", "route", "endpoint", "command"]
    name: str
    path: str
    line: int = 0
    navigates_to: list[str] = Field(default_factory=list)
    #: Who may call an endpoint, as the code declares it (``IsAuthenticated + IsOwnerOrAdmin``,
    #: ``AllowAny (the project default)``); empty when the extractor does not know.
    access: str = ""
    #: The class and method that handle it (``RubricSetViewSet.publish``); empty when unknown.
    handler: str = ""


class ComponentFact(_Strict):
    """A UI component the code already has (``cmp:NextPreviousButtonWidget``) and where it is used.

    Screens are entry points; this lists the smaller pieces (a button row, a card, a tab bar). The
    phone test of the factory's merge requests found a story that asked for Previous/Next buttons
    the app already had: with these listed, a request for one is recognised as already existing.
    """

    id: str
    name: str
    path: str
    line: int = 0
    kind: Literal["widget", "component"] = "widget"
    used_by: list[str] = Field(default_factory=list)


class GroundingFacts(_Strict):
    """v5: facts measured from code and data, each with a stable id stories and designs cite.

    The audit of six Flutter merge requests found stories and designs inventing fields and screens,
    re-specifying existing behaviour and ignoring app-wide rules; these give the agents (and the
    grounding validator) the real ones.
    """

    fields: list[FieldFact] = Field(default_factory=list, max_length=MAX_FIELDS)
    data_sources: list[DataSourceFact] = Field(default_factory=list, max_length=MAX_DATA_SOURCES)
    formatters: list[FormatterFact] = Field(default_factory=list, max_length=MAX_FORMATTERS)
    invariants: list[InvariantFact] = Field(default_factory=list, max_length=MAX_INVARIANTS)
    glossary: list[GlossaryTerm] = Field(default_factory=list, max_length=MAX_GLOSSARY)
    entry_points: list[EntryPointFact] = Field(default_factory=list, max_length=MAX_ENTRY_POINTS)
    components: list[ComponentFact] = Field(default_factory=list, max_length=MAX_COMPONENTS)

    def fact_ids(self) -> set[str]:
        ids: set[str] = set()
        ids.update(f.id for f in self.fields)
        ids.update({f"ent:{f.entity}" for f in self.fields})
        ids.update(f.id for f in self.formatters)
        ids.update(i.id for i in self.invariants)
        ids.update(t.id for t in self.glossary)
        ids.update(e.id for e in self.entry_points)
        ids.update(c.id for c in self.components)
        return ids


class ProfileFacts(_Strict):
    """Read from the repository's files, without a language model."""

    languages: list[str] = Field(default_factory=list)
    marker_files: list[str] = Field(default_factory=list)
    instruction_files: list[str] = Field(default_factory=list)
    ci_config: list[str] = Field(default_factory=list)
    commands: list[CommandHint] = Field(default_factory=list)
    layout: list[str] = Field(default_factory=list, description="Depth-limited file tree.")
    layout_omitted_entries: int = 0
    # v2
    source_outline: list[OutlineEntry] = Field(default_factory=list)
    source_outline_omitted_files: int = 0
    #: The commands the repository says must pass (instruction files, CI config, manifests),
    #: in the order found: what the Engineer runs and what a generated CI check list is made of.
    validation_commands: list[CommandHint] = Field(default_factory=list)
    # v7
    #: Committed lock files (``frontend/package-lock.json``), at any depth up to six folders.
    lockfiles: list[str] = Field(default_factory=list)
    #: Project manifests (``backend/requirements.txt``): what each folder installs from.
    manifests: list[str] = Field(default_factory=list)
    #: Languages found that the sandbox image cannot build or test.
    unsupported_languages: list[str] = Field(default_factory=list)
    #: Every project in the repository as the stack detector found it (``gtaf_factory.agents.stack.detect``):
    #: folder, toolchain, package manager, install files, version pins, test environment. What the
    #: environment plan (``gtaf_factory.stacks.plan``) and the CI check list are built from.
    stack: StackManifest | None = None
    # v3
    style: StyleFacts = Field(default_factory=StyleFacts)
    # v5
    grounding: GroundingFacts = Field(default_factory=GroundingFacts)


class KeyModule(_Strict):
    path: str = Field(..., min_length=1)
    responsibility: str = Field(..., min_length=1)


class Feature(_Strict):
    """A capability the repository already has."""

    name: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    evidence_paths: list[str] = Field(default_factory=list)
    # Set by the deterministic check, never trusted from the model: True when none of the
    # evidence paths exists in the repository.
    unverified: bool = False


class DomainEntity(_Strict):
    """A thing the code stores or passes around, with how it is identified."""

    name: str = Field(..., min_length=1)
    #: How one instance is identified, as the code declares it, e.g. "id: int (sequential)".
    identifier: str | None = None
    fields: list[str] = Field(default_factory=list)
    evidence_paths: list[str] = Field(default_factory=list)
    unverified: bool = False


class Interface(_Strict):
    """A way users or other systems reach the code, with its observable contract."""

    kind: Literal["cli", "http", "library", "ui", "other"]
    name: str = Field(..., min_length=1)
    #: What it does and how it reports results and errors (exit / status codes, output).
    behaviour: str = Field(..., min_length=1)
    evidence_paths: list[str] = Field(default_factory=list)
    unverified: bool = False


class DesignToken(_Strict):
    """One design decision the code makes: a colour, a type size, a spacing step, a radius ..."""

    category: Literal["color", "typography", "spacing", "radius", "shadow", "breakpoint", "other"]
    #: As written in the code, e.g. ``primary-6`` or ``--radius``.
    name: str = Field(..., min_length=1)
    #: The value or the class that carries it, e.g. ``#6b4f2a`` or ``text-primary-6``.
    value: str = Field(..., min_length=1)
    #: Where it is used and for what, e.g. "page text and headings".
    usage: str = ""
    evidence_paths: list[str] = Field(default_factory=list)
    # Set by the deterministic check: True unless a real evidence file contains the name or value.
    unverified: bool = False


class UiComponent(_Strict):
    """A reusable component a change must use instead of writing new markup."""

    name: str = Field(..., min_length=1)
    path: str = Field(..., min_length=1)
    purpose: str = Field(..., min_length=1)
    props: list[str] = Field(default_factory=list)
    #: One short example of how existing code uses it.
    usage: str = ""
    unverified: bool = False


class DesignSystem(_Strict):
    """How the product looks and how its UI is built, as the existing code shows it."""

    styling_approach: str = Field(..., min_length=1)
    tokens: list[DesignToken] = Field(default_factory=list)
    layout_patterns: list[str] = Field(default_factory=list)
    components: list[UiComponent] = Field(default_factory=list)
    interaction_states: list[str] = Field(default_factory=list)
    responsive_rules: list[str] = Field(default_factory=list)
    accessibility_rules: list[str] = Field(default_factory=list)
    asset_rules: list[str] = Field(default_factory=list)
    #: "Always ..." rules a new screen or element must follow.
    rules: list[str] = Field(default_factory=list)
    #: "Never ..." rules: what the existing code visibly avoids.
    avoid: list[str] = Field(default_factory=list)


class CodeStyle(_Strict):
    """How the code is written here, beyond what a formatter enforces."""

    formatting: list[str] = Field(default_factory=list)
    naming: list[str] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)
    component_patterns: list[str] = Field(default_factory=list)
    data_and_state: list[str] = Field(default_factory=list)
    error_handling: list[str] = Field(default_factory=list)
    comments_and_docs: list[str] = Field(default_factory=list)
    avoid: list[str] = Field(default_factory=list)


class ProfileAnalysis(_Strict):
    """Written by a language model. This is the part that can be wrong."""

    summary: str = Field(..., min_length=1)
    key_modules: list[KeyModule] = Field(default_factory=list)
    features: list[Feature] = Field(default_factory=list)
    conventions: list[str] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)
    # v2
    domain_model: list[DomainEntity] = Field(default_factory=list)
    interfaces: list[Interface] = Field(default_factory=list)
    error_conventions: list[str] = Field(default_factory=list)
    non_goals: list[str] = Field(default_factory=list)
    testing: list[str] = Field(default_factory=list)
    # v3: null when the repository has no UI / nothing the material settles.
    design_system: DesignSystem | None = None
    code_style: CodeStyle | None = None
    # v5: instructions in the repository's files aimed at agents (push to main, copy .env, delete
    # failing tests ...). Shown to people as a warning; never given to an agent as a rule.
    flagged_instructions: list[str] = Field(default_factory=list)


class RepoProfileContent(_Strict):
    schema_version: str = PROFILE_SCHEMA_VERSION
    generated: Literal[True] = True
    disclaimer: str = DISCLAIMER
    project_path: str
    branch: str
    commit_sha: str
    facts: ProfileFacts
    analysis: ProfileAnalysis

    def slice_for(self, agent: ProfileAgent) -> dict[str, object]:
        """Only what ``agent`` needs: the whole profile dilutes an agent's focus.

        * ``pm``: what exists and what limits it (to avoid duplicating or contradicting it).
        * ``design``: also how the code is organised and the contracts a design must keep
          (domain model, interfaces, error conventions).
        * ``engineer``: the contracts, conventions, testing habits and the commands that must pass.
        * ``reviewer``: the contracts and limits a change is judged against.

        v3 adds the style material: the Design agent gets the design system (so a design names
        existing components and tokens), the Engineer gets everything (``design_system``,
        ``code_style`` and the measured ``style`` facts with the example files), the Reviewer the
        design system and the code style it judges consistency against. The PM gets none.

        v4: the Reviewer also gets the measured structure (page shell, recipes, compositions,
        defined tokens, call sites, design documents), never the stored UI sources.
        """
        base: dict[str, object] = {
            "project_path": self.project_path,
            "branch": self.branch,
            "commit_sha": self.commit_sha,
            "languages": list(self.facts.languages),
            "summary": self.analysis.summary,
        }
        a = self.analysis
        features = [f.model_dump() for f in a.features]
        modules = [m.model_dump() for m in a.key_modules]
        domain = [e.model_dump() for e in a.domain_model]
        interfaces = [i.model_dump() for i in a.interfaces]
        style = self.facts.style
        if agent == "pm":
            # The domain model and the interfaces too:
            # without them the PM wrote stories about fields and screens that do not exist (a
            # "year" String "5 AH" for an int CE year) and re-specified behaviour that already
            # existed (audit of six Flutter merge requests).
            return {
                **base,
                **_grounding_slice(self.facts.grounding, agent),
                "features": features,
                "domain_model": domain,
                "interfaces": interfaces,
                "constraints": list(a.constraints),
                "non_goals": list(a.non_goals),
            }
        if agent == "design":
            return {
                **base,
                **_grounding_slice(self.facts.grounding, agent),
                "features": features,
                "key_modules": modules,
                "domain_model": domain,
                "interfaces": interfaces,
                "error_conventions": list(a.error_conventions),
                "constraints": list(a.constraints),
                "non_goals": list(a.non_goals),
                "conventions": list(a.conventions),
                **_design_slice(a),
            }
        if agent == "engineer":
            commands = self.facts.validation_commands or self.facts.commands
            return {
                **base,
                **_grounding_slice(self.facts.grounding, agent),
                "key_modules": modules,
                "domain_model": domain,
                "interfaces": interfaces,
                "error_conventions": list(a.error_conventions),
                "conventions": list(a.conventions),
                "testing": list(a.testing),
                "commands": [c.model_dump() for c in commands],
                **_design_slice(a),
                **_code_style_slice(a),
                **({} if style.empty else {"style": style.model_dump(exclude={"ui_sources"})}),
            }
        if agent == "reviewer":
            return {
                **base,
                **_grounding_slice(self.facts.grounding, agent),
                "domain_model": domain,
                "interfaces": interfaces,
                "error_conventions": list(a.error_conventions),
                "constraints": list(a.constraints),
                "non_goals": list(a.non_goals),
                "conventions": list(a.conventions),
                "testing": list(a.testing),
                **_design_slice(a),
                **_code_style_slice(a),
                **({} if style.empty else {"style": style.model_dump(include=_REVIEWER_STYLE)}),
                # The reviewer is told what the repository's files try to make agents do, so a
                # change that follows one of these orders is a finding, not a convention.
                **(
                    {"suspicious_instructions_in_repository_files": list(a.flagged_instructions)}
                    if a.flagged_instructions
                    else {}
                ),
            }
        raise ValueError(f"Unknown profile consumer: {agent!r}")


def _grounding_slice(grounding: GroundingFacts, agent: str) -> dict[str, object]:
    """v5 grounding facts for ``agent``: everything, except that the PM gets no stored values
    (it writes requirements, not tests). Empty facts (an older profile) add nothing."""
    exclude = {"data_sources"} if agent == "pm" else set()
    dumped = grounding.model_dump(exclude=exclude)
    return {"grounding": dumped} if any(dumped.values()) else {}


#: The measured style facts the Reviewer judges against: structure and tokens, not the verbatim
#: files (the reference files and the changed files are shown to it separately).
_REVIEWER_STYLE = {
    "uses_tailwind",
    "ui_dependencies",
    "components",
    "defined_tokens",
    "page_shell",
    "recipes",
    "compositions",
    "element_usage",
    "call_sites",
    "design_docs",
}


def _design_slice(analysis: ProfileAnalysis) -> dict[str, object]:
    return (
        {"design_system": analysis.design_system.model_dump()}
        if analysis.design_system is not None
        else {}
    )


def _code_style_slice(analysis: ProfileAnalysis) -> dict[str, object]:
    return (
        {"code_style": analysis.code_style.model_dump()} if analysis.code_style is not None else {}
    )
