"""Worker execution records and Work media; relations belong to Work."""

import sqlalchemy as sa

from yuki.runtime.work_budget_schema import budgets as budgets
from yuki.runtime.work_schema_v1 import work

children = sa.Table(
    "runtime_subagents",
    work.metadata,
    sa.Column("work_id", sa.ForeignKey("runtime_work.id", ondelete="RESTRICT"), primary_key=True),
    sa.Column("source_key", sa.String(256), nullable=False, unique=True),
    sa.Column("brief_json", sa.Text, nullable=False),
    sa.Column("result_json", sa.Text, nullable=False, server_default="{}"),
    sa.Column("owner", sa.String(36)),
    sa.Column("fence", sa.Integer, nullable=False, server_default="0"),
    sa.Column("lease_until", sa.Float, nullable=False, server_default="0"),
    sa.Column("cancel_epoch", sa.Integer, nullable=False, server_default="0"),
    sa.Column("notified_revision", sa.Integer, nullable=False, server_default="0"),
    sa.Column("archived_at", sa.Float),
    # Null: Yuki's own worker. Set: a native agent on a device executes (delegation)
    # or is observed; no Yuki model loop runs for this Work (migration 0159).
    sa.Column("executor_json", sa.Text),
)

# A published result whose watermark (``notified_revision``) a write moved on without
# publishing anything (a refused resume restoring the record, a record its parent
# ended itself) keeps the revision it was really published at under this key. A new
# result replaces ``result_json`` and drops it. Private: never shown with the result.
PUBLISHED_REVISION = "published_revision"
# The device event a delegation's stored result was settled from (none when no native
# event settled it: a cancel, a refused input). Private like the revision above.
RESULT_EVENT = "result_event"
# The revision the stored result was published at (its ``worker-result`` notice key).
result_revision = sa.func.coalesce(
    sa.func.json_extract(children.c.result_json, f"$.{PUBLISHED_REVISION}"),
    children.c.notified_revision,
)


# The stored result is the child's current one: published for its present revision, no
# later round (a resume, a turn its native owner started) has reopened it since, and it
# is the state the child is in. A watermark moved without a result (``watermark``) keeps
# an earlier result: still current when the record was restored to it (a refused
# resume), not once its parent ended a later round itself (a release while it ran).
current_result = (
    (children.c.notified_revision == work.c.revision)
    & (children.c.result_json != "{}")
    & (sa.func.json_extract(children.c.result_json, "$.state") == work.c.state)
)


def watermark(revision: object) -> dict[str, object]:
    """Values moving the watermark to ``revision`` without a new result.

    An unpublished ``{}`` stays empty; a revision already kept is not overwritten.
    """
    return {
        "notified_revision": revision,
        "result_json": sa.case(
            (
                (children.c.result_json != "{}")
                & (children.c.notified_revision != revision)
                & sa.func.json_extract(children.c.result_json, f"$.{PUBLISHED_REVISION}").is_(
                    None
                ),
                sa.func.json_set(
                    children.c.result_json,
                    f"$.{PUBLISHED_REVISION}",
                    children.c.notified_revision,
                ),
            ),
            else_=children.c.result_json,
        ),
    }


sa.Index(
    "ix_runtime_subagents_unarchived",
    children.c.lease_until,
    children.c.work_id,
    sqlite_where=children.c.archived_at.is_(None),
)

media = sa.Table(
    "runtime_work_media",
    work.metadata,
    sa.Column("sha256", sa.String(64), primary_key=True),
    sa.Column("content", sa.LargeBinary, nullable=False),
)

media_refs = sa.Table(
    "runtime_work_media_refs",
    work.metadata,
    sa.Column("work_id", sa.ForeignKey("runtime_work.id", ondelete="CASCADE"), primary_key=True),
    sa.Column("sha256", sa.ForeignKey("runtime_work_media.sha256"), primary_key=True),
)
