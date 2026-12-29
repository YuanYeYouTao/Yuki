"""Atomic accounting shared by a root task and all its workers."""

from sqlalchemy import and_, or_, select, true
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_tree import budget_root_id


class WorkBudgetExceeded(ValueError):
    """No provider request or tool may be dispatched after a failed reservation."""


async def limit(
    session: AsyncSession, root_id: str, *, models: int | None, tools: int | None
) -> None:
    """Record a caller's explicit total limits on a newly admitted root Work."""
    await session.execute(
        insert(budgets)
        .values(root_id=root_id, models=0, tools=0, model_limit=models, tool_limit=tools)
        .on_conflict_do_update(
            index_elements=[budgets.c.root_id],
            set_={"model_limit": models, "tool_limit": tools},
        )
    )


async def charge(session: AsyncSession, identity: str, *, models: int, tools: int) -> None:
    await charge_root(session, await budget_root_id(session, identity), models=models, tools=tools)


async def charge_root(session: AsyncSession, root: str, *, models: int, tools: int) -> None:
    """The root was resolved in this same writer, including for a child activation."""
    if models < 0 or tools < 0:
        raise ValueError("invalid_work_budget_charge")
    if not models and not tools:
        return
    # An old Work without a budget starts at its existing counts. For an
    # established tree, charge only the shared counters under the original limits.
    accepted = await session.scalar(
        insert(budgets)
        .from_select(
            ("root_id", "models", "tools"),
            select(work.c.id, work.c.model_requests + models, work.c.tool_calls + tools).where(
                work.c.id == root
            ),
        )
        .on_conflict_do_update(
            index_elements=[budgets.c.root_id],
            set_={"models": budgets.c.models + models, "tools": budgets.c.tools + tools},
            where=and_(
                or_(
                    budgets.c.model_limit.is_(None),
                    budgets.c.models + models <= budgets.c.model_limit,
                )
                if models
                else true(),
                or_(
                    budgets.c.tool_limit.is_(None),
                    budgets.c.tools + tools <= budgets.c.tool_limit,
                )
                if tools
                else true(),
            ),
        )
        .returning(budgets.c.root_id)
    )
    if accepted is None:
        raise WorkBudgetExceeded("work_total_budget_exhausted")
