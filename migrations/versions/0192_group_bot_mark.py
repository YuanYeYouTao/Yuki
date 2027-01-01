"""Keep a manual bot mark on the observed account in its physical group."""

import sqlalchemy as sa
from alembic import op

revision = "0192"
down_revision = "0191"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "account_space_profiles",
        sa.Column("bot_marked", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "account_space_profiles",
        sa.Column("bot_revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
    )


def downgrade() -> None:
    op.drop_column("account_space_profiles", "bot_revision")
    op.drop_column("account_space_profiles", "bot_marked")
