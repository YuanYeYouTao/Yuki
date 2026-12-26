"""Skills and the published directory (#958), memory write-time index (#955), reported drawing cost (#956)."""

import sqlalchemy as sa
from alembic import op

revision = "0184"
down_revision = "0183"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_invocations", sa.Column("route_head_id", sa.String(64), nullable=True))
    op.add_column("model_invocations", sa.Column("reported_cost", sa.Float(), nullable=True))
    op.create_index(
        "ix_memory_fact_state_events_written",
        "memory_fact_state_events",
        ["action", "created_at", "fact_id"],
    )
    op.create_table(
        "skills",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(64), nullable=False, unique=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("common", sa.Boolean, nullable=False),
        sa.Column("pinned", sa.Boolean, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column(
            "teacher_person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="SET NULL")
        ),
        sa.Column("source_url", sa.Text),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("use_count", sa.Integer, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("status IN ('active','retired')", name="ck_skills_status"),
        sa.CheckConstraint("common OR teacher_person_id IS NOT NULL", name="ck_skills_owner"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_skills_teacher", "skills", ["teacher_person_id"])
    op.create_table(
        "skill_versions",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            "skill_id", sa.Integer, sa.ForeignKey("skills.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("purpose", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column(
            "author_person_id", sa.String(36), sa.ForeignKey("persons.id", ondelete="SET NULL")
        ),
        sa.Column(
            "source_event_id", sa.Integer, sa.ForeignKey("chat_events.id", ondelete="SET NULL")
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("skill_id", "version", name="uq_skill_versions_number"),
    )
    op.create_index("ix_skill_versions_author", "skill_versions", ["author_person_id"])
    op.create_index("ix_skill_versions_source", "skill_versions", ["source_event_id"])
    op.create_table(
        "skill_installs",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column(
            "person_id",
            sa.String(36),
            sa.ForeignKey("persons.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_url", sa.Text, nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("purpose", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
    )
    op.create_index("ix_skill_installs_person_id", "skill_installs", ["person_id"])
    op.create_table(
        "skill_directories",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column(
            "person_id",
            sa.String(36),
            sa.ForeignKey("persons.id", ondelete="CASCADE"),
            unique=True,
        ),
        sa.Column("entries_json", sa.Text, nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("model_invocations", "route_head_id")
    op.drop_column("model_invocations", "reported_cost")
    op.drop_index("ix_memory_fact_state_events_written", table_name="memory_fact_state_events")
    op.drop_table("skill_installs")
    op.drop_table("skill_directories")
    op.drop_table("skill_versions")
    op.drop_table("skills")
