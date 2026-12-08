"""Drop dead schema; index the lookups that scanned whole tables (#813, #783, #784, #815).

Dead storage, with no reader or writer in the code:

* seven tables: ``memory_recall_receipts``, ``memory_recall_items``,
  ``memory_activation_states``, ``memory_reflection_jobs``, ``memory_dream_runtime``,
  ``runtime_automation_budgets`` and ``processed_events``;
* ``runtime_work_journal.archived_journal_json``: the 0141 cutover kept the retired
  journal there so ``WorkJournal.invalidate`` could restore it; nothing calls that;
* ``model_context_observations.parent_sources_json``: its only writer always stores
  ``[]``. Its delete and update triggers walked every row's parents recursively, so a
  privacy-generation change, which deletes all older observations in one writer, cost
  O(N^2). The update trigger only deleted descendants and goes. The delete trigger keeps
  its one real statement: an observation written before 2026-10-13 may still own
  ``tool_artifact_refs`` rows, released by primary key. The two privacy triggers stop
  resetting the column; SQLite does not check trigger bodies when it drops a column,
  so they are rewritten first.

New indexes:

* the six foreign-key children of ``chat_events`` that had none, so deleting a
  Person's events (``ON DELETE`` cascade and ``SET NULL``) seeks instead of scanning
  each child table once per event;
* ``ix_runtime_work_open_scope``: a Conversation generation's open Work in creation
  order, partial on the non-terminal states, for the per-turn ``active``/``available``
  reads and for ``cancel_in_session``. Queries spell the same literal term;
* ``ix_external_agent_operations_instance`` for a device's operations on connect and
  disconnect, and the instance cascade.

Dropped ``chat_events`` indexes: ``ix_chat_events_sender_time``, ``ix_chat_events_group_time``,
``ix_chat_events_private_peer_time`` and ``ix_chat_events_bot_scope_private_id``. Of the
statements the test suites issue, only the frozen 0141 backfill, which runs before this
revision, and one test assertion plan through them; the legacy privacy match on
``sender_user_id`` sits inside ``coalesce(... OR ...)`` and cannot use an index. Every
``chat_events`` write paid for them.

Frozen SQL only; this migration imports no runtime module. Downgrade recreates the
dropped tables empty, adds the two columns back (``parent_sources_json`` as ``[]``,
``archived_journal_json`` as NULL; dropped values are not restored), restores the 0172
triggers, drops the new indexes and recreates the dropped ones.
"""

from alembic import op

revision = "0173"
down_revision = "0172"
branch_labels = None
depends_on = None

