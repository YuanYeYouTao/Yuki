"""Index enabled bot lookup and the named subset of the Work directory."""

from alembic import op

revision = "0191"
down_revision = "0190"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX ix_account_assignments_yuki_status ON account_assignments "
        "(kind, status, account_id) WHERE kind IN ('yuki') AND status = 'active'"
    )
    op.execute(
        "CREATE INDEX ix_runtime_work_named_scope ON runtime_work "
        "((goal != ''), conversation_id, generation, json_extract(source_json, '$.actor_person_id'), "
        "json_extract(source_json, '$.origin'), json_extract(source_json, '$.plugin_id'), "
        "json_extract(source_json, '$.delegation_id'), "
        "json_extract(source_json, '$.execution_boundary'), "
        "json_extract(source_json, '$.principal_kind'), "
        "json_extract(source_json, '$.initiative_run_id'), updated DESC, id DESC) "
        "WHERE (goal != '') = 1"
    )


def downgrade() -> None:
    op.drop_index("ix_runtime_work_named_scope", table_name="runtime_work")
    op.drop_index("ix_account_assignments_yuki_status", table_name="account_assignments")
