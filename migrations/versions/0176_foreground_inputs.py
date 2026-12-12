"""Keep direct input disposition distinct from delivery to the temporary Main.

Legacy messages have no proven disposition. A competing ordinary admission
identifies the precise model response it interrupted, including across restart.
"""

import sqlalchemy as sa
from alembic import op

revision = "0176"
down_revision = "0175"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runtime_work_inputs", sa.Column("disposition", sa.String(16)))
    op.add_column("runtime_work_inputs", sa.Column("effect_key", sa.String(256)))
    op.create_index(
        "ix_work_inputs_foreground",
        "runtime_work_inputs",
        ["disposition", "work_id", "event_id"],
        sqlite_where=sa.text("disposition IS NOT NULL"),
    )
    op.add_column("ordinary_turn_admissions", sa.Column("interrupted_request", sa.String(256)))
    op.create_index(
        "ix_ordinary_interrupted",
        "ordinary_turn_admissions",
        ["interrupted_request"],
        sqlite_where=sa.text("interrupted_request IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_ordinary_interrupted", table_name="ordinary_turn_admissions")
    op.drop_column("ordinary_turn_admissions", "interrupted_request")
    op.drop_index("ix_work_inputs_foreground", table_name="runtime_work_inputs")
    op.drop_column("runtime_work_inputs", "effect_key")
    op.drop_column("runtime_work_inputs", "disposition")
