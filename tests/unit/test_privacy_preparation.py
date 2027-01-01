"""Atomic forget preserves valid JSON and rejects stale prepared owners."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update
from tests.support.event_seed import seed_event
from tests.support.person_forget import NO_NATIVE_TASKS, delete_person

from yuki.domain.conversations import ScopeType
from yuki.identity.db_models import CanonicalPersonModel, IdentityBindingModel
from yuki.persistence.models import (
    AdminOperationEventModel,
    ChatEventModel,
)
from yuki.persistence.people_repository import PeopleRepository, PrivacyPreparationChanged
from yuki.persistence.repositories import EventLedgerRepository


@pytest.fixture(autouse=True)
async def pre_0121_binding(database):
    """These legacy redaction tests retain the pre-0121 unbounded semantics."""
    async with database.immediate_session() as writer:
        await writer.execute(
            update(IdentityBindingModel)
            .where(IdentityBindingModel.external_account_id == "1001")
            .values(history_starts_at=None)
        )


async def test_forget_redacts_numeric_json_and_keeps_other_person_event(database):
    event, _ = await seed_event(
        EventLedgerRepository(database),
        bot_user_id="9999",
        origin_key="numeric-privacy",
        scope_type=ScopeType.GROUP,
        group_id="2001",
        sender_user_id="1002",
        direction="inbound",
        content="mention 1001",
        segments=({"type": "at", "data": {"qq": 1001, "note": 'escaped "1001"'}},),
    )
    async with database.immediate_session() as writer:
        writer.add(
            AdminOperationEventModel(
                actor_user_id="1002",
                capability="test",
                operation="test",
                target_type="test",
                before_json='{"owner":1001,"keep":true}',
                after_json="null",
                success=True,
                duration_seconds=0,
                created_at=datetime.now(UTC),
            )
        )
    assert await delete_person(PeopleRepository(database), "1001")
    async with database.read_session() as reader:
        remaining = await reader.get(ChatEventModel, event.id)
        assert remaining is not None
        segment = json.loads(remaining.segments_json)[0]["data"]
        assert segment == {"qq": "[已删除用户]", "note": 'escaped "[已删除用户]"'}
        audit = await reader.scalar(select(AdminOperationEventModel))
        assert json.loads(audit.before_json) == {"owner": "[已删除用户]", "keep": True}


async def test_forget_preserves_unknown_commit_instead_of_repreparing_as_source_change(
    database, monkeypatch
):
    from unittest.mock import AsyncMock

    from yuki.identity.canonical_repository import find_identity_binding
    from yuki.persistence.database import write_failure_committed, write_failure_phase

    async with database.read_session() as reader:
        person_id = (await find_identity_binding(reader, "1001")).person_id
    repository = PeopleRepository(database)
    prepare = AsyncMock(wraps=repository.prepare_person_forget)
    monkeypatch.setattr(repository, "prepare_person_forget", prepare)
    original_writer = database.immediate_session
    failure = PrivacyPreparationChanged()

    @asynccontextmanager
    async def lose_ack(**kwargs):
        async with original_writer(**kwargs) as writer:
            commit = writer.commit

            async def commit_then_lose_ack():
                await commit()
                raise failure

            monkeypatch.setattr(writer, "commit", commit_then_lose_ack)
            yield writer

    monkeypatch.setattr(database, "immediate_session", lose_ack)
    with pytest.raises(PrivacyPreparationChanged) as caught:
        await repository.delete_person_id(person_id, NO_NATIVE_TASKS)
    assert caught.value is failure
    assert write_failure_phase(failure) == "commit"
    assert write_failure_committed(failure) is None
    # One read finds the native tasks to retire, one prepares the erase; a third would
    # be the re-preparation this unknown commit must not cause.
    assert prepare.await_count == 2
    async with database.read_session() as reader:
        assert await reader.get(CanonicalPersonModel, person_id) is None


async def test_invalid_legacy_json_rolls_back_entire_privacy_transaction(database):
    async with database.immediate_session() as writer:
        writer.add(
            AdminOperationEventModel(
                actor_user_id="1001",
                capability="test",
                operation="test",
                target_type="test",
                before_json='{"owner":1001',
                after_json="null",
                success=True,
                duration_seconds=0,
                created_at=datetime.now(UTC),
            )
        )
    with pytest.raises(json.JSONDecodeError):
        await delete_person(PeopleRepository(database), "1001")
    async with database.read_session() as reader:
        assert (
            await reader.scalar(
                select(CanonicalPersonModel).where(
                    CanonicalPersonModel.id.in_(
                        select(IdentityBindingModel.person_id).where(
                            IdentityBindingModel.external_account_id == "1001"
                        )
                    ),
                )
            )
            is not None
        )


@pytest.mark.parametrize("change", ["event", "audit", "redaction"])
async def test_prepared_forget_rejects_actual_new_sources_before_dml(database, change):
    from sqlalchemy import event as sql_event

    from yuki.identity.canonical_repository import find_identity_binding
    from yuki.persistence.people_repository import PrivacyPreparationChanged

    repository = PeopleRepository(database)
    original, _ = await seed_event(
        EventLedgerRepository(database),
        bot_user_id="9999",
        origin_key="source-proof",
        scope_type=ScopeType.GROUP,
        group_id="2001",
        sender_user_id="1002",
        direction="inbound",
        content="mention 1001",
        segments=({"type": "at", "data": {"qq": "1001"}},),
    )
    async with database.read_session() as reader:
        person = (await find_identity_binding(reader, "1001")).person_id
        prepared = await repository.prepare_person_forget(person, session=reader)
    if change == "event":
        await seed_event(
            EventLedgerRepository(database),
            bot_user_id="9999",
            origin_key="new-source",
            scope_type=ScopeType.GROUP,
            group_id="2001",
            sender_user_id="1002",
            direction="inbound",
            content="new mention 1001",
            segments=({"type": "at", "data": {"qq": "1001"}},),
        )
    elif change == "audit":
        async with database.immediate_session() as writer:
            writer.add(
                AdminOperationEventModel(
                    actor_user_id="1002",
                    capability="test",
                    operation="test",
                    target_type="test",
                    before_json='{"owner":"1001"}',
                    after_json="null",
                    success=True,
                    duration_seconds=0,
                    created_at=datetime.now(UTC),
                )
            )
    else:
        async with database.immediate_session() as writer:
            await writer.execute(
                update(ChatEventModel)
                .where(ChatEventModel.id == original.id)
                .values(content="a newer actual mention of 1001")
            )
    writes = []

    def inspect(_connection, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(statement)

    sql_event.listen(database.engine.sync_engine, "before_cursor_execute", inspect)
    try:
        with pytest.raises(PrivacyPreparationChanged):
            async with database.read_session() as reader:
                await repository.verify_person_forget(reader, prepared)
    finally:
        sql_event.remove(database.engine.sync_engine, "before_cursor_execute", inspect)
    assert not writes
    async with database.read_session() as reader:
        assert await reader.get(CanonicalPersonModel, person) is not None
