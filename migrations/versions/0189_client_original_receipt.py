"""Reverse lookup of a personal request from its own ingress receipt."""

import sqlalchemy as sa
from alembic import op

revision = "0189"
down_revision = "0188"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing completions already have their exact event as result_resource_id.
    # Leave older incomplete requests unmapped rather than decoding transport keys.
    op.add_column("canonical_event_receipts", sa.Column("client_request_id", sa.String(36)))
    op.create_index(
        "ix_control_message_event",
        "control_command_receipts",
        ["result_resource_id"],
        sqlite_where=sa.text("operation_kind = 'client.message'"),
    )


def downgrade() -> None:
    op.drop_index("ix_control_message_event", table_name="control_command_receipts")
    op.drop_column("canonical_event_receipts", "client_request_id")
