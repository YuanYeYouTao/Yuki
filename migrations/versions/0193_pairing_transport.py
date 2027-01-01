"""Deduplicate pre-chat pairing via the existing command receipt.

Older receipts have no proven transport namespace, so leave them unassigned.
"""

import sqlalchemy as sa
from alembic import op

revision = "0193"
down_revision = "0192"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("control_command_receipts", sa.Column("ingress_fingerprint", sa.String(64)))
    op.create_index(
        "uq_control_receipt_ingress",
        "control_command_receipts",
        ["ingress_fingerprint"],
        unique=True,
        sqlite_where=sa.text("ingress_fingerprint IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_control_receipt_ingress", table_name="control_command_receipts")
    op.drop_column("control_command_receipts", "ingress_fingerprint")
