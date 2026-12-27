"""Keep the subscription account and estimated credits of each model call."""

import sqlalchemy as sa
from alembic import op

revision = "0185"
down_revision = "0184"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Today's profiles cannot establish who paid for an earlier request or at what rate.
    op.add_column("model_invocations", sa.Column("plan_account", sa.String(), nullable=True))
    op.add_column("model_invocations", sa.Column("plan_credits", sa.Float(), nullable=True))
    op.create_index(
        "ix_model_invocations_plan_created",
        "model_invocations",
        ["plan_account", "created_at"],
        sqlite_where=sa.text("plan_account != ''"),
    )


def downgrade() -> None:
    op.drop_index("ix_model_invocations_plan_created", table_name="model_invocations")
    op.drop_column("model_invocations", "plan_credits")
    op.drop_column("model_invocations", "plan_account")
