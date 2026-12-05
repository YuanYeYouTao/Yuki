"""Event rendering is pure: retire selected representations, rebuild public windows.

One chat event's public text is now a function of its own stored facts plus the
renderer settings. The trigger is frozen in that pure form; prepared quotes, the
attachment index and voice material ride only in the request tail.
``model_context_selections`` existed only because the same event could render to
different bytes; with pure rendering its immutability check can no longer fire and the
table, its source trigger and the replay that read it are removed.

Every current public window was frozen by the old renderer (prepared trigger bodies,
reply target names, cause Space names). A prepared form cannot be turned back into the
pure form without guessing, so no chunk is rewritten: every valid
``prompt_projections`` head is invalidated (``event_render_purity``), its chunks are
retired by the existing ``prompt_projection_retire_chunks`` trigger, and each
Conversation rebuilds its window from its events on the next turn. Checkpoint
summaries, generations, paid Work journals, compact receipts and model invocations are
not touched.

Group file messages have no platform message ID; a quote of one is linked through the
upload's ``file_id`` recorded on the outbound event. The new partial index keeps that
lookup to Yuki's unreferenced outbound events of one Conversation.

Frozen SQL only; this migration imports no runtime module. Downgrade restores the empty
0170 table, its indexes and source trigger and drops the new index; the discarded
selections are not restored and the invalidated windows rebuild under the old code.
"""

from alembic import op

revision = "0171"
down_revision = "0170"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS context_selection_source_changed")
    op.execute("DROP TABLE model_context_selections")
    op.execute(
        "UPDATE prompt_projections SET tail_ordinal=0, item_count=0, byte_size=2, "
        "revision=revision+1, invalidated_reason='event_render_purity' "
        "WHERE invalidated_reason IS NULL"
    )
    op.execute(
        "CREATE INDEX ix_chat_events_unreferenced_outbound "
        "ON chat_events (canonical_conversation_id, id) "
        "WHERE direction = 'outbound' AND native_message_id IS NULL "
        "AND suppression_status = 'keeper'"
    )


def downgrade() -> None:
    op.execute("DROP INDEX ix_chat_events_unreferenced_outbound")
    op.execute(
        "CREATE TABLE model_context_selections ("
        "id INTEGER NOT NULL, view_key VARCHAR(64) NOT NULL, "
        "conversation_id VARCHAR(36) NOT NULL, generation INTEGER NOT NULL, "
        "source_key VARCHAR(256) NOT NULL, event_ids_json TEXT NOT NULL, "
        "payload_json TEXT NOT NULL, created_at DATETIME NOT NULL, "
        "min_event_id INTEGER DEFAULT '0' NOT NULL, max_event_id INTEGER DEFAULT '0' NOT NULL, "
        "PRIMARY KEY (id), "
        "CONSTRAINT uq_context_selection_source UNIQUE (view_key, source_key), "
        "FOREIGN KEY(conversation_id) REFERENCES canonical_conversations (id) ON DELETE CASCADE)"
    )
    op.execute("CREATE INDEX ix_context_selection_view ON model_context_selections (view_key, id)")
    op.execute(
        "CREATE INDEX ix_context_selection_scope "
        "ON model_context_selections (conversation_id, generation)"
    )
    op.execute(
        "CREATE INDEX ix_context_selection_range "
        "ON model_context_selections (view_key, generation, max_event_id, id)"
    )
    op.execute(
        """CREATE TRIGGER context_selection_source_changed
    AFTER UPDATE OF prompt_source_revision ON canonical_conversations
    WHEN OLD.prompt_source_revision IS NOT NEW.prompt_source_revision
    BEGIN
        DELETE FROM model_context_selections WHERE conversation_id=NEW.id;
    END"""
    )
