"""Store explicit changes of a personal Work's conversation, separate from its execution."""

import sqlalchemy as sa
from alembic import op

revision = "0178"
down_revision = "0177"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runtime_work_moves",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "work_id",
            sa.String(36),
            sa.ForeignKey("runtime_work.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "conversation_id",
            sa.String(36),
            sa.ForeignKey("canonical_conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("generation", sa.Integer, nullable=False),
        sa.Column("after_event_id", sa.Integer, nullable=False),
        sa.Column("actor_person_id", sa.String(36), nullable=False),
        sa.Column("previous_id", sa.String(36)),
        sa.Column("command_key", sa.String(256), nullable=False, unique=True),
    )
    op.create_index(
        "ix_runtime_moves_destination",
        "runtime_work_moves",
        ["conversation_id", "generation", "work_id"],
    )
    op.create_index("ix_runtime_moves_work", "runtime_work_moves", ["work_id"])


def downgrade() -> None:
    op.drop_table("runtime_work_moves")
