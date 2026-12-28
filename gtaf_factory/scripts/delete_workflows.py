"""``python -m gtaf_factory.scripts.delete_workflows``: permanently delete workflows and what is stored for them.

For clearing out a development database. Deleting is irreversible and removes the workflows'
artefacts, agent executions (so their cost disappears from the spend totals), approvals, audit
events, checkpoints and everything else the CLI's delete removes. It does not touch anything on GitLab (pushed branches and merge requests
stay) and it is never run by the factory itself.

By default it only *shows* what would be deleted. To delete, name the workflows (``--state`` and/or
``--id``) and add ``--delete``; it then asks you to type the number of workflows to confirm. There
is deliberately no ``--yes``.

    python -m gtaf_factory.scripts.delete_workflows --state FAILED            # preview only
    python -m gtaf_factory.scripts.delete_workflows --state FAILED --delete   # asks before deleting
    python -m gtaf_factory.scripts.delete_workflows --id a45c59a7 --delete
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import String, cast, delete, func, select
from sqlalchemy.orm import Session

from gtaf_factory.database.models import Workflow
from gtaf_factory.database.models.agent_execution import AgentExecution
from gtaf_factory.database.models.workflow import WorkflowState
from gtaf_factory.factory_common.colour import hint, paint
from gtaf_factory.orchestrator.workflows.deletion import OWNED_MODELS, evaluation_running


@dataclass(frozen=True)
class Preview:
    workflow_id: uuid.UUID
    name: str
    state: str
    created: str
    rows: dict[str, int]
    cost: object
    evaluating: bool


def select_workflows(
    db: Session, states: Sequence[str], id_prefixes: Sequence[str]
) -> list[Workflow]:
    """Workflows in any of ``states`` or whose id starts with any of ``id_prefixes``."""
    conditions = []
    if states:
        conditions.append(Workflow.current_state.in_([WorkflowState(s.upper()) for s in states]))
    for prefix in id_prefixes:
        conditions.append(cast(Workflow.workflow_id, String).like(f"{prefix.lower()}%"))
    if not conditions:
        return []
    from sqlalchemy import or_

    return list(db.scalars(select(Workflow).where(or_(*conditions)).order_by(Workflow.created_at)))


def preview(db: Session, workflows: Sequence[Workflow]) -> list[Preview]:
    out = []
    for w in workflows:
        counts = {
            table.__tablename__: db.scalar(
                select(func.count()).select_from(table).where(table.workflow_id == w.workflow_id)
            )
            or 0
            for table in OWNED_MODELS
        }
        cost = db.scalar(
            select(func.sum(AgentExecution.estimated_cost)).where(
                AgentExecution.workflow_id == w.workflow_id
            )
        )
        out.append(
            Preview(
                w.workflow_id,
                w.name or "",
                w.current_state.value,
                w.created_at.strftime("%Y-%m-%d %H:%M"),
                counts,
                cost,
                evaluation_running(db, w.workflow_id),
            )
        )
    return out


def delete_workflows(db: Session, workflow_ids: Sequence[uuid.UUID]) -> None:
    """Delete the workflows and their rows in foreign-key order (the caller commits)."""
    if not workflow_ids:
        return
    for table in OWNED_MODELS:  # already in foreign-key order
        db.execute(delete(table).where(table.workflow_id.in_(workflow_ids)))
    db.execute(delete(Workflow).where(Workflow.workflow_id.in_(workflow_ids)))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m gtaf_factory.scripts.delete_workflows", description=__doc__
    )
    parser.add_argument("--state", action="append", default=[], help="e.g. FAILED (repeatable)")
    parser.add_argument("--id", action="append", default=[], help="a workflow id or prefix")
    parser.add_argument("--delete", action="store_true", help="really delete (asks to confirm)")
    args = parser.parse_args(argv)
    if not args.state and not args.id:
        parser.error("name the workflows: --state STATE and/or --id ID")

    from gtaf_factory.database.session import SessionLocal

    with SessionLocal() as db:
        found = select_workflows(db, args.state, args.id)
        if not found:
            print(paint("No matching workflows.", "muted"))
            return 0
        items = preview(db, found)
        for item in items:
            rows = ", ".join(f"{n} {name}" for name, n in item.rows.items())
            cost = "unknown" if item.cost is None else f"${item.cost}"
            print(
                f"{str(item.workflow_id)[:8]}  {item.created}  {item.state:<12}  {item.name[:40]}"
            )
            print(f"          {rows}; cost {cost}")
            if item.evaluating:
                print(paint("          its evaluation is running now", "warn"))
        print(f"\n{len(found)} workflow(s) match.")
        if not args.delete:
            print(hint("Preview only. Add --delete to delete them (you will be asked to confirm)."))
            return 0
        print(
            paint(
                "This is permanent. The workflows' cost disappears from the spend totals; "
                "GitLab branches and merge requests are not touched.",
                "warn",
            )
        )
        if any(item.evaluating for item in items):
            print(
                paint(
                    "Deleting now makes a running evaluation fail, and what it has spent is "
                    "wasted.",
                    "warn",
                )
            )
        answer = input(
            f"Type {len(found)} to delete {len(found)} workflow(s), anything else cancels: "
        )
        if answer.strip() != str(len(found)):
            print(paint("Cancelled. Nothing was deleted.", "warn"))
            return 1
        delete_workflows(db, [w.workflow_id for w in found])
        db.commit()
        print(paint(f"Deleted {len(found)} workflow(s).", "pass"))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
