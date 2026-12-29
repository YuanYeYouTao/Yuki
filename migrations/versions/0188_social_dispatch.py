"""Retain dispatch authority only for newly admitted, original Social effects."""

import sqlalchemy as sa
from alembic import op

revision = "0188"
down_revision = "0187"
branch_labels = None
depends_on = None

_TABLE = "social_operation_receipts"


def upgrade() -> None:
    # The existing unique (source_turn_id, tool_call_id) still names each part.
    # No old layout or partial success confers authority to send.
    op.add_column(_TABLE, sa.Column("parent_operation_id", sa.String(36)))
    op.add_column(_TABLE, sa.Column("dispatch_source_json", sa.Text()))
    op.add_column(_TABLE, sa.Column("next_part", sa.Integer()))
    op.create_index(
        "ix_social_dispatch_ready", _TABLE, ["id"], sqlite_where=sa.text("next_part IS NOT NULL")
    )
    op.create_index(
        "ix_social_dispatch_claims", _TABLE, ["status"], sqlite_where=sa.text("status='executing'")
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT 1 FROM social_operation_receipts WHERE dispatch_source_json IS NOT NULL LIMIT 1"
        )
    ):
        raise RuntimeError("0187 cannot reconcile admitted deliveries. Keep their receipts.")
    op.drop_index("ix_social_dispatch_ready", table_name=_TABLE)
    op.drop_index("ix_social_dispatch_claims", table_name=_TABLE)
    op.drop_column(_TABLE, "next_part")
    op.drop_column(_TABLE, "dispatch_source_json")
    op.drop_column(_TABLE, "parent_operation_id")
