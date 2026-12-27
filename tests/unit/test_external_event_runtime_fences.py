"""Generic freshness and CAS gates for plugin-triggered main-conversation turns."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from tests.support.event_seed import seed_event

from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
)
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.persistence.database import Database
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.persistence.models import ChatEventModel
from yuki.plugin_host.db_models import (
    PluginBackgroundTurnJobModel,
    PluginInstallationModel,
    PluginNotificationOutboxModel,
)
from yuki.plugin_host.notification_repository import (
    TURN_ERROR_SUPERSEDED_COVERED,
    PluginNotificationRepository,
    admit_background_turn_work,
)
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_source import PluginBackgroundWorkSource
from yuki_plugin_sdk.api import PLUGIN_API_VERSION
from yuki_plugin_sdk.models import NotificationTarget, PublishNotificationRequest

_NOW = datetime(2026, 8, 26, 8, tzinfo=UTC)
_PLUGIN_ID = "test.external-fence"


async def _seed_job(
    database: Database,
) -> tuple[PluginNotificationRepository, int, str]:
    async with database.immediate_session() as session:
        session.add(
            PluginInstallationModel(
                plugin_id=_PLUGIN_ID,
                name="External fence fixture",
                version="1.0.0",
                plugin_api=PLUGIN_API_VERSION,
                yuki_requires=">=3.8",
                manifest_hash="fixture",
                entrypoint="fixture:plugin",
                status="running",
                enabled=True,
                approved_permissions_json="[]",
                requested_permissions_json="[]",
                failure_count=0,
                last_error_category=None,
                discovered_at=_NOW,
                approved_at=_NOW,
                started_at=_NOW,
                updated_at=_NOW,
            )
        )
    repository = PluginNotificationRepository(database)
    source, _created = await seed_event(
        EventLedgerRepository(database),
        bot_user_id="8000",
        origin_key="human-before-external",
        scope_type=ScopeType.PRIVATE,
        sender_user_id="1001",
        private_peer_user_id="1001",
        direction="inbound",
        content="before external",
    )
    target = NotificationTarget(
        target_type="private",
        target_id=source.author_person_id,
        conversation_id=source.canonical_conversation_id,
    )
    await repository.grant_target(
        plugin_id=_PLUGIN_ID,
        target=target,
        bot_user_id="8000",
        created_by_user_id=source.author_person_id,
        presence_id=source.ingress_presence_id,
    )
    receipt = await repository.publish(
        plugin_id=_PLUGIN_ID,
        request=PublishNotificationRequest(
            event_key="fixture-1",
            event_type="fixture",
            external_source="fixture",
            target=target,
            occurred_at=_NOW,
            summary="external summary",
            ask_agent=True,
            agent_intent="react briefly",
        ),
    )
    async with database.read_session() as session:
        event = await session.get(ChatEventModel, receipt.source_event_id)
        assert event is not None and event.canonical_conversation_id
        conversation_id = event.canonical_conversation_id
    return repository, receipt.source_event_id, conversation_id


@pytest.mark.asyncio
async def test_reclaimed_turn_attempt_rejects_old_worker_mutations(database: Database) -> None:
    repository, _source_id, _conversation_id = await _seed_job(database)
    first = await repository.claim_turn(lease_seconds=1)
    assert first is not None
    async with database.immediate_session() as session:
        row = await session.get(PluginBackgroundTurnJobModel, first.id)
        assert row is not None
        row.lease_until = _NOW - timedelta(seconds=1)
    second = await repository.claim_turn()
    assert second is not None and second.attempts == first.attempts + 1
    assert not await repository.fail_turn(
        first.id,
        attempt=first.attempts,
        error_category="stale-worker",
    )
    async with database.read_session() as session:
        row = await session.get(PluginBackgroundTurnJobModel, first.id)
        assert row is not None
        assert row.status == "processing"
        assert row.attempts == second.attempts


@pytest.mark.asyncio
async def test_reset_source_is_terminal_before_claim(database: Database) -> None:
    repository, source_id, conversation_id = await _seed_job(database)
    async with database.immediate_session() as session:
        conversation = await session.get(CanonicalConversationModel, conversation_id)
        assert conversation is not None
        conversation.generation += 1
        conversation.starts_after_event_id = source_id
        conversation.last_generation_change_event_id = source_id
        conversation.revision += 1
        conversation.updated_at = _NOW
    assert await repository.claim_turn() is None
    async with database.read_session() as session:
        row = await session.scalar(select(PluginBackgroundTurnJobModel))
        assert row is not None
        assert row.status == "cancelled"
        assert row.last_error_category == TURN_ERROR_SUPERSEDED_COVERED


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_claim", "after_claim", "bound"])
async def test_later_human_message_preserves_job_and_work(
    database: Database, when, tool_delivery_evidence
) -> None:
    repository, source_id, conversation = await _seed_job(database)

    async def unrelated():
        await seed_event(
            EventLedgerRepository(database),
            bot_user_id="8000",
            origin_key="human-after-external",
            scope_type=ScopeType.PRIVATE,
            sender_user_id="1001",
            private_peer_user_id="1001",
            direction="inbound",
            content="下午吃什么",
        )

    if when == "before_claim":
        await unrelated()
    job = await repository.claim_turn()
    assert job is not None
    if when == "after_claim":
        await unrelated()
    works = WorkRepository(database)
    lease = await works.acquire(conversation, job.generation)
    source = PluginBackgroundWorkSource(
        owner="plugin_background",
        origin=TurnOrigin.PLUGIN_BACKGROUND,
        plugin_id=job.plugin_id,
        trigger_event_id=source_id,
        generation=job.generation,
        conversation_id=conversation,
        presence_id=job.canonical_presence_id,
        bot_user_id=job.bot_user_id,
        actor_person_id=job.canonical_target_person_id,
    )
    try:

        async def admit():
            return await admit_background_turn_work(
                database,
                lease,
                job_id=job.id,
                attempt=job.attempts,
                generation=job.generation,
                source_key=f"plugin:{job.id}",
                source=source,
                goal="check",
            )

        admitted = await admit()
        if when == "bound":
            await unrelated()
        await repository.validate_turn_attempt(
            job.id, attempt=job.attempts, generation=job.generation
        )
        assert (await admit())["id"] == admitted["id"]
        async with database.read_session() as reader:
            row = await reader.get(PluginBackgroundTurnJobModel, job.id)
            assert row.status == "processing" and row.work_id == admitted["id"]
            tool_delivery_evidence[1].update(
                when=when, source_event=source_id, job=job.id, work=row.work_id, status=row.status
            )
    finally:
        await works.release(lease)


@pytest.mark.asyncio
async def test_message_history_filters_external_before_limit(database: Database) -> None:
    _repository, _source_id, _conversation_id = await _seed_job(database)
    ledger = EventLedgerRepository(database)
    await seed_event(
        ledger,
        bot_user_id="8000",
        origin_key="human-after-external",
        scope_type=ScopeType.PRIVATE,
        sender_user_id="1001",
        private_peer_user_id="1001",
        direction="inbound",
        content="after external",
    )
    version, rows = await ledger.read_scope_context(
        ConversationScope.private("8000", "1001"),
        limit=2,
        message_only=True,
    )
    assert [row.content for row in rows] == ["before external", "after external"]
    assert version.conversation_id == _conversation_id
    assert await ledger.read_version_matches(version)
    delta_version, delta = await ledger.read_scope_delta(version.scope, after_event_id=0, limit=2)
    assert delta_version == version and delta == rows
    searched = await ledger.query_history(
        conversation_id=_conversation_id,
        keyword="external",
        limit=10,
        order="oldest",
    )
    assert [row.content for row in searched.events] == ["before external", "after external"]
    assert not searched.has_more
    full_timeline = await ledger.query_history(
        conversation_id=_conversation_id, keyword="external", event_kind="all", order="oldest"
    )
    assert [row.event_kind for row in full_timeline.events] == [
        "message",
        "external_event",
        "message",
    ]
    short = await ledger.query_history(conversation_id=_conversation_id, keyword="x")
    assert [row.content for row in short.events] == ["after external", "before external"]


@pytest.mark.asyncio
async def test_finish_rechecks_generation_without_enqueuing_agent_reply(database: Database) -> None:
    repository, _source_id, conversation_id = await _seed_job(database)
    job = await repository.claim_turn()
    assert job is not None
    async with database.immediate_session() as session:
        owner = await session.get(CanonicalConversationModel, conversation_id)
        owner.generation += 1
    assert not await repository.finish_turn(
        job.id,
        attempt=job.attempts,
        generation=job.generation,
        tool_calls_used=0,
        model_requests=1,
    )
    async with database.read_session() as session:
        stored = await session.get(PluginBackgroundTurnJobModel, job.id)
        assert stored is not None
        assert stored.status == "cancelled"
        assert stored.last_error_category == TURN_ERROR_SUPERSEDED_COVERED
        reply = await session.scalar(
            select(PluginNotificationOutboxModel).where(
                PluginNotificationOutboxModel.part_key == "agent_reply"
            )
        )
        assert reply is None
