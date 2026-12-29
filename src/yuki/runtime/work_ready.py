"""Root selection and mailbox eligibility, shared by the scheduler and live turns."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, func, or_, select, text

from yuki.runtime.subagent_schema import children
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_schema_v1 import inputs, work

if TYPE_CHECKING:
    from yuki.runtime.work_repository import WorkLease, WorkRepository


# Match the SQLite partial index used to seek the next eligible conversation.
runnable = text("(runtime_work.state IN ('queued', 'running')) = 1")


def runnable_roots() -> Select[Any]:
    """Execution eligibility independent of the conversation's current lease."""
    return (
        select(
            work.c.id,
            work.c.conversation_id,
            work.c.generation,
            work.c.source_key,
            work.c.source_json,
            work.c.goal,
            work.c.revision,
            work.c.state,
        )
        .outerjoin(recovery, recovery.c.work_id == work.c.id)
        .where(
            runnable,
            or_(
                func.json_extract(work.c.source_json, "$.owner").in_(
                    ("plugin_invocation", "automation", "plugin_background")
                ),
                func.json_extract(work.c.source_json, "$.origin").in_(
                    ("user_message", "autonomous_group", "self_initiative")
                ),
            ),
            work.c.id.not_in(select(children.c.work_id)),
            or_(recovery.c.work_id.is_(None), recovery.c.not_before <= time.time()),
        )
        .order_by(work.c.updated, work.c.id)
    )


def pending_mail(query: Select[Any], conversation_id: Any) -> Select[Any]:
    """Seek only this scope's pending mailbox. Ordinary progress is not an input."""
    return (
        query.join_from(work, inputs, inputs.c.work_id == work.c.id)
        .where(
            inputs.c.conversation_id == conversation_id,
            inputs.c.state == "pending",
            inputs.c.ready.is_(True),
            inputs.c.kind.in_(("message", "control", "subagent")),
        )
        .order_by(None)
    )


def eligible_mail(conversation_id: str) -> Select[Any]:
    roots = runnable_roots().where(work.c.conversation_id == conversation_id)
    return pending_mail(roots, conversation_id).with_only_columns(inputs.c.id)


async def another_mailbox_ready(
    repository: WorkRepository,
    lease: WorkLease,
    work_id: str,
    presented: list[int],
) -> bool:
    """A new, independent input can interrupt one activation after pairing.

    A handed-off fragment or another observation of the same event must not
    split its dispatcher's turn. Mail present at selection already competed for
    that slot. Only a newly eligible input warrants changing the selected order.
    """
    prior = func.json_each(lease.initial_mail).table_valued("value")
    query = eligible_mail(lease.conversation_id).where(
        work.c.id != work_id,
        inputs.c.id.not_in(select(prior.c.value)),
        or_(inputs.c.event_id.is_(None), inputs.c.event_id.not_in(presented)),
    )
    async with repository.database.read_session() as reader:
        return await reader.scalar(query.limit(1)) is not None
