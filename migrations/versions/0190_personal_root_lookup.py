"""Find a person's original Work roots independently of their current entries."""

from alembic import op

revision = "0190"
down_revision = "0189"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX ix_runtime_work_root_actor_state ON runtime_work "
        "(CAST(json_extract(source_json, '$.actor_person_id') AS TEXT), state, id) "
        "WHERE parent_work_id IS NULL"
    )


def downgrade() -> None:
    op.drop_index("ix_runtime_work_root_actor_state", table_name="runtime_work")
