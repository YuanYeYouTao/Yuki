"""A computer's owner lets one Person use one ability of it (owner decision of 2026-12-25).

Kept apart from ``external_agent_grants``: neither kind of access opens or ends the other.
"""

import sqlalchemy as sa
from alembic import op

revision = "0183"
down_revision = "0182"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "client_device_grants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "device_id",
            sa.String(36),
            sa.ForeignKey("client_devices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "owner_person_id",
            sa.String(36),
            sa.ForeignKey("persons.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "grantee_person_id",
            sa.String(36),
            sa.ForeignKey("persons.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("access", sa.String(32), nullable=False),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("request_id", sa.String(256), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoke_request_id", sa.String(256)),
    )
    op.create_index("ix_client_device_grants_device", "client_device_grants", ["device_id"])
    op.create_index("ix_client_device_grants_owner", "client_device_grants", ["owner_person_id"])
    op.create_index(
        "ix_client_device_grants_grantee", "client_device_grants", ["grantee_person_id"]
    )


def downgrade() -> None:
    op.drop_table("client_device_grants")
