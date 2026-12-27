"""Retire the local proposer, preserving accepted runs and both operator switches."""

import sqlalchemy as sa
from alembic import op

revision = "0186"
down_revision = "0185"
branch_labels = None
depends_on = None


def _replace_bindings(*owner_checks: str, projection: str) -> None:
    op.rename_table("autonomy_bindings", "autonomy_bindings_old")
    op.create_table(
        "autonomy_bindings",
        sa.Column("conversation_id", sa.String(36), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("master_enabled", sa.Boolean(), nullable=False),
        sa.Column("external_enabled", sa.Boolean(), nullable=False),
        sa.Column("effective_owner", sa.String(16), nullable=False),
        sa.Column("controller_epoch", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("fallback_reason", sa.String(128), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("conversation_id", "generation"),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["canonical_conversations.id"], ondelete="RESTRICT"
        ),
        sa.CheckConstraint("generation >= 1 AND controller_epoch >= 0 AND revision >= 1"),
        *(sa.CheckConstraint(check) for check in owner_checks),
    )
    op.execute(f"""
        INSERT INTO autonomy_bindings
        SELECT conversation_id, generation, master_enabled, external_enabled, {projection}
        FROM autonomy_bindings_old
    """)
    op.drop_table("autonomy_bindings_old")


def upgrade() -> None:
    # Since 0168 runs reference their original Conversation independently of this selector.
    _replace_bindings(
        "effective_owner = 'off' OR "
        "(effective_owner = 'semantic' AND master_enabled = 1 AND external_enabled = 1)",
        projection="""
            CASE WHEN effective_owner = 'legacy' THEN 'off' ELSE effective_owner END,
            controller_epoch + (effective_owner = 'legacy'),
            revision + (effective_owner = 'legacy'),
            CASE WHEN effective_owner = 'legacy' THEN NULL ELSE fallback_reason END,
            CASE WHEN effective_owner = 'legacy' THEN CURRENT_TIMESTAMP ELSE updated_at END
        """,
    )
    op.execute("""
        DELETE FROM runtime_config_overrides WHERE config_key IN (
            'conversation.autonomous_admission_threshold',
            'conversation.autonomous_batch_limit',
            'conversation.autonomous_presence_window_seconds'
        )
    """)


def downgrade() -> None:
    if (
        op.get_bind()
        .exec_driver_sql(
            "SELECT 1 FROM autonomy_bindings WHERE master_enabled = 1 AND effective_owner = 'off' LIMIT 1"
        )
        .first()
    ):
        raise RuntimeError(
            "0185 cannot represent master-on with no proposer. Restore code forward."
        )
    _replace_bindings(
        "effective_owner IN ('off', 'legacy', 'semantic')",
        "(master_enabled = 0 AND effective_owner = 'off') OR "
        "(master_enabled = 1 AND effective_owner IN ('legacy', 'semantic'))",
        "effective_owner != 'semantic' OR external_enabled = 1",
        projection="effective_owner, controller_epoch, revision, fallback_reason, updated_at",
    )
