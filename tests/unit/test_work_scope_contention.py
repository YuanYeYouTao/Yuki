"""Scope no-op paths stay read-only; actual lease mutations keep their CAS."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest
from sqlalchemy import select, update
from tests.support.event_seed import seed_scoped_event
from tests.support.projection_sql_counts import capture_sql
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.runtime.work_control import WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import scope
from yuki.runtime.work_source import parse_work_source


def assert_read_only(statements):
    assert statements
    # A reader begins its own deferred snapshot; nothing else may run.
    assert all(sql == "BEGIN" or sql.lstrip().upper().startswith("SELECT") for sql, _ in statements)


async def test_busy_and_obsolete_acquire_do_not_queue_behind_an_unrelated_writer(
    database, tmp_path
):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)
    assert lease
    async with database.immediate_session():
        with capture_sql(database) as statements:
            assert await asyncio.wait_for(repository.acquire(lease.conversation_id, 1), 0.5) is None
            assert await asyncio.wait_for(repository.acquire(lease.conversation_id, 2), 0.5) is None
            assert (
                await asyncio.wait_for(repository.acquire("missing-conversation", 1), 0.5) is None
            )
        assert_read_only(statements)
    assert await repository.valid(lease)
    await repository.release(lease)


@pytest.mark.parametrize("obsolete", ["expired", "owner", "fence", "generation", "cancel_epoch"])
async def test_obsolete_cleanup_and_renew_are_read_only_under_writer(database, tmp_path, obsolete):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)
    assert lease
    original = await repository.accept(
        lease, source_key="scope-original", source=message_source(), goal="original"
    )
    await repository.checkpoint(lease, original["id"], {"original": True}, models=2, tools=3)
    saved = await repository.get(original["id"])
    if obsolete == "expired":
        async with database.immediate_session() as writer:
            await writer.execute(update(scope).values(lease_until=0))
    else:
        lease = replace(lease, **{obsolete: "another-owner" if obsolete == "owner" else 999})
    async with database.immediate_session():
        with capture_sql(database) as statements:
            await asyncio.wait_for(repository.release(lease), 0.5)
            assert await asyncio.wait_for(repository.renew(lease), 0.5) is False
        assert_read_only(statements)
    assert await repository.get(original["id"]) == saved


async def test_acquire_rechecks_generation_after_read_preparation(database, tmp_path, monkeypatch):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    prepared, proceed = asyncio.Event(), asyncio.Event()
    original_writer = database.immediate_session

    @asynccontextmanager
    async def paused_writer():
        prepared.set()
        await proceed.wait()
        async with original_writer() as writer:
            yield writer

    monkeypatch.setattr(database, "immediate_session", paused_writer)
    candidate = asyncio.create_task(repository.acquire(env.context.conversation_id, 1))
    try:
        candidate.add_done_callback(lambda _: prepared.set())
        await prepared.wait()
        assert not candidate.done()
        async with original_writer() as writer:
            await writer.execute(
                update(CanonicalConversationModel)
                .where(CanonicalConversationModel.id == env.context.conversation_id)
                .values(generation=2)
            )
        proceed.set()
        assert await candidate is None
        async with database.read_session() as reader:
            assert await reader.scalar(select(scope.c.conversation_id)) is None
    finally:
        proceed.set()
        await asyncio.gather(candidate, return_exceptions=True)


async def test_concurrent_read_candidates_still_have_one_lease_owner(
    database, tmp_path, monkeypatch
):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    count = 0
    prepared = asyncio.Event()
    original_writer = database.immediate_session

    @asynccontextmanager
    async def together():
        nonlocal count
        count += 1
        if count == 2:
            prepared.set()
        await prepared.wait()
        async with original_writer() as writer:
            yield writer

    monkeypatch.setattr(database, "immediate_session", together)
    contenders = await asyncio.wait_for(
        asyncio.gather(*(repository.acquire(env.context.conversation_id, 1) for _ in range(2))), 2
    )
    winners = [lease for lease in contenders if lease is not None]
    assert len(winners) == 1
    async with database.read_session() as reader:
        stored = (await reader.execute(select(scope))).mappings().one()
    assert stored["fence"] == winners[0].fence == 1
    assert stored["owner"] == winners[0].owner


async def test_acquire_uses_database_time_after_waiting_for_writer(database, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import func

    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    waiting = asyncio.Event()
    original_writer = database.immediate_session

    @asynccontextmanager
    async def queued_writer():
        waiting.set()
        async with original_writer() as writer:
            yield writer

    monkeypatch.setattr("yuki.runtime.work_repository.time", SimpleNamespace(time=lambda: 0))
    seconds = 60
    deadline = (func.julianday("now") - 2440587.5) * 86400 + seconds
    async with asyncio.TaskGroup() as tasks:
        async with original_writer() as holder:
            monkeypatch.setattr(database, "immediate_session", queued_writer)
            candidate = tasks.create_task(
                repository.acquire(env.context.conversation_id, 1, seconds=seconds)
            )
            # An early return must fail here instead of leaving the holder waiting.
            candidate.add_done_callback(lambda _: waiting.set())
            await waiting.wait()
            assert not candidate.done()
            earliest = await holder.scalar(select(deadline))
    lease = candidate.result()
    assert lease is not None and await repository.valid(lease)
    async with database.read_session() as reader:
        expires, latest = (
            await reader.execute(
                select(scope.c.lease_until, deadline).where(
                    scope.c.conversation_id == lease.conversation_id
                )
            )
        ).one()
    assert earliest <= expires <= latest


@pytest.mark.parametrize("operation", ["release", "renew"])
async def test_cleanup_rechecks_fence_when_owner_changes_after_read(
    database, tmp_path, monkeypatch, operation
):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)
    assert lease
    original_valid = repository.valid
    replacement = None

    async def replace_after_read(candidate):
        nonlocal replacement
        result = await original_valid(candidate)
        async with database.immediate_session() as writer:
            await writer.execute(update(scope).values(lease_until=0))
        replacement = await repository.acquire(lease.conversation_id, lease.generation)
        return result

    monkeypatch.setattr(repository, "valid", replace_after_read)
    if operation == "release":
        await repository.release(lease)
    else:
        assert await repository.renew(lease) is False
    assert replacement and await original_valid(replacement)
    assert replacement.fence == lease.fence + 1


async def test_renew_does_not_extend_lease_that_expired_after_read(database, tmp_path, monkeypatch):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)
    assert lease
    original_valid = repository.valid

    async def expire_after_read(candidate):
        result = await original_valid(candidate)
        async with database.immediate_session() as writer:
            await writer.execute(update(scope).values(lease_until=0))
        return result

    monkeypatch.setattr(repository, "valid", expire_after_read)
    assert await repository.renew(lease) is False
    async with database.read_session() as reader:
        assert await reader.scalar(select(scope.c.lease_until)) == 0


async def test_busy_scope_with_many_qualified_work_does_not_hide_independent_scope(
    database, tmp_path
):
    import json
    import time

    from yuki.domain.conversations import ConversationScope
    from yuki.persistence.models import ChatEventModel
    from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
    from yuki.runtime.work_control import WorkControl
    from yuki.runtime.work_scheduler import WorkScheduler
    from yuki.runtime.work_schema_v1 import work

    env = await social_env(database, tmp_path)
    ledger = ScopedEventLedgerUnitOfWork(database)
    await seed_scoped_event(
        ledger,
        scope=ConversationScope.private("80001", "10001"),
        origin_key="independent-private-source",
        sender_user_id="10001",
        direction="inbound",
        content="Continue the independent private work.",
    )
    async with database.read_session() as reader:
        events = (await reader.scalars(select(ChatEventModel))).all()
    private_event = next(row for row in events if row.scope_type == "private")
    group_event = next(row for row in events if row.scope_type == "group")
    repository = WorkRepository(database)

    async def accept_for(event, key, goal):
        lease = await repository.acquire(event.canonical_conversation_id, 1)
        assert lease is not None
        try:
            return await repository.accept(
                lease,
                source_key=key,
                source=message_source(
                    principal_kind="person",
                    actor_person_id=env.person,
                    actor_user_id="10001",
                    presence_id=env.presence,
                    trigger_event_id=event.id,
                ),
                goal=goal,
                initial_state="queued",
            )
        finally:
            await repository.release(lease)

    group_work = [
        await accept_for(group_event, f"qualified-group:{index}", f"original group work {index}")
        for index in range(10)
    ]
    full_goal = "接纳独立 scope 的原目标，保留完整材料。" * 1000
    independent = await accept_for(private_event, "independent-private-work", full_goal)
    async with database.immediate_session() as writer:
        await writer.execute(
            update(work).where(work.c.id.in_([row["id"] for row in group_work])).values(updated=0)
        )
        await writer.execute(update(work).where(work.c.id == independent["id"]).values(updated=1))
    busy_entered, independent_finished, release_busy = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    active = {}

    async def resume(item):
        is_group = item["conversation_id"] == group_event.canonical_conversation_id
        if not is_group:
            await asyncio.wait_for(busy_entered.wait(), timeout=10)
        lease = await repository.acquire(item["conversation_id"], item["generation"])
        assert lease is not None
        try:
            current = await repository.transition(lease, item["id"], item["revision"], "running")
            assert current["goal"] == item["goal"]

            async def validate():
                assert await repository.valid(lease)

            control = WorkControl(
                repository,
                lease,
                item["source_key"],
                parse_work_source(item["source_json"]),
                validate,
                current=current,
                deployment=WorkDeployment(),
            )
            if is_group:
                active["lease"], active["work_id"] = lease, item["id"]
                busy_entered.set()
                await asyncio.wait_for(release_busy.wait(), timeout=10)
            else:
                assert await repository.valid(active["lease"])
            result = json.loads(
                await control.execute(
                    "manage_task",
                    {"action": "finish", "result": "original scope lease admitted"},
                    f"scope-admitted:{item['id']}",
                )
            )
            assert result.get("ok") is not False
            await control.settle(pending_inputs=False)
            if not is_group:
                independent_finished.set()
            return None
        finally:
            await repository.release(lease)

    scheduler = WorkScheduler(repository, resume, chat_admission_enabled=True)
    scheduler._last_reclaim = time.monotonic()
    tasks = await scheduler.dispatch_once()
    try:
        await asyncio.wait_for(independent_finished.wait(), timeout=10)
        assert await repository.valid(active["lease"])
        assert (await repository.get(active["work_id"]))["state"] == "running"
        saved = await repository.get(independent["id"])
        assert saved["state"] == "completed" and saved["goal"] == full_goal
        assert saved["source_json"] == independent["source_json"]
        assert (
            json.loads(saved["checkpoint_json"])["sync_result"] == "original scope lease admitted"
        )
    finally:
        release_busy.set()
        await asyncio.gather(*tasks)
