"""Failure cases for event projection, commit fan-out and warm dispatch.

* A hidden host either loses its original link or still needs a detail GET to hide it.
  A regular ended Work must survive, even across pages. Unknown admission stays visible.
* A visible Work reopens without changing the event ID or the page of messages.
* An empty write, a zero-row update or an unrelated live/recorded trace wakes this stream.
  A relevant activity, a real update or an access change must still reach it.
* A warmed unchanged source repeats a second read snapshot or skips a real generation change.

Use the real Client API, SQLite, subscriptions and execution recorder. Each case writes
a small replayable result under test-results/chat-refresh.
"""

import asyncio
import json
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path

from sqlalchemy import event, update
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_app_messages import app_env as app_fixture
from tests.unit.test_client_api import bearer
from tests.unit.test_client_views import decode, setup_views
from tests.unit.test_client_works import seeded

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.conversations import ConversationScope
from yuki.execution_trace.recorder import trace_span
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source_guard import WorkSourceGuard

admin = admin_fixture
app_env = app_fixture


def save(name, data):
    path = Path(__file__).resolve().parents[2] / "test-results" / "chat-refresh"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.json").write_text(json.dumps(data, indent=2))


async def test_event_card_selection_preserves_links(app_env, database):
    device, _, _, _ = await setup_views(app_env, database)
    hidden = await seeded(app_env, database, state="completed")
    shown = await seeded(app_env, database, state="completed")
    async with database.immediate_session() as writer:
        for item, kind in ((hidden, "host_execution"), (shown, "new_kind")):
            await writer.execute(
                update(work)
                .where(work.c.id == item.row["id"])
                .values(checkpoint_json=json.dumps({"admission": kind}))
            )
    path = f"/client/v1/conversations/{hidden.event.canonical_conversation_id}/events"
    artifacts = []
    for item, visible in ((hidden, False), (shown, True)):
        result = await app_env.client.get(
            path, headers=bearer(device["token"]), params={"after": item.event.id - 1, "limit": 1}
        )
        assert result.status_code == 200, result.text
        (row,) = result.json()["data"]["items"]
        assert row["event_id"] == item.event.id
        assert row["work_ids"] == [item.row["id"]]
        revisions = row["work_card_revisions"]
        expected = {item.row["id"]: item.row["revision"]} if visible else {}
        assert revisions == expected
        artifacts.append({"links": len(row["work_ids"]), "cards": len(revisions)})
    async with database.immediate_session() as writer:
        await writer.execute(
            update(work)
            .where(work.c.id == shown.row["id"])
            .values(state="queued", revision=work.c.revision + 1)
        )
    page = await app_env.client.get(
        path, headers=bearer(device["token"]), params={"after": shown.event.id - 1, "limit": 1}
    )
    (reopened,) = page.json()["data"]["items"]
    assert reopened["event_id"] == shown.event.id
    assert reopened["work_card_revisions"] == {shown.row["id"]: shown.row["revision"] + 1}
    save("cards", {"page": artifacts, "reopened": True})


async def test_only_local_activity_and_real_commits_wake_stream(app_env, database):
    _, _, principal, views = await setup_views(app_env, database)
    current = await seeded(app_env, database)
    other = await seeded(app_env, database, account="1002")
    async with aclosing(views.stream(principal)) as stream:
        assert decode(await anext(stream))[0] == "sync"
        async with database.immediate_session() as writer:
            await writer.execute(update(work).where(work.c.id == "absent").values(revision=1))
        async with trace_span(
            "turn", {}, recorder=views.traces, conversation_id=other.row["conversation_id"]
        ):
            pass
        assert all(q.empty() for q in database.commit_hints.subscribers)
        stages = []
        async with asyncio.timeout(5):
            async with trace_span(
                "turn", {}, recorder=views.traces, conversation_id=principal.conversation_id
            ):
                kind, data = decode(await anext(stream))
                assert kind == "activity" and data["evidence"] == "executing"
                stages.append(kind)
            kind, data = decode(await anext(stream))
            assert kind == "activity" and data["evidence"] == "insufficient"
            stages.append(kind)
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(work)
                    .where(work.c.id == current.row["id"])
                    .values(revision=work.c.revision + 1)
                )
            kind, data = decode(await anext(stream))
            assert kind == "work" and data["work_id"] == current.row["id"]
            stages.append(kind)
        save("stream", stages)
    assert not database.commit_hints.subscribers


async def test_unchanged_sources_and_generation_change(app_env, database):
    await setup_views(app_env, database)
    current = await seeded(app_env, database)
    version, rows = await EventLedgerRepository(database).read_scope_context(
        ConversationScope.private("8000", "1001"), limit=10
    )
    assert rows and current.event.canonical_conversation_id == version.conversation_id
    guard = WorkSourceGuard(replace(version, visible_event_ids=(current.event.id,)))
    reads = []
    event.listen(database.engine.sync_engine, "checkout", lambda *_: reads.append(True))
    assert await guard.check(None, database=database)
    initial = len(reads)
    reads.clear()
    assert await guard.check(None, database=database)
    warm = len(reads)
    async with database.immediate_session() as writer:
        await writer.execute(
            update(CanonicalConversationModel)
            .where(CanonicalConversationModel.id == version.conversation_id)
            .values(generation=version.generation + 1)
        )
    assert not await guard.check(None, database=database)
    save("source", {"initial": initial, "warm": warm, "changed_rejected": True})
    assert warm < initial
