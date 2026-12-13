"""Keep the original scope of a cancelled prompt across reconnects."""

import sqlalchemy as sa
from alembic import op

revision = "0177"
down_revision = "0176"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runtime_prompt_cancellations",
        sa.Column(
            "event_id",
            sa.Integer(),
            sa.ForeignKey("chat_events.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("affected_json", sa.Text(), nullable=False),
        sa.Column("withdrawn", sa.Boolean(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("runtime_prompt_cancellations")
