"""LangGraph orchestration layer.

This package owns *sequencing, pausing, and routing only*. It never
duplicates persistence, validation, or audit logic already implemented in
``gtaf_factory.orchestrator.pm.service.PMAgentService``,
``gtaf_factory.orchestrator.design.service.DesignAgentService``, or
``gtaf_factory.orchestrator.workflows.service.WorkflowService`` — every node here is a
thin wrapper that calls one of those services and lets its exceptions
propagate unchanged (see ``gtaf_factory.orchestrator.graph.nodes``).

Ownership boundary (see docs/architecture.md for the full table):

- **LangGraph** (this package): node sequencing, the human-approval pause
  (``langgraph.types.interrupt``), routing after a resume decision, and its
  own in-memory checkpointer (durability across process restarts is
  explicitly deferred — see ``gtaf_factory.orchestrator.graph.build``).
- **Services** (``gtaf_factory.orchestrator.pm``, ``gtaf_factory.orchestrator.design``,
  ``gtaf_factory.orchestrator.workflows``): all persistence, schema/reference
  validation, audit events, approval records, and artefact versioning.
- **Database** (``gtaf_factory.database.models``): the single source of truth for
  ``Workflow.current_state``, artefacts, audit events, approvals, and the
  pre-existing, unmodified ``Checkpoint`` table
  (``database/models/checkpoint.py`` / ``orchestrator/checkpoints``) — a
  domain-level checkpoint mechanism that predates this graph and is
  completely independent of LangGraph's own checkpointer.

The graph never imports agent internals or prompts (``agents.*.agent``,
``prompts.*``) — only the orchestration services and the small,
route-facing input types they already expose.
"""
