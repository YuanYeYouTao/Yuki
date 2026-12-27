"""Reflection uses the cited time and the original batch, even after a budget change.

Failures: cross-year and receipt-only memories take the first time in the batch.
Missing or blank titles lose the batch. Lower event or character budgets isolate an
unchanged retry or buy its output twice. Genuine edits or a reset instead go unnoticed.
Reproduce with pytest on this file. See test-results/self-reflection-one-episode.
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update
from tests.integration.test_self_reflection_one_episode_e2e import Scene, _episode, _write
from tests.unit.test_memory_mutation import _event
from tests.unit.test_self_initiative_memory import claim, finish, record, seed

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.persistence.models import (
    ChatEventModel,
    MemoryFactModel,
    MemorySelfReflectionRunModel,
)
from yuki.time.formatting import stored_utc


async def _claim(scene, events=200, characters=16000):
    return await scene.repository.claim_due(
        scheduled_slot="year-change",
        event_threshold=1,
        character_threshold=1,
        max_wait_seconds=0,
        max_events=events,
        max_characters=characters,
        force=True,
        self_name="Yuki",
    )


async def _seed(scene):
    times = (datetime(2025, 12, 31, 15, tzinfo=UTC), datetime(2026, 1, 1, 2, tzinfo=UTC))
    for index, at in enumerate(times):
        source = await _event(
            scene.ledger,
            message_id=f"new-year-{index}",
            sender_user_id="1001",
            content=str(index) * 512,
            group_id="2001",
        )
        async with scene.database.immediate_session() as writer:
            await writer.execute(
                update(ChatEventModel).where(ChatEventModel.id == source.id).values(occurred_at=at)
            )
    await scene.repository.scan_new_events()
    (batch,) = await _claim(scene)
    assert tuple(stored_utc(item.occurred_at) for item in batch.events) == times
    return batch


async def test_each_episode_has_its_own_date_and_optional_title(database):
    scene = await Scene(database).start()
    batch = await _seed(scene)
    missing = _episode("晨跑", "event_2")
    del missing["title"]
    scene.plan = {
        "group": [
            _episode("跨年聚会", "event_1"),
            missing,
            {**_episode("回顾", "event_2", "event_1"), "title": "  "},
            {**_episode("看电影", "event_2"), "title": ""},
        ]
    }
    assert await scene.worker._service.reflect(batch) == (4, 4)
    async with database.read_session() as reader:
        rows = list(
            await reader.scalars(
                select(MemoryFactModel).order_by(MemoryFactModel.valid_from, MemoryFactModel.id)
            )
        )
    first, second = batch.events
    assert [row.valid_from for row in rows] == [first.occurred_at, *[second.occurred_at] * 3]
    assert [row.title for row in rows] == ["跨年聚会", None, None, None]
    _write(
        "source-time",
        {"input": scene.plan, "written": [[row.title, row.valid_from.isoformat()] for row in rows]},
    )


async def test_receipt_time_is_taken_from_the_cited_tool(database):
    mutations, _, source, initiative = await seed(database)
    await record(database, source, initiative)
    await record(database, source, initiative, call="second")
    await finish(database, initiative)
    (batch,) = await claim(database)
    scene = Scene(database)
    scene.worker._service._mutations = mutations
    scene.plan = {"group": [_episode("制图", "tool_2")], "private": [_episode("制图", "tool_2")]}
    first, second = await scene.repository.tool_receipts(batch)
    assert await scene.worker._service.reflect(batch) == (1, 1)
    async with database.read_session() as reader:
        actual = await reader.scalar(select(MemoryFactModel.valid_from))
    assert first.occurred_at != second.occurred_at
    assert stored_utc(actual) == second.occurred_at
    _write("source-tool-time", {"tool": second.id, "matched": True})


@pytest.mark.parametrize("checkpoint", [True, False])
@pytest.mark.parametrize("events,characters", [(1, 16000), (200, 1024)])
async def test_retry_uses_original_batch(database, checkpoint, events, characters):
    scene = await Scene(database).start()
    batch = await _seed(scene)
    scene.plan = {"group": [_episode("晨跑", "event_2")]}
    if checkpoint:
        assert await scene.worker._service.reflect(batch) == (1, 1)
    await scene.repository.fail(batch.run_id, "interrupted")
    (resumed,) = await _claim(scene, events, characters)
    assert resumed.events == batch.events and resumed.run_id == batch.run_id
    assert await scene.worker._service.reflect(resumed) == (1, 1)
    await scene.repository.complete(resumed, results=1, committed=1)
    assert len(scene.provider.requests) == 1
    assert await _claim(scene) == ()
    _write(
        f"retry-{events}-{characters}-{checkpoint}",
        {
            "events": [item.id for item in resumed.events],
            "run": resumed.run_id,
            "requests": len(scene.provider.requests),
            "result": await scene.repository.completed_result(batch.run_id),
        },
    )


@pytest.mark.parametrize("change", ["edit", "reset"])
async def test_retry_still_checks_sources(database, change):
    scene = await Scene(database).start()
    batch = await _seed(scene)
    await scene.repository.fail(batch.run_id, "interrupted")
    first = batch.events[0]
    async with database.immediate_session() as writer:
        if change == "edit":
            await writer.execute(
                update(ChatEventModel).where(ChatEventModel.id == first.id).values(content="修改")
            )
        else:
            await writer.execute(
                update(CanonicalConversationModel)
                .where(CanonicalConversationModel.id == first.canonical_conversation_id)
                .values(starts_after_event_id=first.id)
            )
    assert await _claim(scene, 1, 1024) == ()
    async with database.read_session() as reader:
        run = await reader.get(MemorySelfReflectionRunModel, batch.run_id)
    assert run.retry_state == "isolated"
    assert run.error_category == ("source_changed" if change == "edit" else "source_range_changed")
    _write(f"retry-{change}", {"state": run.retry_state, "reason": run.error_category})