_DEAD_TABLES = (
    (
        "memory_recall_receipts",
        """CREATE TABLE memory_recall_receipts (
	id INTEGER NOT NULL,
	turn_id VARCHAR(64) NOT NULL,
	conversation_hash VARCHAR(64) DEFAULT '' NOT NULL,
	trigger_hash VARCHAR(64) DEFAULT '' NOT NULL,
	origin VARCHAR(32) NOT NULL,
	mode VARCHAR(16) NOT NULL,
	purpose VARCHAR(16) NOT NULL,
	candidate_count INTEGER DEFAULT '0' NOT NULL,
	selected_count INTEGER DEFAULT '0' NOT NULL,
	injected_count INTEGER DEFAULT '0' NOT NULL,
	used_count INTEGER DEFAULT '0' NOT NULL,
	reinforced_count INTEGER DEFAULT '0' NOT NULL,
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	expires_at DATETIME NOT NULL, runtime_turn_id VARCHAR(64), consumer VARCHAR(24) NOT NULL DEFAULT 'unknown', attribution_status VARCHAR(16) NOT NULL DEFAULT 'unknown' CHECK (attribution_status IN ('unknown','pending','succeeded','failed','skipped')), attribution_reason VARCHAR(32), attribution_completed_at DATETIME, tool_read_success_count INTEGER NOT NULL DEFAULT 0, tool_read_empty_count INTEGER NOT NULL DEFAULT 0, tool_read_ambiguous_count INTEGER NOT NULL DEFAULT 0, tool_read_permission_denied_count INTEGER NOT NULL DEFAULT 0, tool_read_duplicate_count INTEGER NOT NULL DEFAULT 0, tool_read_infrastructure_failure_count INTEGER NOT NULL DEFAULT 0,
	PRIMARY KEY (id),
	CONSTRAINT uq_memory_recall_receipts_turn_id UNIQUE (turn_id),
	CONSTRAINT ck_memory_recall_receipt_mode CHECK (mode IN ('none','lexical','hybrid','overview')),
	CONSTRAINT ck_memory_recall_receipt_purpose CHECK (purpose IN ('background','recall','continuation','verify','correct'))
)""",
        (
            "CREATE INDEX ix_memory_recall_receipts_expires "
            "ON memory_recall_receipts (expires_at, id)",
            "CREATE INDEX ix_memory_recall_receipts_runtime_turn "
            "ON memory_recall_receipts (runtime_turn_id)",
        ),
    ),
    (
        "memory_recall_items",
        """CREATE TABLE memory_recall_items (
	id INTEGER NOT NULL,
	receipt_id INTEGER NOT NULL,
	fact_id INTEGER NOT NULL,
	target_role VARCHAR(32) NOT NULL,
	candidate BOOLEAN DEFAULT 1 NOT NULL,
	selected BOOLEAN DEFAULT 0 NOT NULL,
	injected BOOLEAN DEFAULT 0 NOT NULL,
	used BOOLEAN DEFAULT 0 NOT NULL,
	reinforced BOOLEAN DEFAULT 0 NOT NULL,
	base_rank_score FLOAT DEFAULT '0' NOT NULL,
	subject_score FLOAT DEFAULT '0.5' NOT NULL,
	entity_score FLOAT DEFAULT '0.5' NOT NULL,
	temporal_score FLOAT DEFAULT '0.5' NOT NULL,
	kind_score FLOAT DEFAULT '0.5' NOT NULL,
	activation_score FLOAT DEFAULT '0.5' NOT NULL,
	rerank_score FLOAT DEFAULT '0' NOT NULL,
	selection_reason VARCHAR(64) DEFAULT '' NOT NULL,
	injected_at DATETIME,
	used_at DATETIME,
	reinforced_at DATETIME, attribution_evaluated BOOLEAN NOT NULL DEFAULT 0,
	PRIMARY KEY (id),
	FOREIGN KEY(receipt_id) REFERENCES memory_recall_receipts (id) ON DELETE CASCADE,
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	CONSTRAINT uq_memory_recall_item_fact UNIQUE (receipt_id, fact_id)
)""",
        ("CREATE INDEX ix_memory_recall_items_fact ON memory_recall_items (fact_id, receipt_id)",),
    ),
    (
        "memory_activation_states",
        """CREATE TABLE memory_activation_states (
	fact_id INTEGER NOT NULL,
	activation FLOAT NOT NULL,
	activation_updated_at DATETIME NOT NULL,
	last_recalled_at DATETIME,
	recall_count INTEGER DEFAULT '0' NOT NULL,
	revision INTEGER DEFAULT '0' NOT NULL,
	PRIMARY KEY (fact_id),
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	CONSTRAINT ck_memory_activation_value CHECK (activation BETWEEN 0 AND 1),
	CONSTRAINT ck_memory_activation_recall_count CHECK (recall_count >= 0),
	CONSTRAINT ck_memory_activation_revision CHECK (revision >= 0)
)""",
        (
            "CREATE INDEX ix_memory_activation_last_recalled "
            "ON memory_activation_states (last_recalled_at)",
        ),
    ),
    (
        "memory_reflection_jobs",
        """CREATE TABLE memory_reflection_jobs (
	id INTEGER NOT NULL,
	fingerprint VARCHAR(64) NOT NULL,
	issue_type VARCHAR(24) NOT NULL,
	fact_id INTEGER NOT NULL,
	related_fact_id INTEGER,
	status VARCHAR(16) DEFAULT 'pending' NOT NULL,
	attempts INTEGER DEFAULT '0' NOT NULL,
	max_attempts INTEGER DEFAULT '3' NOT NULL,
	next_attempt_at DATETIME NOT NULL,
	claimed_at DATETIME,
	error_category VARCHAR(64),
	created_at DATETIME NOT NULL,
	updated_at DATETIME NOT NULL,
	completed_at DATETIME,
	PRIMARY KEY (id),
	FOREIGN KEY(fact_id) REFERENCES memory_facts (id) ON DELETE CASCADE,
	FOREIGN KEY(related_fact_id) REFERENCES memory_facts (id) ON DELETE SET NULL,
	CONSTRAINT uq_memory_reflection_jobs_fingerprint UNIQUE (fingerprint),
	CONSTRAINT ck_memory_reflection_jobs_issue_type CHECK (issue_type IN ('duplicate','contested','attribution')),
	CONSTRAINT ck_memory_reflection_jobs_status CHECK (status IN ('pending','processing','completed','failed')),
	CONSTRAINT ck_memory_reflection_jobs_attempts CHECK (attempts >= 0 AND max_attempts BETWEEN 1 AND 20)
)""",
        (
            "CREATE INDEX ix_memory_reflection_jobs_fact_issue "
            "ON memory_reflection_jobs (fact_id, issue_type)",
            "CREATE INDEX ix_memory_reflection_jobs_status_claimed "
            "ON memory_reflection_jobs (status, claimed_at, id)",
            "CREATE INDEX ix_memory_reflection_jobs_status_next "
            "ON memory_reflection_jobs (status, next_attempt_at)",
        ),
    ),
    (
        "memory_dream_runtime",
        """CREATE TABLE memory_dream_runtime (
	id INTEGER NOT NULL,
	initialized_at DATETIME NOT NULL,
	PRIMARY KEY (id)
)""",
        (),
    ),
    (
        "runtime_automation_budgets",
        """CREATE TABLE "runtime_automation_budgets" (
	run_id INTEGER NOT NULL,
	models INTEGER DEFAULT '0' NOT NULL,
	tools INTEGER DEFAULT '0' NOT NULL,
	model_limit INTEGER,
	tool_limit INTEGER,
	PRIMARY KEY (run_id),
	CONSTRAINT ck_automation_work_budget CHECK (models >= 0 AND tools >= 0),
	FOREIGN KEY(run_id) REFERENCES automation_runs (id) ON DELETE CASCADE
)""",
        (),
    ),
    (
        "processed_events",
        """CREATE TABLE processed_events (
	event_key VARCHAR(64) NOT NULL,
	processed_at DATETIME NOT NULL,
	expires_at DATETIME NOT NULL,
	PRIMARY KEY (event_key)
)""",
        ("CREATE INDEX ix_processed_events_expires_at ON processed_events (expires_at)",),
    ),
)

