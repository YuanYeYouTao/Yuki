"""Distil facts from episodes nightly; drop the hourly extraction and the rebuild (#798).

``memory_jobs`` only queued events for the extraction; the events themselves stay in
``chat_events``, where self-reflection reads them. Stored overrides of the
``memory.rebuild_*`` settings go with the rebuild tables.

``memory_distill_pending`` queues the episodes Dream still has to read for lasting facts.
It starts empty, which is the starting point: episodes written before the upgrade are not
read again. Existing Dream runs already planned their consolidation, so they are marked so.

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
        "memory_rebuild_runs",
        """CREATE TABLE "memory_rebuild_runs" (
	original_selection_json TEXT,
	original_selection_hash VARCHAR(64),
	id INTEGER NOT NULL,
	public_id VARCHAR(36) NOT NULL,
	status VARCHAR(24) NOT NULL,
	selection_json TEXT NOT NULL,
	selection_hash VARCHAR(64) NOT NULL,
	snapshot_max_event_id INTEGER NOT NULL,
	snapshot_created_at DATETIME NOT NULL,
	scan_checkpoint_occurred_at DATETIME,
	scan_checkpoint_event_id INTEGER,
	commit_checkpoint_event_id INTEGER,
	commit_checkpoint_claim_index INTEGER,
	created_by_user_id VARCHAR(64),
	extraction_fingerprint VARCHAR(64) NOT NULL,
	plan_statistics_json TEXT NOT NULL,
	extraction_requests INTEGER NOT NULL,
	consolidation_requests INTEGER NOT NULL,
	input_tokens INTEGER NOT NULL,
	output_tokens INTEGER NOT NULL,
	latency_milliseconds INTEGER NOT NULL,
	error_category VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	started_at DATETIME,
	review_ready_at DATETIME,
	commit_started_at DATETIME,
	completed_at DATETIME,
	cancelled_at DATETIME,
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_rebuild_runs_public_id UNIQUE (public_id),
	CONSTRAINT ck_memory_rebuild_snapshot CHECK (snapshot_max_event_id >= 0),
	CONSTRAINT ck_memory_rebuild_usage_nonnegative CHECK (extraction_requests >= 0 AND consolidation_requests >= 0 AND input_tokens >= 0 AND output_tokens >= 0 AND latency_milliseconds >= 0),
	CONSTRAINT ck_memory_rebuild_run_status CHECK (status IN ('planned','extracting','extraction_paused','review','committing','commit_paused','completed','cancelled','failed'))
)""",
        (
            "CREATE INDEX ix_memory_rebuild_runs_created_by ON memory_rebuild_runs (created_by_user_id)",
            "CREATE INDEX ix_memory_rebuild_runs_status_created ON memory_rebuild_runs (status, created_at)",
        ),
    ),
    (
        "memory_jobs",
        """CREATE TABLE memory_jobs (
	id INTEGER NOT NULL,
	event_id INTEGER NOT NULL,
	conversation_key VARCHAR(255) NOT NULL,
	canonical_person_id VARCHAR(36),
	canonical_space_id VARCHAR(36),
	status VARCHAR(16) NOT NULL,
	attempts INTEGER NOT NULL,
	next_attempt_at DATETIME NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	error_category VARCHAR(64),
	processing_source VARCHAR(16) DEFAULT 'live' NOT NULL,
	rebuild_run_id INTEGER,
	outcome VARCHAR(32),
	completed_at DATETIME,
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_jobs_event UNIQUE (event_id),
	CONSTRAINT ck_memory_jobs_owner CHECK ((canonical_person_id IS NOT NULL AND canonical_space_id IS NULL) OR (canonical_person_id IS NULL AND canonical_space_id IS NOT NULL)),
	CONSTRAINT ck_memory_jobs_status CHECK (status IN ('pending', 'processing', 'done', 'failed')),
	CONSTRAINT ck_memory_jobs_processing_source CHECK (processing_source IN ('live', 'rebuild')),
	CONSTRAINT ck_memory_jobs_outcome CHECK (outcome IS NULL OR outcome IN ('claims_applied', 'candidates_staged', 'no_claims', 'all_rejected', 'already_processed')),
	FOREIGN KEY(event_id) REFERENCES chat_events (id) ON DELETE CASCADE,
	FOREIGN KEY(canonical_person_id) REFERENCES persons (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(canonical_space_id) REFERENCES spaces (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
	FOREIGN KEY(rebuild_run_id) REFERENCES memory_rebuild_runs (id) ON DELETE SET NULL
)""",
        (
            "CREATE INDEX ix_memory_jobs_canonical_person_id ON memory_jobs (canonical_person_id)",
            "CREATE INDEX ix_memory_jobs_canonical_space_id ON memory_jobs (canonical_space_id)",
            "CREATE INDEX ix_memory_jobs_conversation ON memory_jobs (conversation_key, id)",
            "CREATE INDEX ix_memory_jobs_status_next ON memory_jobs (status, next_attempt_at)",
        ),
    ),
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
    op.execute(
        "CREATE TABLE memory_distill_pending (fact_id INTEGER NOT NULL, PRIMARY KEY (fact_id), "
        "FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE)"
    )
    op.execute("ALTER TABLE memory_dream_runs ADD COLUMN organize_planned_at DATETIME")
    op.execute("UPDATE memory_dream_runs SET organize_planned_at = created_at")
    op.execute(
        "ALTER TABLE memory_dream_clusters ADD COLUMN step VARCHAR(16) DEFAULT 'organize' NOT NULL "
        "CONSTRAINT ck_memory_dream_clusters_step CHECK (step IN ('distill','organize'))"
    )


def downgrade() -> None:
    op.execute("DELETE FROM memory_dream_clusters WHERE step = 'distill'")
    op.execute("ALTER TABLE memory_dream_clusters DROP COLUMN step")
    op.execute("ALTER TABLE memory_dream_runs DROP COLUMN organize_planned_at")
    op.execute("DROP TABLE memory_distill_pending")
    for _table, create, indexes in _DROPPED:
        op.execute(create)
        for statement in indexes:
            op.execute(statement)
