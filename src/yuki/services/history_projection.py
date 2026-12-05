"""Prepare and atomically freeze the selected history of a Main Agent turn."""

from __future__ import annotations

import logging
from collections.abc import Set
from dataclasses import dataclass, replace
from typing import Any

from yuki.conversation.frozen_fragments import FrozenFragments
from yuki.conversation.projections import (
    SUMMARY_RENDERER_VERSION,
    ProjectionPublication,
    ProjectionSnapshot,
    PromptProjectionRepository,
)
from yuki.domain.messages import ChatMessage
from yuki.event_prompt import ChatEventPromptRenderer
from yuki.execution_trace.phases import collect_phase_metrics
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.services.context_assembler import AssembledContext
from yuki.services.turn_coordinator import HistorySourceChangedError

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PreparedHistory:
    repository: PromptProjectionRepository
    view_key: str
    context_key: str
    context: AssembledContext
    fragments: FrozenFragments
    previous: ProjectionSnapshot | None
    reason: str | None
    committed: ProjectionSnapshot | None = None

    async def prepare_commit(
        self,
        fragments: FrozenFragments,
    ) -> ProjectionPublication:
        version = self.context.read_version
        if version is None or version.conversation_id is None:
            raise ValueError("projection requires a canonical read version")
        previous = self.committed or self.previous
        reason = None if self.committed is not None else self.reason
        if previous is not None and previous.source_revision != version.prompt_source_revision:
            previous = await self.repository.read(self.view_key)
            reason = (
                None
                if previous is not None
                else await self.repository.invalidation_reason(self.view_key) or "bootstrap"
            )
        return await self.repository.prepare_commit(
            view_key=self.view_key,
            conversation_id=version.conversation_id,
            generation=version.generation,
            expected_source_revision=version.prompt_source_revision,
            starts_after_event_id=version.starts_after_event_id,
            context_key=self.context_key,
            fragments=fragments,
            expected_epoch=previous.epoch_id if previous else None,
            expected_revision=previous.revision if previous else 0,
            rebuild_reason=reason,
            selected_summary_text=self.context.checkpoint_text,
            selected_summary_coverage=self.context.prompt_effective_coverage,
            selected_summary_kind=self.context.metrics.checkpoint_kind,
            selected_summary_renderer=SUMMARY_RENDERER_VERSION,
            previous_snapshot=previous,
        )