_INDEXES = (
    "CREATE INDEX ix_runtime_work_inputs_event ON runtime_work_inputs (event_id)",
    "CREATE INDEX ix_memory_tool_receipts_trigger_event ON memory_tool_receipts (trigger_event_id)",
    "CREATE INDEX ix_memory_fact_relations_source_event ON memory_fact_relations (source_event_id)",
    "CREATE INDEX ix_memory_fact_state_events_source_event "
    "ON memory_fact_state_events (source_event_id)",
    "CREATE INDEX ix_context_observation_source_event "
    "ON model_context_observations (source_event_id)",
    "CREATE INDEX ix_memory_rebuild_proposals_event ON memory_rebuild_proposals (event_id)",
    "CREATE INDEX ix_runtime_work_open_scope "
    "ON runtime_work (conversation_id, generation, created, id) "
    "WHERE state NOT IN ('completed', 'failed', 'cancelled')",
    "CREATE INDEX ix_external_agent_operations_instance ON external_agent_operations (instance_id)",
)

_UNUSED_CHAT_EVENT_INDEXES = (
    "CREATE INDEX ix_chat_events_group_time ON chat_events (group_id, occurred_at)",
    "CREATE INDEX ix_chat_events_sender_time ON chat_events (sender_user_id, occurred_at)",
    "CREATE INDEX ix_chat_events_private_peer_time ON chat_events "
    "(private_peer_user_id, occurred_at)",
    "CREATE INDEX ix_chat_events_bot_scope_private_id ON chat_events "
    "(bot_user_id, scope_type, private_peer_user_id, id)",
)

_OBSERVATION_DELETE = """CREATE TRIGGER context_observation_delete
    AFTER DELETE ON model_context_observations
    BEGIN
        DELETE FROM tool_artifact_refs WHERE owner_kind='observation' AND owner_id=OLD.id;
    END"""

