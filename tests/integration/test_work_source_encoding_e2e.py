"""Exercise paid source encoding through real SQLite reads, recovery and a racing edit.

Reject byte drift in either codec, missing additional events, repeat work on a warm
check, or publication when a source changes between the two read snapshots.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

from sqlalchemy import Row, select, update
from tests.integration.test_prompt_scale_e2e import conversation

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.execution_trace.db_models import ExecutionTraceStateModel
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.persistence.models import ChatEventModel
from yuki.runtime import work_source_guard
from yuki.runtime.work_source_guard import WorkSourceGuard


def save(name, **results):
    artifact = Path("test-results/turn-latency") / f"context-{name}.json"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(json.dumps(results, indent=2) + "\n")


def journal_bytes(source):
    """Independent reference for the typed tree already persisted by codecs 2 and 3."""

    def typed(value):
        if isinstance(value, Row):
            return ["row", [[str(k), typed(v)] for k, v in value._mapping.items()]]
        if isinstance(value, (list, tuple)):
            return [type(value).__name__, [typed(v) for v in value]]
        return [type(value).__name__, value.isoformat() if isinstance(value, date) else value]

    return json.dumps(typed(source), ensure_ascii=False, separators=(",", ":")).encode()


async def test_journal_sources_remain_byte_exact_across_recovery(database, monkeypatch):
    scope, first, append = await conversation(database, "1001", 512)
    version, records = await EventLedgerRepository(database).read_scope_context(scope, limit=512)
    ids = tuple(item.id for item in records)
    assert first not in ids and len(ids) == 512
    version = replace(version, visible_event_ids=ids, selected_summary_text='原文\n"雪" 🐿')
    async with database.read_session() as reader:
        owner = await reader.get(CanonicalConversationModel, version.conversation_id)
        identity = owner.kind, owner.person_id, owner.space_id
        events = list(
            await reader.execute(
                select(ChatEventModel.__table__)
                .where(ChatEventModel.canonical_conversation_id == version.conversation_id)
                .order_by(ChatEventModel.id)
            )
        )
        privacy = await reader.scalar(select(ExecutionTraceStateModel.privacy_generation)) or 0
    extra = events.pop(0)
    assert extra.id == first
    encoded = []

    def capture(data):
        encoded.append(data)
        return sha256(data)

    results = {}
    with monkeypatch.context() as patch:
        patch.setattr(work_source_guard, "hashlib", SimpleNamespace(sha256=capture))
        for codec in (2, 3):
            guard = WorkSourceGuard(version)
            guard.codec = codec
            assert await guard.check(None, database=database, event_ids={first})
            sources = [identity, events, version.selected_summary_text, ()]
            if codec == 2:
                sources.append(privacy)
            expected = [journal_bytes(extra), journal_bytes(sources)]
            assert encoded == expected
            encoded.clear()
            assert await guard.check(None, database=database)
            assert not encoded
            journal = json.loads(json.dumps(guard.snapshot()))
            restored = WorkSourceGuard.restore(journal)
            assert await restored.check(None, database=database)
            assert encoded == expected
            encoded.clear()
            results[codec] = {"wire_bytes": [len(item) for item in expected], "restored": True}

    durations = []
    for _ in range(15):
        start = perf_counter()
        assert await WorkSourceGuard(version).check(None, database=database)
        durations.append(round((perf_counter() - start) * 1000, 3))
    await append(1, outbound=True)
    assert await restored.check(None, database=database)
    async with database.immediate_session() as writer:
        await writer.execute(
            update(ChatEventModel).where(ChatEventModel.id == first).values(content="已更正")
        )
    assert not await restored.check(None, database=database)
    assert not await WorkSourceGuard.restore(journal).check(None, database=database)
    save(
        "source",
        rows=len(ids),
        codec=results,
        initial_check_ms=durations,
        additional_edit_rejected=True,
    )


async def test_visible_source_edit_before_final_read_rejects_dispatch(database, monkeypatch):
    scope, first, _ = await conversation(database, "1002", 1)
    version, records = await EventLedgerRepository(database).read_scope_context(scope, limit=2)
    guard = WorkSourceGuard(replace(version, visible_event_ids=tuple(r.id for r in records)))
    read = database.read_session
    edited = False

    async def edit():
        nonlocal edited
        async with database.immediate_session() as writer:
            await writer.execute(
                update(ChatEventModel).where(ChatEventModel.id == first).values(content="修改")
            )
        edited = True

    @asynccontextmanager
    async def concurrent_read():
        async with read() as session:
            yield session
        if not edited:
            await asyncio.create_task(edit())

    monkeypatch.setattr(database, "read_session", concurrent_read)
    assert not await guard.check(None, database=database)
    assert edited and guard.fingerprint is None
    save("race", concurrent_edit_rejected=True, fingerprint=guard.fingerprint)
