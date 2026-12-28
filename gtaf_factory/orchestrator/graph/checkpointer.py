"""The application's LangGraph checkpointer.

Per decision #2 (durability explicitly deferred for this task):
``InMemorySaver`` is used in both the application and tests — no
``langgraph-checkpoint-postgres`` or other durable-backend dependency is
added. This is a **known limitation**: in-flight graph position (e.g. a
workflow paused at ``await_product_approval``) is lost on process
restart. This is distinct from, and does not affect, the existing
domain-level ``Checkpoint`` table (``database/models/checkpoint.py`` /
``orchestrator/checkpoints``) and its ``/resume`` endpoint, which
continue to work exactly as before, independently of LangGraph's
checkpointer — see ``gtaf_factory.orchestrator.graph`` module docstring for the full
ownership boundary.

``get_graph_checkpointer`` is a FastAPI dependency, not a module-level
singleton: each request gets a checkpointer bound to the process-wide
in-memory store that ``build_graph`` compiles against for that one call.
Because ``InMemorySaver`` keeps its data in a plain Python dict on the
instance itself, the app-wide instance below IS the process's durability
boundary for as long as the process runs — resuming a paused workflow
across two different requests within the same process works; across a
process restart it does not (see above).
"""

from langgraph.checkpoint.memory import InMemorySaver

# One process-lifetime InMemorySaver for the running application — not a
# graph singleton (each request still builds its own graph via
# orchestrator.graph.build.build_graph), just the shared in-memory store
# that makes pause/resume across two separate HTTP requests work at all
# within one process. Tests construct their own, separate InMemorySaver
# per test (see tests/test_graph_*.py) so tests never share state through
# this instance.
_app_checkpointer = InMemorySaver()


def get_graph_checkpointer() -> InMemorySaver:
    """FastAPI dependency returning the app's shared in-memory checkpointer."""
    return _app_checkpointer
