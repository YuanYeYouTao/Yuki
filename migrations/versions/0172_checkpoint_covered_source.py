"""A public checkpoint is retired only by a change to a source it covers (#768).

The checkpoint query required the projection's ``source_revision`` to equal the
Conversation's ``prompt_source_revision``. Every event update advances that one
counter, including the transcript of a new voice message the checkpoint never
covered, so a paid checkpoint was dropped and the next turn re-read the whole
generation and bought another public compact.

The event triggers now retire the summary themselves when the changed event lies
after the projection's generation start and at or below its coverage (content,
transcript, metadata, deletion, moving between Conversations), and the owner
trigger retires it when the Conversation's kind, person or space changes. Newer
events still advance the source revision and rebuild the raw window. The query no
longer compares source revisions.

The old triggers did not record whether a covered event changed, so a checkpoint
whose projection revision is already stale stays retired: its summary is cleared,
as the next commit under the old code would have done. Valid checkpoints, raw
windows, generations, paid compact receipts and Work journals are not touched.

Frozen SQL only; this migration imports no runtime module. Downgrade removes the
retirement statements; checkpoints that survived unrelated changes become stale
again under the old query.
"""

from alembic import op

revision = "0172"
down_revision = "0171"
branch_labels = None
depends_on = None

_RETIRE = """
    UPDATE prompt_projections
    SET selected_summary_text=NULL, selected_summary_coverage=0,
        selected_summary_kind=NULL, selected_summary_renderer=NULL
    WHERE selected_summary_text IS NOT NULL AND {scope};"""
_COVERS = "starts_after_event_id < {event} AND selected_summary_coverage >= {event}"
_EVENT = "conversation_id IN (OLD.canonical_conversation_id, NEW.canonical_conversation_id)"
_RETIREMENTS = {
    name: _RETIRE.format(scope=scope)
    for name, scope in {
        "prompt_projection_event_delete": (
            f"conversation_id=OLD.canonical_conversation_id AND {_COVERS.format(event='OLD.id')}"
        ),
        "prompt_projection_event_update": f"{_EVENT} AND {_COVERS.format(event='OLD.id')}",
        "prompt_projection_audio_update": (
            f"conversation_id=NEW.canonical_conversation_id AND {_COVERS.format(event='NEW.id')}"
        ),
        "prompt_projection_owner_update": "conversation_id=NEW.id",
        "prompt_projection_event_metadata_update": (
            f"{_EVENT} AND (({_COVERS.format(event='OLD.id')}) "
            f"OR ({_COVERS.format(event='NEW.id')}))"
        ),
    }.items()
}


def _replace(transform) -> None:
    connection = op.get_bind()
    for name in _RETIREMENTS:
        (sql,) = connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
        ).one()
        connection.exec_driver_sql(f'DROP TRIGGER "{name}"')
        connection.exec_driver_sql(transform(name, sql))


def upgrade() -> None:
    _replace(lambda name, sql: sql.replace("BEGIN", "BEGIN" + _RETIREMENTS[name], 1))
    op.execute(
        "UPDATE prompt_projections SET selected_summary_text=NULL, selected_summary_coverage=0, "
        "selected_summary_kind=NULL, selected_summary_renderer=NULL "
        "WHERE selected_summary_text IS NOT NULL AND source_revision IS NOT ("
        "SELECT prompt_source_revision FROM canonical_conversations "
        "WHERE canonical_conversations.id=prompt_projections.conversation_id)"
    )


def downgrade() -> None:
    _replace(lambda name, sql: sql.replace(_RETIREMENTS[name], "", 1))