# The 0172 triggers, restored by downgrade.
_DESCENDANTS = """(WITH RECURSIVE dependent(id) AS (
    SELECT id FROM model_context_observations
    WHERE EXISTS (SELECT 1 FROM json_each(parent_sources_json)
        WHERE json_extract(value,'$[0]')=OLD.id)
    UNION
    SELECT child.id FROM model_context_observations AS child,
        json_each(child.parent_sources_json) AS parent
        JOIN dependent ON json_extract(parent.value,'$[0]')=dependent.id
) SELECT id FROM dependent)"""
_RETIRE_DESCENDANTS = f"""DELETE FROM tool_artifact_refs WHERE owner_kind='observation'
            AND owner_id IN {_DESCENDANTS};

        DELETE FROM model_context_observations WHERE id IN {_DESCENDANTS};"""
_OBSERVATION_DELETE_0172 = f"""CREATE TRIGGER context_observation_delete
    AFTER DELETE ON model_context_observations
    BEGIN
        {_RETIRE_DESCENDANTS}
        DELETE FROM tool_artifact_refs WHERE owner_kind='observation' AND owner_id=OLD.id;

    END"""
_OBSERVED = (
    "id",
    "conversation_id",
    "generation",
    "actor_id",
    "read_scope",
    "source_key",
    "source_event_id",
    "version",
    "payload_json",
    "parent_sources_json",
    "summary_view_key",
)
_OBSERVED_COLUMNS = ", ".join(_OBSERVED)
_OBSERVED_CHANGED = " OR ".join(f"OLD.{key} IS NOT NEW.{key}" for key in _OBSERVED)
_OBSERVATION_UPDATE_0172 = f"""CREATE TRIGGER context_observation_update
    AFTER UPDATE OF {_OBSERVED_COLUMNS} ON model_context_observations
    WHEN {_OBSERVED_CHANGED}
    BEGIN
        {_RETIRE_DESCENDANTS}
    END"""


# The privacy triggers also reset the parent column of compact dispatch facts.
_PRIVACY = ("context_observation_privacy", "context_observation_privacy_initial")
_INVALIDATED = """payload_json='{"phase":"invalidated"}',"""
_PARENT_RESET = " parent_sources_json='[]',"


def _replace_privacy(transform) -> None:
    connection = op.get_bind()
    for name in _PRIVACY:
        (sql,) = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
        ).one()
        connection.exec_driver_sql(f'DROP TRIGGER "{name}"')
        connection.exec_driver_sql(transform(sql))


def upgrade() -> None:
    for table, _create, _indexes in reversed(_DEAD_TABLES):
        op.execute(f'DROP TABLE "{table}"')
    op.execute("ALTER TABLE runtime_work_journal DROP COLUMN archived_journal_json")
    op.execute("DROP TRIGGER context_observation_update")
    op.execute("DROP TRIGGER context_observation_delete")
    op.execute(_OBSERVATION_DELETE)
    _replace_privacy(lambda sql: sql.replace(_INVALIDATED + _PARENT_RESET, _INVALIDATED, 1))
    op.execute("ALTER TABLE model_context_observations DROP COLUMN parent_sources_json")
    for statement in _INDEXES:
        op.execute(statement)
    for statement in _UNUSED_CHAT_EVENT_INDEXES:
        op.execute(f"DROP INDEX {statement.split()[2]}")


def downgrade() -> None:
    for statement in _UNUSED_CHAT_EVENT_INDEXES:
        op.execute(statement)
    for statement in _INDEXES:
        op.execute(f"DROP INDEX {statement.split()[2]}")
    op.execute(
        "ALTER TABLE model_context_observations "
        "ADD COLUMN parent_sources_json TEXT DEFAULT '[]' NOT NULL"
    )
    _replace_privacy(lambda sql: sql.replace(_INVALIDATED, _INVALIDATED + _PARENT_RESET, 1))
    op.execute("DROP TRIGGER context_observation_delete")
    op.execute(_OBSERVATION_DELETE_0172)
    op.execute(_OBSERVATION_UPDATE_0172)
    op.execute("ALTER TABLE runtime_work_journal ADD COLUMN archived_journal_json TEXT")
    for _table, create, indexes in _DEAD_TABLES:
        op.execute(create)
        for statement in indexes:
            op.execute(statement)
