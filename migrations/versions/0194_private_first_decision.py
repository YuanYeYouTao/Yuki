"""Track interrupted ordinary private first decisions on the original admission."""

import sqlalchemy as sa
from alembic import op

revision = "0194"
down_revision = "0193"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ordinary_turn_admissions", sa.Column("decision_failure", sa.String(128)))
    op.create_index(
        "ix_ordinary_decision_failure",
        "ordinary_turn_admissions",
        ["conversation_id", "generation", "event_id"],
        sqlite_where=sa.text("decision_failure IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_ordinary_decision_failure", table_name="ordinary_turn_admissions")
    op.drop_column("ordinary_turn_admissions", "decision_failure")
