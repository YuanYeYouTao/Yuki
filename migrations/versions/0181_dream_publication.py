"""Keep the last Dream publication boundary and pending edits to published views.

Only the latest finished run needs an initial boundary. Audit creation time is
the recorded write time even when a memory refers to a much older message.
"""

import sqlalchemy as sa
from alembic import op

revision = "0181"
down_revision = "0180"
branch_labels = None
depends_on = None

_INDEX = "ix_memory_dream_runs_published_state_event_id"
_TIME_INDEX = "ix_memory_dream_runs_published_at"
_PENDING = (
    ("memory_facts", "prompt_before_title", sa.Text),
    ("memory_resident_sets", "prompt_before_json", sa.Text),
    ("memory_episode_indexes", "prompt_before_json", sa.Text),
    ("memory_profiles", "prompt_before_version", sa.Integer),
)


def upgrade() -> None:
    op.add_column("memory_dream_runs", sa.Column("published_state_event_id", sa.Integer()))
    op.add_column("memory_dream_runs", sa.Column("published_at", sa.DateTime(timezone=True)))
    op.execute(
        """
        UPDATE memory_dream_runs
        SET published_at = completed_at, published_state_event_id = (
            SELECT COALESCE(MAX(id), 0) FROM memory_fact_state_events
            WHERE created_at <= memory_dream_runs.completed_at
        )
        WHERE id = (
            SELECT id FROM memory_dream_runs
            WHERE status IN ('completed', 'partial_failed') AND completed_at IS NOT NULL
            ORDER BY completed_at DESC, id DESC LIMIT 1
        )
        """
    )
    op.create_index(_INDEX, "memory_dream_runs", ["published_state_event_id"])
    op.create_index(_TIME_INDEX, "memory_dream_runs", ["published_at"])
    for table, column, kind in _PENDING:
        op.add_column(table, sa.Column(column, kind()))
        op.create_index(
            f"ix_{table}_{column}", table, ["id"], sqlite_where=sa.text(f"{column} IS NOT NULL")
        )
    op.create_table(
        "memory_prompt_members",
        sa.Column(
            "space_id",
            sa.String(36),
            sa.ForeignKey("spaces.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("person_ids_json", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("memory_prompt_members")
    for table, column, _ in reversed(_PENDING):
        op.drop_index(f"ix_{table}_{column}", table_name=table)
        op.drop_column(table, column)
    op.drop_index(_TIME_INDEX, table_name="memory_dream_runs")
    op.drop_column("memory_dream_runs", "published_at")
    op.drop_index(_INDEX, table_name="memory_dream_runs")
    op.drop_column("memory_dream_runs", "published_state_event_id")