async def prepare_history(
    repository: PromptProjectionRepository,
    context: AssembledContext,
    *,
    view_key: str,
    context_key: str,
) -> PreparedHistory:
    """Append canonical public history in the Conversation's existing epoch."""
    version = context.read_version
    if version is None or version.conversation_id is None:
        raise ValueError("projection requires a canonical read version")
    conversation_id = version.conversation_id
    previous = (
        context.projection_snapshot
        if context.history_incremental
        else await repository.read(view_key)
    )
    previous_fragments = previous.fragments if previous is not None else None
    reason = None
    invalidated_reason = None
    frozen = FrozenFragments.load([])
    frozen_event_ids: Set[int] = frozenset()
    if previous is None:
        invalidated_reason = await repository.invalidation_reason(view_key)
        reason = invalidated_reason or "bootstrap"
    elif previous.selected_summary_text and (
        previous.selected_summary_kind is None
        or previous.selected_summary_renderer != SUMMARY_RENDERER_VERSION
    ):
        # Legacy text did not record its renderer/kind. Rebuild from currently
        # authorized source instead of guessing a label for the old body.
        reason = "source_changed"
    else:
        assert previous_fragments is not None
        frozen = previous_fragments
        frozen_event_ids = frozen.event_ids
        if (
            not context.history_incremental
            and not frozen_event_ids <= context.visible_event_ids
            and previous.selected_summary_text is None
        ):
            reason = "capacity"
            frozen = FrozenFragments.load([])
            frozen_event_ids = frozenset()
    if not len(frozen):
        # Representation provenance outlives the bounded projection cache. A
        # genuine source/reset change clears it; ordinary eviction does not.
        selected = await repository.selected(
            view_key=view_key,
            conversation_id=conversation_id,
            generation=version.generation,
            visible_event_ids=context.visible_event_ids,
        )
        # Grouping can change across an explicit capacity epoch. Replay each
        # original event only once; use the current event fragment for the new
        # portion of an overlapping group rather than duplicating its envelope.
        unique: list[dict[str, Any]] = []
        seen: set[int] = set()
        singles = {
            identity: message
            for ids, message in context.history_event_fragments
            for identity in ids
        }
        for item in selected:
            ids = set(item["event_ids"])
            if ids & seen:
                for identity in item["event_ids"]:
                    if identity not in seen and identity in singles:
                        unique.extend(
                            FrozenFragments.load([])
                            .extend_history((((identity,), singles[identity]),), ())
                            .items
                        )
            else:
                unique.append(item)
            seen.update(ids)
        frozen = FrozenFragments.load(unique)
        frozen_event_ids = frozen.event_ids
    collect_phase_metrics(F=len(frozen), E=len(frozen_event_ids))
    selected_context = context
    # Preserve a selected summary while it and all chat fit. New derived rows
    # must not silently replace the prefix or omit newly covered unseen chat.
    if (
        not context.history_incremental
        and previous is not None
        and previous.selected_summary_text is not None
        and reason is None
    ):
        ledger = EventLedgerRepository(repository.database)
        through = max(context.prompt_raw_tail_end_event_id, context.prompt_effective_coverage)
        current_version, missing_rows = await ledger.read_scope_missing_history(
            version,
            after_event_id=previous.selected_summary_coverage,
            through_event_id=through,
            frozen_event_ids=frozenset(frozen_event_ids),
            current_event_id=context.current_event_id,
        )
        if current_version != version:
            raise HistorySourceChangedError(version)
        renderer = ChatEventPromptRenderer(
            missing_rows,
            self_name=context.history_self_name,
            timezone=context.history_timezone,
        )
        grouped, individual_rows = renderer.main_agent_history_views(missing_rows)
        additions = tuple((ids, message) for _, ids, message in grouped)
        individual = tuple((ids, message) for _, ids, message in individual_rows)
        selected_context = replace(
            context,
            checkpoint_text=previous.selected_summary_text,
            metrics=replace(context.metrics, checkpoint_kind=previous.selected_summary_kind),
            prompt_effective_coverage=previous.selected_summary_coverage,
            history_fragments=additions,
            history_event_fragments=individual,
        )
    fresh = frozenset(
        event_id for ids, _ in selected_context.history_event_fragments for event_id in ids
    )
    if previous is not None and reason is None and fresh:
        # A public compact within a round leaves that activation's published
        # events as holes of the new head. Their representation was already
        # selected; a fresh render can differ (reply references, input material).
        chosen = {
            tuple(item["event_ids"]): ChatMessage(**item["message"])
            for item in await repository.selected(
                view_key=view_key,
                conversation_id=conversation_id,
                generation=version.generation,
                visible_event_ids=fresh,
            )
        }
        if chosen:
            kept_groups = tuple(
                (ids, chosen.get(tuple(ids), message))
                for ids, message in selected_context.history_fragments
            )
            kept_events = tuple(
                (ids, chosen.get(tuple(ids), message))
                for ids, message in selected_context.history_event_fragments
            )
            selected_context = replace(
                selected_context,
                history_fragments=kept_groups,
                history_event_fragments=kept_events,
                prepared_fragments=previous.fragments.extend_history(kept_groups, kept_events),
            )
    extended = (
        selected_context.prepared_fragments
        if selected_context.prepared_fragments is not None
        and previous is not None
        and reason is None
        else frozen.extend_history(
            selected_context.history_fragments, selected_context.history_event_fragments
        )
    )

    extended_messages = extended.messages_view()
    # Capacity is decided once by Main against its complete request.
    selected_context = replace(
        selected_context,
        history_messages=extended_messages,
        read_version=replace(
            version,
            visible_event_ids=tuple(
                sorted(
                    extended.event_ids
                    | ({context.current_event_id} if context.current_event_id else set())
                )
            ),
            selected_summary_text=selected_context.checkpoint_text,
        ),
    )
    return PreparedHistory(
        repository=repository,
        view_key=view_key,
        context_key=context_key,
        context=selected_context,
        fragments=extended,
        previous=previous,
        reason=reason,
    )
