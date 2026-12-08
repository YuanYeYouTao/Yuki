"""Current indexes without mutating the frozen 0056 table declarations."""

from typing import Any

from sqlalchemy import Connection, and_, func, or_, text
from sqlalchemy.dialects import sqlite

from yuki.runtime.work_schema_v1 import effects

INVOCATION_INDEXES = {
    "ix_runtime_effects_domain_ref": "CREATE INDEX IF NOT EXISTS ix_runtime_effects_domain_ref "
    "ON runtime_work_effects (json_extract(receipt_json, '$.invocation.original_domain_ref'), "
    "work_id)",
}


def lifecycle_role_clause() -> Any:
    # Only an explicit JSON boolean false proves an observation. Legacy
    # missing/null roles remain conservative, rather than inventing safety.
    return (
        func.coalesce(func.json_type(effects.c.receipt_json, "$.outcome.side_effecting"), "missing")
        != "false"
    )


def _known_native_final_clause() -> Any:
    receipt = effects.c.receipt_json

    def field_type(name: str) -> Any:
        return func.coalesce(func.json_type(receipt, "$." + name), "missing")

    domain = and_(
        effects.c.kind == "final",
        field_type("outcome") == "missing",
        field_type("result") == "missing",
        field_type("status") == "missing",
        field_type("ok") == "missing",
    )
    accepted = and_(
        effects.c.state == "accepted",
        field_type("transport_accepted") == "true",
        field_type("error") == "missing",
        field_type("pending").in_(("missing", "false")),
        field_type("uncertain").in_(("missing", "false")),
        field_type("executed").in_(("missing", "true")),
        field_type("mutation_committed").in_(("missing", "true")),
    )
    refused = and_(
        effects.c.state == "failed",
        field_type("error") == "text",
        func.coalesce(func.json_extract(receipt, "$.error"), "") == "delivery_not_dispatched",
        field_type("executed") == "false",
        field_type("mutation_committed") == "false",
        field_type("transport_accepted") == "missing",
        field_type("pending").in_(("missing", "false")),
        field_type("uncertain").in_(("missing", "false")),
    )
    return and_(domain, or_(accepted, refused))


def _unknown_historical_outcome_clause() -> Any:
    receipt = effects.c.receipt_json
    kind = func.coalesce(func.json_type(receipt, "$.outcome"), "missing")
    value = func.json_extract(receipt, "$.outcome")
    absent = or_(kind.in_(("missing", "null")), value == "{}")
    malformed: list[Any] = [~kind.in_(("object", "missing", "null"))]
    for field in (
        "ok",
        "pending",
        "uncertain",
        "side_effecting",
        "executed",
        "retryable",
        "mutation_committed",
    ):
        allowed = (
            ("missing", "true", "false", "null")
            if field == "mutation_committed"
            else ("missing", "true", "false")
        )
        malformed.append(
            ~func.coalesce(func.json_type(receipt, "$.outcome." + field), "missing").in_(allowed)
        )
    malformed.append(
        ~func.coalesce(func.json_type(receipt, "$.outcome.status"), "missing").in_(
            ("missing", "null", "text")
        )
    )
    meaningful = or_(
        func.coalesce(func.json_type(receipt, "$.outcome.ok"), "missing").in_(("true", "false")),
        func.coalesce(func.json_type(receipt, "$.outcome.pending"), "missing") == "true",
        func.coalesce(func.json_type(receipt, "$.outcome.uncertain"), "missing") == "true",
        func.coalesce(func.json_type(receipt, "$.outcome.side_effecting"), "missing") == "false",
    )
    malformed.append(and_(~absent, ~meaningful))
    # Migration 0101 gave every legacy receipt a canonical outcome; one that
    # is still absent (other than an exact final transport receipt) is unknown.
    return and_(~_known_native_final_clause(), or_(*malformed, absent))


def _unresolved_clause() -> Any:
    malformed = _unknown_historical_outcome_clause()
    unresolved = or_(
        or_(
            func.json_extract(effects.c.receipt_json, "$.outcome.pending") == 1,
            func.json_extract(effects.c.receipt_json, "$.outcome.status").in_(
                ("running", "queued", "waiting")
            ),
        ),
        func.json_extract(effects.c.receipt_json, "$.outcome.uncertain") == 1,
        func.json_extract(effects.c.receipt_json, "$.outcome.status").in_(("unknown", "uncertain")),
        effects.c.state.in_(("prepared", "unknown")),
        malformed,
    )
    # A versioned intent whose T2 never committed was never dispatched: it is
    # not an unknown effect. Legacy prepared rows keep the conservative fence.
    never_dispatched = and_(
        effects.c.state == "prepared",
        # NULL-safe: a legacy row without metadata must stay inside the fence.
        func.coalesce(func.json_extract(effects.c.receipt_json, "$.invocation.version"), 0) == 1,
        func.coalesce(func.json_extract(effects.c.receipt_json, "$.invocation.dispatch_started"), 1)
        == 0,
    )
    unresolved = and_(unresolved, ~never_dispatched)
    return and_(or_(lifecycle_role_clause(), malformed), unresolved)


# An effect whose outcome the Work still has to learn. Queries spell this literal:
# SQLite matches a partial index term by term, never through bound parameters, so it
# reads the index below instead of evaluating every historical receipt. Migration 0174
# freezes the same text.
UNRESOLVED_EFFECT_SQL = str(
    _unresolved_clause().compile(dialect=sqlite.dialect(), compile_kwargs={"literal_binds": True})
)
UNRESOLVED_EFFECT = text(UNRESOLVED_EFFECT_SQL)


def install_indexes(connection: Connection) -> None:
    definitions = {
        "work_key": "work_id, effect_key",
        "work_updated": "work_id, updated DESC, effect_key DESC",
        "work_state": "work_id, state, effect_key",
        **{
            f"work_{field}": f"work_id, json_extract(receipt_json, '$.outcome.{field}'), effect_key"
            for field in ("pending", "uncertain", "run_id")
        },
    }
    for suffix, columns in definitions.items():
        connection.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS ix_runtime_effects_{suffix} "
            f"ON runtime_work_effects ({columns})"
        )
    for statement in INVOCATION_INDEXES.values():
        connection.exec_driver_sql(statement)
    connection.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_runtime_effects_work_unresolved "
        f"ON runtime_work_effects (work_id, effect_key) WHERE {UNRESOLVED_EFFECT_SQL}"
    )
