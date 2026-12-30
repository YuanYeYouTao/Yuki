"""Public input stays identical across source reuse, competing captures and eviction."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import perf_counter_ns
from uuid import uuid4

from sqlalchemy import insert, select
from tests.unit.test_canonical_ingress import _Bot, _message, _stack
from tests.unit.test_history_missing_body import body_rows, capture

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.frozen_fragments import FrozenFragments
from yuki.conversation.projections import (
    SUMMARY_RENDERER_VERSION,
    PromptProjectionRepository,
    projection_context_key,
)
from yuki.conversation.scope_repository import ConversationScopeRepository
from yuki.event_prompt import ChatEventPromptRenderer
from yuki.persistence.models import ChatEventModel


def artifact(case, data):
    target = Path("test-results/scale") / f"prompt-{case}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


async def conversation(db, user, count):
    registry, resolver, uow = await _stack(db)
    bot = _Bot("8000")
    registry.connect(bot, provider_id="snowluma")
    admitted = await resolver.pre_admit(bot, _message(message_id=f"seed-{user}", user_id=user))
    receipt = await uow.append_inbound(admitted.message, admitted)
    first = receipt.event.id

    async def append(size, *, outbound=False):
        async with db.immediate_session() as writer:
            seed = await writer.get(ChatEventModel, first)
            values = {
                col.name: getattr(seed, col.name)
                for col in ChatEventModel.__table__.columns
                if col.name != "id"
            }
            await writer.execute(
                insert(ChatEventModel),
                [
                    dict(
                        values,
                        canonical_event_id=str(uuid4()),
                        origin_key=f"{user}-{outbound}-{i}",
                        content=f"{user} #{i}",
                        direction="outbound" if outbound else "inbound",
                        occurred_at=datetime(2026, 12, 1, tzinfo=UTC) + timedelta(milliseconds=i),
                    )
                    for i in range(size)
                ],
            )
            owner = await writer.get(CanonicalConversationModel, admitted.conversation_id)
            owner.last_event_id = await writer.scalar(
                select(ChatEventModel.id).order_by(ChatEventModel.id.desc())
            )

    await append(count)
    return admitted.message.scope(), first, append


async def publish(db, repository, snapshot, fragments, *, compact_after=None):
    state = snapshot.scope
    publication = await repository.prepare_commit(
        view_key=state.id,
        conversation_id=state.id,
        generation=state.generation,
        expected_source_revision=snapshot.prompt_source_revision,
        starts_after_event_id=state.starts_after_event_id,
        context_key=projection_context_key(state.id, state.generation, "Yuki", "Asia/Shanghai"),
        fragments=fragments,
        rebuild_reason="compact" if compact_after else "bootstrap",
        selected_summary_text="此前聊天" if compact_after else None,
        selected_summary_coverage=compact_after or 0,
        selected_summary_kind="compact" if compact_after else None,
        selected_summary_renderer=SUMMARY_RENDERER_VERSION,
    )
    async with db.immediate_session() as writer:
        await publication(writer)


def render(snapshot, trigger=None):
    return snapshot.source.render(
        snapshot.raw_events,
        through_event_id=snapshot.raw_tail_end_event_id,
        current_event_id=trigger,
    )


async def test_an_answer_after_capture_cannot_change_the_earlier_compacted_tail(database):
    scope, first, append = await conversation(database, "1001", 4)
    scopes = ConversationScopeRepository(database)
    original = await scopes.prepare_prompt_snapshot(scope, self_name="Yuki")
    await publish(
        database, scopes.projections, original, FrozenFragments.load([]), compact_after=first
    )
    earlier = await scopes.prepare_prompt_snapshot(scope, self_name="Yuki")
    expected = render(earlier)
    assert len(expected[0]) == 1
    await append(1, outbound=True)
    later = await scopes.prepare_prompt_snapshot(scope, self_name="Yuki")
    assert earlier.source is later.source
    replay = render(earlier)
    answered = render(later)
    artifact(
        "capture",
        {
            name: [ids for ids, _ in rows[0]]
            for name, rows in (("before", expected), ("replay", replay), ("after", answered))
        },
    )
    assert replay == expected
    assert answered[0] == answered[1]


async def test_switching_conversations_keeps_public_bytes_and_only_reads_holes(database):
    renderer = ChatEventPromptRenderer(self_name="Yuki")
    scopes = ConversationScopeRepository(database)
    cases, timings = {}, []
    for key, user in zip("ABC", ("1001", "1002", "1003"), strict=True):
        scope, _, _ = await conversation(database, user, 3000)
        initial = await scopes.prepare_prompt_snapshot(scope, self_name="Yuki")
        rows = initial.raw_events
        for index in (1, len(rows) // 2, -1, None):
            trigger = rows[index].id if index is not None else None
            start = perf_counter_ns()
            rendered = render(initial, trigger)
            timings.append((perf_counter_ns() - start) / 1e6)
            oracle = renderer.main_agent_history_views(row for row in rows if row.id != trigger)
            assert rendered == tuple(tuple((ids, msg) for _, ids, msg in batch) for batch in oracle)
        frozen = FrozenFragments.load([]).extend_history(*render(initial))
        await publish(database, scopes.projections, initial, frozen)
        cases[key] = scope, frozen

    results = {}
    for schedule in ("A", "AB", "ABC", "evict"):
        repo = (
            PromptProjectionRepository(database, maximum_views=1)
            if schedule == "evict"
            else PromptProjectionRepository(database)
        )
        reader = ConversationScopeRepository(database, projections=repo)
        visits = []
        for key in ("ABC" if schedule == "evict" else schedule) * 2:
            scope, expected = cases[key]
            with capture(database) as statements:
                start = perf_counter_ns()
                snap = await reader.prepare_prompt_snapshot(scope, self_name="Yuki")
                ms = (perf_counter_ns() - start) / 1e6
            assert not snap.raw_events
            assert snap.frozen_prefix.items == expected.items
            visits.append(
                {
                    "conversation": key,
                    "body_rows": body_rows(statements),
                    "read_ms": ms,
                    "bytes": snap.source.estimated_bytes + snap.projection.byte_size,
                    "digest": sha256(repr(snap.frozen_prefix.items).encode()).hexdigest(),
                }
            )
        results[schedule] = visits
    artifact("switch", {"visits": results, "render_ms": timings})
    for schedule in ("A", "AB", "ABC"):
        warm = results[schedule][len(schedule) :]
        assert not any(row["body_rows"] for row in warm)
