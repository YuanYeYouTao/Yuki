"""A grant names one instance and one Person only (owner decisions of 2026-12-18).

The grantee uses the instance from any conversation, with the owner's own scope rules,
so a grant keeps no group, published scope or environment fingerprint. Existing rows
keep their ID, owner, grantee, label, request and revocation facts.
"""

import sqlalchemy as sa
from alembic import op

revision = "0180"
down_revision = "0179"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("ix_external_agent_grants_grantee", table_name="external_agent_grants")
    with op.batch_alter_table("external_agent_grants", recreate="always") as batch:
        batch.drop_column("space_binding_id")
        batch.drop_column("scope_json")
        batch.drop_column("environment_json")
    op.create_index(
        "ix_external_agent_grants_grantee", "external_agent_grants", ["grantee_person_id"]
    )


def downgrade() -> None:
    # A grant made under 0180 has no group or published scope that 0179 could hold.
    if op.get_bind().exec_driver_sql("SELECT 1 FROM external_agent_grants LIMIT 1").first():
        raise RuntimeError(
            "0180 grants name no group or published scope that 0179 can hold; restore code forward"
        )
    op.drop_index("ix_external_agent_grants_grantee", table_name="external_agent_grants")
    with op.batch_alter_table("external_agent_grants", recreate="always") as batch:
        batch.add_column(
            sa.Column(
                "space_binding_id",
                sa.String(36),
                sa.ForeignKey(
                    "space_bindings.id",
                    name="fk_external_agent_grants_space_binding",
                    ondelete="CASCADE",
                ),
                nullable=False,
            )
        )
        batch.add_column(sa.Column("scope_json", sa.Text, nullable=False))
        batch.add_column(sa.Column("environment_json", sa.Text, nullable=False))
    op.create_index(
        "ix_external_agent_grants_grantee",
        "external_agent_grants",
        ["grantee_person_id", "space_binding_id"],
    )
