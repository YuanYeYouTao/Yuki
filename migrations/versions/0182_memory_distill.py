"""Drop the history rebuild that was never used (#798).

``memory_rebuild_items`` and ``_proposals`` go with the code, and so do stored overrides
of the ``memory.rebuild_*`` settings.

Frozen SQL only; this migration imports no runtime module. Downgrade recreates the
dropped tables empty.
"""

from alembic import op

revision = "0182"
down_revision = "0181"
branch_labels = None
depends_on = None

_DROPPED = (
    (
        "memory_rebuild_items",
        """CREATE TABLE memory_rebuild_items (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	event_id INTEGER NOT NULL,
	status VARCHAR(16) NOT NULL,
	source_event_hash VARCHAR(64) NOT NULL,
	attempts INTEGER DEFAULT '0' NOT NULL,
	claim_count INTEGER DEFAULT '0' NOT NULL,
	next_attempt_at DATETIME,
	error_category VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	PRIMARY KEY (id),
	FOREIGN KEY(run_id) REFERENCES memory_rebuild_runs (id) ON DELETE CASCADE,
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE CASCADE,
	CONSTRAINT uq_memory_rebuild_items_run_event UNIQUE (run_id, event_id),
	CONSTRAINT ck_memory_rebuild_items_attempts CHECK (attempts >= 0),
	CONSTRAINT ck_memory_rebuild_items_claim_count CHECK (claim_count >= 0),
	CONSTRAINT ck_memory_rebuild_item_status CHECK (status IN ('pending','extracting','staged','no_claims','skipped','failed','committed'))
)""",
        (
            "CREATE INDEX ix_memory_rebuild_items_event ON memory_rebuild_items (event_id)",
            "CREATE INDEX ix_memory_rebuild_items_run_status_event ON memory_rebuild_items (run_id, status, event_id)",
        ),
    ),
    (
        "memory_rebuild_proposals",
        """CREATE TABLE "memory_rebuild_proposals" (
	id INTEGER NOT NULL,
	run_id INTEGER NOT NULL,
	item_id INTEGER NOT NULL,
	event_id INTEGER NOT NULL,
	claim_index INTEGER NOT NULL,
	claim_json TEXT NOT NULL,
	claim_hash VARCHAR(64) NOT NULL,
	scope_type VARCHAR(16) NOT NULL,
	subject_user_id VARCHAR(64),
	group_id VARCHAR(64),
	operation VARCHAR(16) NOT NULL,
	kind VARCHAR(16) NOT NULL,
	authority VARCHAR(16) NOT NULL,
	confidence FLOAT NOT NULL,
	review_status VARCHAR(16) NOT NULL,
	commit_status VARCHAR(16) NOT NULL,
	actual_fact_id INTEGER,
	actual_action VARCHAR(32),
	actual_reason_code VARCHAR(64),
	attempts INTEGER DEFAULT '0' NOT NULL,
	next_attempt_at DATETIME,
	error_category VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	reviewed_at DATETIME,
	reviewed_by_user_id VARCHAR(64),
	committed_at DATETIME,
	canonical_subject_person_id VARCHAR(36),
	canonical_subject_space_id VARCHAR(36),
	PRIMARY KEY (id),
	CONSTRAINT ck_memory_rebuild_commit_status CHECK (commit_status IN ('pending','committed','skipped','failed')),
	CONSTRAINT uq_memory_rebuild_proposal_claim UNIQUE (item_id, claim_index),
	CONSTRAINT ck_memory_rebuild_confidence CHECK (confidence BETWEEN 0 AND 1),
	CONSTRAINT ck_memory_rebuild_review_status CHECK (review_status IN ('pending','approved','rejected')),
	CONSTRAINT fk_rebuild_proposal_person FOREIGN KEY(canonical_subject_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	CONSTRAINT fk_rebuild_proposal_space FOREIGN KEY(canonical_subject_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE CASCADE,
	FOREIGN KEY(run_id) REFERENCES memory_rebuild_runs (id) ON DELETE CASCADE,
	FOREIGN KEY(actual_fact_id) REFERENCES memory_facts (id) ON DELETE SET NULL,
	FOREIGN KEY(item_id) REFERENCES memory_rebuild_items (id) ON DELETE CASCADE
)""",
        (
            "CREATE INDEX ix_memory_rebuild_proposals_canonical_person ON memory_rebuild_proposals (canonical_subject_person_id)",
            "CREATE INDEX ix_memory_rebuild_proposals_event ON memory_rebuild_proposals (event_id)",
            "CREATE INDEX ix_memory_rebuild_proposals_group ON memory_rebuild_proposals (group_id)",
            "CREATE INDEX ix_memory_rebuild_proposals_run_commit ON memory_rebuild_proposals (run_id, commit_status)",
            "CREATE INDEX ix_memory_rebuild_proposals_run_review ON memory_rebuild_proposals (run_id, review_status)",
            "CREATE INDEX ix_memory_rebuild_proposals_subject ON memory_rebuild_proposals (subject_user_id)",
        ),
    ),
)


def upgrade() -> None:
    for table, _create, _indexes in reversed(_DROPPED):
        op.execute(f"DROP TABLE {table}")
    op.execute("DELETE FROM runtime_config_overrides WHERE config_key GLOB 'memory.rebuild_*'")


def downgrade() -> None:
    for _table, create, indexes in _DROPPED:
        op.execute(create)
        for statement in indexes:
            op.execute(statement)
