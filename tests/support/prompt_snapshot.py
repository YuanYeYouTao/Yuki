"""Full uncovered raw tail of one Conversation, read the way the prompt source sees it."""

from __future__ import annotations

from sqlalchemy import select, text

from yuki.conversation.projections import current_checkpoint_query
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.conversation.scope_models import ConversationPromptSnapshot
from yuki.conversation.scope_repository import ConversationScopeRepository, _with_cause_metadata
from yuki.domain.conversations import ConversationScope
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repository_helpers import _event_record, keeper_event_clause


async def load_prompt_snapshot(
    repository: ConversationScopeRepository,
    scope: ConversationScope,
    *,
    before_event_id: int | None = None,
    expected_turn: ConversationTurnSnapshot | None = None,
) -> ConversationPromptSnapshot:
    async with repository._database.read_session() as session:
        await session.execute(text("BEGIN"))
        conversation, state = await repository._prompt_scope(session, scope, expected_turn)
        checkpoint = await session.scalar(current_checkpoint_query(conversation.id))
        coverage = (
            checkpoint.selected_summary_coverage
            if checkpoint and checkpoint.selected_summary_text is not None
            else state.starts_after_event_id
        )
        query = select(ChatEventModel).where(
            ChatEventModel.canonical_conversation_id == state.id,
            ChatEventModel.id > coverage,
            ChatEventModel.id <= state.last_event_id,
            ChatEventModel.event_kind == "message",
            keeper_event_clause(),
        )
        if before_event_id is not None:
            query = query.where(ChatEventModel.id < before_event_id)
        rows = tuple((await session.scalars(query.order_by(ChatEventModel.id))).all())
        events = await _with_cause_metadata(session, tuple(_event_record(row) for row in rows))
        return ConversationPromptSnapshot(
            state,
            events,
            (checkpoint.selected_summary_text or "") if checkpoint else "",
            checkpoint.selected_summary_kind if checkpoint else None,
            checkpoint.revision if checkpoint else 0,
            coverage,
            events[-1].id if events else coverage,
            conversation.prompt_source_revision,
        )
