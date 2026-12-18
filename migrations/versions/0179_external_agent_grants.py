"""Device owners grant one Person new delegations on one instance from one group (#865)."""

import sqlalchemy as sa
from alembic import op

revision = "0179"
down_revision = "0178"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "external_agent_grants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "instance_id",
            sa.String(36),
            sa.ForeignKey("external_agent_instances.id", ondelete="CASCADE"),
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
        sa.Column(
            "space_binding_id",
            sa.String(36),
            sa.ForeignKey("space_bindings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("label", sa.Text, nullable=False),
        sa.Column("scope_json", sa.Text, nullable=False),
        sa.Column("environment_json", sa.Text, nullable=False),
        sa.Column("request_id", sa.String(256), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoke_request_id", sa.String(256)),
    )
    op.create_index(
        "ix_external_agent_grants_instance",
        "external_agent_grants",
        ["instance_id", "grantee_person_id"],
    )
    op.create_index(
        "ix_external_agent_grants_grantee",
        "external_agent_grants",
        ["grantee_person_id", "space_binding_id"],
    )
    op.create_index("ix_external_agent_grants_owner", "external_agent_grants", ["owner_person_id"])
    # A grant's operations and live records, without scanning every operation's JSON.
    op.execute(
        "CREATE INDEX ix_external_agent_operations_grant ON external_agent_operations "
        "(json_extract(source_json, '$.grant_id'), work_id)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_external_agent_operations_grant")
    op.drop_table("external_agent_grants")
