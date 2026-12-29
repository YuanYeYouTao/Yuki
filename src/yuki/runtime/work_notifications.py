"""Resolve the inverse of personal Work access at the original writer fence.

Only current Person roots and original conversation IDs are used for routing.
No device lookup, history scan or post-commit I/O. Views still authorize reads.
"""

from __future__ import annotations

from functools import cache
from typing import Any

from sqlalchemy import Row, Select, bindparam, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.canonical_db_models import CanonicalConversationModel as Conversation
from yuki.identity.person_identity import person_root_id
from yuki.persistence import commit_hints
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_tree import ancestors, budget_root_id, budget_root_query, rooted_tree


def _private_owner() -> Any:
    return case((Conversation.kind == "private", person_root_id(Conversation.person_id)))


@cache
def work_access_rows() -> Select[Any]:
    # Reuse only the SQL expression, never owners, grants or query results.
    return select(
        work.c.id,
        work.c.conversation_id,
        person_root_id(func.json_extract(work.c.source_json, "$.actor_person_id")).label("actor"),
        _private_owner().label("owner"),
        func.json_extract(work.c.source_json, "$.trigger_event_id").label("trigger"),
    ).join_from(work, Conversation, work.c.conversation_id == Conversation.id)


@cache
def _affected(*, parents: bool) -> Select[Any]:
    key: Any = bindparam("changed_work_id")
    return work_access_rows().where(
        work.c.id.in_(ancestors(key, include_self=True).order_by(None))
        if parents
        else work.c.id == key
    )


async def work_readers(
    session: AsyncSession, identity: str, *, parents: bool = False
) -> list[Row[Any]]:
    return list(await session.execute(_affected(parents=parents), {"changed_work_id": identity}))


@cache
def _budget_cards() -> Select[Any]:
    # Every card, including siblings, projects its original shared budget.
    key: Any = bindparam("changed_work_id")
    tree = rooted_tree(budget_root_query(key))
    # An ordinary JOIN can make SQLite scan all Work rows and probe the small tree.
    # Drive primary-key lookups from this family instead.
    return (
        work_access_rows()
        .add_columns(work.c.parent_work_id)
        .where(work.c.id.in_(select(tree.c.work_id)))
    )


async def changed_cards(
    session: AsyncSession,
    hints: commit_hints.CommitHints,
    identity: str,
    *,
    budget: bool,
    compare_move: bool = False,
    receipt: bool = False,
) -> tuple[str, list[Row[Any]]]:
    """Resolve the budget root once, with its card readers on the same writer fence."""
    if not receipt and not hints.subscribers:
        # A first subscriber can still arrive between this read and COMMIT.
        # Mixed writes also carry an original request receipt, so retain their scope.
        commit_hints.notify_only(session, hints.publish_personal)
        return (await budget_root_id(session, identity) if budget else identity), []
    query = _budget_cards() if budget else _affected(parents=False)
    if compare_move:
        query = query.add_columns(
            func.json_extract(work.c.checkpoint_json, "$.move_id").label("move_id")
        )
    cards = list(await session.execute(query, {"changed_work_id": identity}))
    root = next(row.id for row in cards if row.parent_work_id is None) if budget else identity
    return root, cards


def mark_card(
    session: AsyncSession,
    row: Row[Any],
    *,
    delivery: bool = False,
    details_only: bool = False,
    step: commit_hints.StepChange | None = None,
) -> None:
    commit_hints.mark_work_change(
        session,
        row.id,
        people={p for p in (row.actor, row.owner) if p is not None},
        conversations={row.conversation_id},
        delivery=delivery and row.trigger is not None,
        details_only=details_only,
        step=step,
    )


def mark_works(session: AsyncSession, readers: list[Row[Any]], *, delivery: bool = False) -> None:
    for row in readers:
        mark_card(session, row, delivery=delivery)


def mark_effect(
    session: AsyncSession,
    readers: list[Row[Any]],
    identity: str,
    kind: str,
    *,
    inserted: bool,
    updated: float,
) -> None:
    # The shared budget changes every card. Only the invocation owner has a new step.
    for row in readers:
        step = (
            commit_hints.StepChange(inserted=inserted, updated=updated)
            if row.id == identity and kind == "tool"
            else None
        )
        mark_card(session, row, details_only=row.id != identity, step=step)


async def mark_input(
    session: AsyncSession,
    identity: str | None,
    conversation: str,
    *,
    standalone: bool,
    foreground: bool,
    resume: bool,
) -> None:
    if foreground:
        commit_hints.mark_change(session, "delivery", conversation=conversation)
    if standalone and identity is not None:
        for card in await work_readers(session, identity):
            mark_card(session, card, delivery=resume, details_only=not resume)
        commit_hints.scope_commit(session)


async def admission_people(session: AsyncSession, conversation: str, actor: str | None) -> set[str]:
    """The first admission has no Work row to follow yet."""
    owner, current = (
        await session.execute(
            select(_private_owner(), person_root_id(actor))
            .select_from(Conversation)
            .where(Conversation.id == conversation)
        )
    ).one()
    return {p for p in (owner, current) if p is not None}


@cache
def _delivery_cards() -> Select[Any]:
    return work_access_rows().where(
        work.c.id
        == select(deliveries.c.work_id)
        .where(deliveries.c.id == bindparam("operation_id"))
        .scalar_subquery()
    )


async def delivery_readers(session: AsyncSession, operation_id: str) -> list[Row[Any]]:
    """Follow the accepted operation key even if the caller has already gone."""
    return list(await session.execute(_delivery_cards(), {"operation_id": operation_id}))
