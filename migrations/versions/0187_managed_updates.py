"""Persist installer-owned offers and per-operation receipts across Bot replacement."""

import sqlalchemy as sa
from alembic import op

revision = "0187"
down_revision = "0186"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_update_offers",
        sa.Column("token", sa.String(36), primary_key=True),
        sa.Column(
            "device_id",
            sa.String(36),
            sa.ForeignKey("client_devices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("target", sa.JSON(), nullable=False),
    )
    op.create_index("ix_client_update_offers_device", "client_update_offers", ["device_id"])
    op.create_table(
        "client_update_operations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("operation_id", sa.String(36), nullable=False, unique=True),
        sa.Column(
            "person_id",
            sa.String(36),
            sa.ForeignKey("persons.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("device_id", sa.String(36)),
        sa.Column("token", sa.Text(), nullable=False),
        sa.Column("target", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_client_update_operations_token", "client_update_operations", ["token", "status"]
    )
    op.create_index(
        "ix_client_update_operations_device", "client_update_operations", ["device_id", "status"]
    )
    op.create_table(
        "client_update_selections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column(
            "person_id",
            sa.String(36),
            sa.ForeignKey("persons.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trigger_event_id", sa.Integer()),
        sa.Column(
            "operation_id",
            sa.String(36),
            sa.ForeignKey("client_update_operations.operation_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.UniqueConstraint(
            "person_id", "request_id", "operation_id", name="uq_client_update_selection"
        ),
    )
    op.create_index(
        "ix_client_update_selections_person", "client_update_selections", ["person_id", "id"]
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM client_update_operations LIMIT 1")):
        raise RuntimeError("0186 cannot preserve installation receipts. Restore code forward.")
    op.drop_table("client_update_selections")
    op.drop_table("client_update_operations")
    op.drop_table("client_update_offers")
