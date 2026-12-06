"""Current event source closure after the original envelope column rename."""

from yuki.conversation.projection_chunks_schema import (
    EVENT_METADATA_COLUMNS_CURRENT as _COLUMNS,
)
from yuki.conversation.projection_chunks_schema import (
    PROJECTION_TRIGGERS_CURRENT as _TRIGGERS,
)

# Native references do not change the frozen content/source fingerprint.
EVENT_METADATA_COLUMNS_CURRENT = tuple(
    "origin_key" if column == "platform_message_id" else column for column in _COLUMNS
)

# Migration 0172: a public checkpoint summarises the events after its generation
# start through its coverage. A change to one of those events, or to the owner of
# the whole Conversation, retires it; a newer event only rebuilds the raw window.
_RETIRE_CHECKPOINT = """
    UPDATE prompt_projections
    SET selected_summary_text=NULL, selected_summary_coverage=0,
        selected_summary_kind=NULL, selected_summary_renderer=NULL
    WHERE selected_summary_text IS NOT NULL AND {scope};"""
_COVERS = "starts_after_event_id < {event} AND selected_summary_coverage >= {event}"
_EVENT_SCOPE = "conversation_id IN (OLD.canonical_conversation_id, NEW.canonical_conversation_id)"
_CHECKPOINT_RETIREMENTS = {
    name: _RETIRE_CHECKPOINT.format(scope=scope)
    for name, scope in {
        "prompt_projection_event_delete": (
            f"conversation_id=OLD.canonical_conversation_id AND {_COVERS.format(event='OLD.id')}"
        ),
        "prompt_projection_event_update": f"{_EVENT_SCOPE} AND {_COVERS.format(event='OLD.id')}",
        "prompt_projection_audio_update": (
            f"conversation_id=NEW.canonical_conversation_id AND {_COVERS.format(event='NEW.id')}"
        ),
        "prompt_projection_owner_update": "conversation_id=NEW.id",
        "prompt_projection_event_metadata_update": (
            f"{_EVENT_SCOPE} AND (({_COVERS.format(event='OLD.id')}) "
            f"OR ({_COVERS.format(event='NEW.id')}))"
        ),
    }.items()
}

# Migration 0171 dropped model_context_selections together with its source trigger.
# Migration 0173 dropped the observation parent column: no update trigger walks it, and
# deletion only releases artifact refs an observation written before 2026-10-13 may own.
PROJECTION_TRIGGERS_CURRENT = {
    name: sql.replace("platform_message_id", "origin_key").replace(
        "BEGIN", "BEGIN" + _CHECKPOINT_RETIREMENTS.get(name, ""), 1
    )
    for name, sql in _TRIGGERS.items()
    if name not in {"context_selection_source_changed", "context_observation_update"}
}
for _name in ("context_observation_privacy", "context_observation_privacy_initial"):
    PROJECTION_TRIGGERS_CURRENT[_name] = PROJECTION_TRIGGERS_CURRENT[_name].replace(
        " parent_sources_json='[]',", "", 1
    )
PROJECTION_TRIGGERS_CURRENT["context_observation_delete"] = """CREATE TRIGGER
    context_observation_delete AFTER DELETE ON model_context_observations
    BEGIN
        DELETE FROM tool_artifact_refs WHERE owner_kind='observation' AND owner_id=OLD.id;
    END"""
