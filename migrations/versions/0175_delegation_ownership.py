"""Persist actual callers and one release's selected native operations.

Older operations retain their original evidence. Today's parent cannot prove
their issuer. The target Work's privacy deletion removes its release selections.
"""

import sqlalchemy as sa
from alembic import op

revision = "0175"
down_revision = "0174"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("external_agent_operations", sa.Column("issuer_work_id", sa.String(36)))
    op.add_column("external_agent_operations", sa.Column("host_call_key", sa.String(256)))
    op.create_index(
        "ix_external_agent_operations_call",
        "external_agent_operations",
        ["issuer_work_id", "host_call_key"],
    )
    # Earlier attempts are facts, including duplicate and retryable failures.
    # The registration writer checks the receipts of this exact callback only.
    op.execute(
        """
        CREATE INDEX ix_external_agent_operations_answer ON external_agent_operations (
            instance_id,
            json_extract(command_json, '$.arguments.operation_id'),
            CAST(json_extract(command_json, '$.arguments.native_request_id') AS TEXT),
            json_extract(command_json, '$.arguments.connection_id'),
            session_id
        ) WHERE action = 'respond'
        """
    )
    op.create_table(
        "external_agent_releases",
        sa.Column("id", sa.String(256), primary_key=True),
        sa.Column(
            "work_id",
            sa.String(36),
            sa.ForeignKey("runtime_work.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("issuer_work_id", sa.String(36)),
        sa.Column("host_call_key", sa.String(256), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("targets_json", sa.Text(), nullable=False),
    )
    op.create_index(
        "ix_external_agent_releases_call",
        "external_agent_releases",
        ["issuer_work_id", "host_call_key"],
    )


def downgrade() -> None:
    op.drop_table("external_agent_releases")
    op.drop_index("ix_external_agent_operations_answer", table_name="external_agent_operations")
    op.drop_index("ix_external_agent_operations_call", table_name="external_agent_operations")
    op.drop_column("external_agent_operations", "host_call_key")
    op.drop_column("external_agent_operations", "issuer_work_id")
