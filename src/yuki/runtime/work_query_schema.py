"""Current indexes for scoped Work metadata, separate from the frozen schema."""

from typing import Any

from sqlalchemy import Index, func, literal_column, text

from yuki.runtime.work_schema_v1 import WORK_STATES, inputs, work

SOURCE_SCOPE_FIELDS = (
    "actor_person_id",
    "origin",
    "plugin_id",
    "delegation_id",
    "execution_boundary",
    "principal_kind",
    "initiative_run_id",
)

INPUT_REPAIR_INDEX_NAME = "ix_runtime_work_inputs_abandoned"
INPUT_REPAIR_INDEX_SQL = (
    f"CREATE INDEX {INPUT_REPAIR_INDEX_NAME} ON runtime_work_inputs (id) "
    "WHERE state = 'pending' AND ready IS 0"
)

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


def source_scope_column(key: str) -> Any:
    # Literal paths must match the SQLite expression index. These are fixed
    # internal field names, never supplied by the caller.
    if key not in SOURCE_SCOPE_FIELDS and key != "actor_user_id":
        raise ValueError("invalid_work_source_field")
    return func.json_extract(work.c.source_json, literal_column(f"'$.{key}'"))


Index(
    "ix_runtime_work_query_scope_updated",
    work.c.conversation_id,
    work.c.generation,
    *(source_scope_column(key) for key in SOURCE_SCOPE_FIELDS),
    work.c.updated.desc(),
    work.c.id.desc(),
)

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
