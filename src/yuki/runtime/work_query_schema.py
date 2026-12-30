"""Current indexes for scoped Work metadata, separate from the frozen schema."""

from typing import Any

from sqlalchemy import ColumnElement, Index, Text, and_, func, literal_column, or_, text

from yuki.runtime.work_schema_v1 import WORK_STATES, inputs, work
from yuki.runtime.work_source import SOURCE_SCOPE_FIELDS

INPUT_REPAIR_INDEX_NAME = "ix_runtime_work_inputs_abandoned"
Index(
    INPUT_REPAIR_INDEX_NAME,
    inputs.c.id,
    sqlite_where=text("state = 'pending' AND ready IS 0"),
)


def work_statuses(status: str) -> tuple[str, ...]:
    terminal = {"completed", "failed", "cancelled"}
    if status not in {"active", "terminal"}:
        raise ValueError("invalid_work_query_status")
    return tuple(state for state in WORK_STATES if (state in terminal) == (status == "terminal"))


def user_request_root() -> ColumnElement[bool]:
    """Only goals opened for the message, excluding work borrowing its authority."""
    return and_(
        work.c.parent_work_id.is_(None),
        source_scope_column("origin") == "user_message",
        func.json_extract(work.c.source_json, "$.observation_id").is_(None),
        func.json_extract(work.c.source_json, "$.owner").is_(None),
        func.json_extract(work.c.source_json, "$.delivery_contract").is_(None),
    )


def question_root() -> ColumnElement[bool]:
    """Goals whose question their person may answer by quoting it, whoever opened them."""
    return or_(
        user_request_root(),
        and_(
            work.c.parent_work_id.is_(None),
            source_scope_column("origin").in_(("plugin_background", "scheduled_automation")),
            source_scope_column("principal_kind") == "person",
            func.json_extract(work.c.source_json, "$.observation_id").is_(None),
        ),
    )


def source_scope_column(key: str) -> Any:
    # Literal paths must match the SQLite expression index. These are fixed
    # internal field names, never supplied by the caller.
    if key not in SOURCE_SCOPE_FIELDS and key != "actor_user_id":
        raise ValueError("invalid_work_source_field")
    return func.json_extract(work.c.source_json, literal_column(f"'$.{key}'"))


_RECENT_SCOPE = (
    work.c.conversation_id,
    work.c.generation,
    *(source_scope_column(key) for key in SOURCE_SCOPE_FIELDS),
    work.c.updated.desc(),
    work.c.id.desc(),
)

Index("ix_runtime_work_query_scope_updated", *_RECENT_SCOPE)

# Without the named key, SQLite can pick the equally selective general
# prefix (depending on creation order) and visit every newer unnamed Work.
_HAS_GOAL = work.c.goal != literal_column("''")
NAMED_GOAL = _HAS_GOAL == literal_column("1")
Index("ix_runtime_work_named_scope", _HAS_GOAL, *_RECENT_SCOPE, sqlite_where=NAMED_GOAL)

Index("ix_runtime_work_query_updated", work.c.updated.desc(), work.c.id.desc())

Index(
    "ix_runtime_work_ready_scope",
    literal_column("(state IN ('queued', 'running'))"),
    work.c.conversation_id,
    work.c.updated,
    work.c.id,
    sqlite_where=text("(state IN ('queued', 'running')) = 1"),
)

# A Conversation generation's open Work in creation order. Queries spell this exact
# literal: SQLite matches a partial index term by term, never through bound parameters.
OPEN_WORK = text("runtime_work.state NOT IN ('completed', 'failed', 'cancelled')")
Index(
    "ix_runtime_work_open_scope",
    work.c.conversation_id,
    work.c.generation,
    work.c.created,
    work.c.id,
    sqlite_where=text("state NOT IN ('completed', 'failed', 'cancelled')"),
)

# Deleting a chat event finds the Work inputs it anchors (ON DELETE SET NULL).
Index("ix_runtime_work_inputs_event", inputs.c.event_id)

Index(
    "ix_runtime_work_query_state_updated",
    work.c.state,
    work.c.updated.desc(),
    work.c.id.desc(),
)


def root_actor_column() -> Any:
    # Match the text affinity of the Person family subquery. Without the cast,
    # SQLite cannot probe this expression index for IN (SELECT persons.id ...).
    return source_scope_column("actor_person_id").cast(Text)


Index(
    "ix_runtime_work_root_actor_state",
    root_actor_column(),
    work.c.state,
    work.c.id,
    sqlite_where=work.c.parent_work_id.is_(None),
)
