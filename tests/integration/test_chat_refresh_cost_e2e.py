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


async def test_personal_wakeups_and_private_writes(app_env, database, monkeypatch):
    """C01–06: unrelated credentials sleep. Maintenance still sees commits.
    Directory invalidation and real work can coalesce without losing either.
    An activity-only nudge cannot masquerade as a management change.
    """
    from yuki.model_runtime.repository import ModelInvocationRepository

    _, _, principal, views = await setup_views(app_env, database)
    current = await seeded(app_env, database, retain_lease=True)
    hints = database.commit_hints
    stages = {}
    async with aclosing(views.stream(principal)) as stream:
        assert decode(await anext(stream))[0] == "sync"
        (queue,) = hints.subscribers
        generation = hints.generation
        await ModelInvocationRepository(database).record(
            task="web_search",
            profile_id="fixture",
            provider="local",
            model="fixture",
            success=True,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            cached_prompt_tokens=None,
            latency_seconds=0.01,
            error_category=None,
        )
        stages["meter"] = queue.qsize()
        assert await current.repository.renew(current.lease)
        await current.repository.release(current.lease)
        stages["lease"] = queue.qsize() - stages["meter"]
        stages["commits"] = hints.generation - generation
        before = queue.qsize()
        hints.catalog_changed({"different-person"})
        stages["different"] = queue.qsize() - before
        hints.catalog_changed({principal.person_id})
        async with database.immediate_session() as writer:
            await writer.execute(
                update(work)
                .where(work.c.id == current.row["id"])
                .values(revision=work.c.revision + 1)
            )
        async with asyncio.timeout(5):
            kind, payload = decode(await anext(stream))
            assert kind == "receipts"
            assert set(payload["areas"]) == {"agent-shares", "computer-access"}
            assert decode(await anext(stream)) == ("refresh", {"areas": ["catalog"]})
            kind, payload = decode(await anext(stream))
            assert kind == "work" and payload["work_id"] == current.row["id"]
            observed = asyncio.Event()
            activities = views._activities

            async def observe(session, identities):
                snapshot = await activities(session, identities)
                observed.set()
                return snapshot

            monkeypatch.setattr(views, "_activities", observe)
            hints.publish_activity(principal.conversation_id)
            read = asyncio.create_task(anext(stream))
            await observed.wait()
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(work)
                    .where(work.c.id == current.row["id"])
                    .values(revision=work.c.revision + 1)
                )
            stages["after_activity"] = decode(await read)[0]
        save("personal_wakeups", stages)
        assert stages == {
            "meter": 0,
            "lease": 0,
            "commits": 3,
            "different": 0,
            "after_activity": "work",
        }
    assert not hints.subscribers


async def test_event_page_batches_visible_summaries(app_env, database):
    """C07/C08/C12: bounded round trips, no hidden card or fabricated detail.
    Each visible title has the same contents as the original authorized GET,
    even for a long title. An explicit empty map differs from an old server.
    """
    device, _, principal, views = await setup_views(app_env, database)
    first = await seeded(app_env, database, state="completed")
    path = f"/client/v1/conversations/{first.event.canonical_conversation_id}/events"
    queries = []
    event.listen(database.engine.sync_engine, "before_cursor_execute", lambda *_: queries.append(1))
    evidence, pages = [], []
    expected = {}
    for size in (0, 1, 12):
        while len(expected) < size:
            item = await seeded(app_env, database, state="completed")
            identity = item.row["id"]
            title = f"request-{len(expected)}-" + "长" * 300
            async with database.immediate_session() as writer:
                await writer.execute(update(work).where(work.c.id == identity).values(goal=title))
            expected[identity] = await views.works.get(principal, identity)
        queries.clear()
        result = await app_env.client.get(
            path, headers=bearer(device["token"]), params={"after": first.event.id}
        )
        result.raise_for_status()
        page = result.json()["data"]
        cards = page.get("work_cards")
        pages.append((cards, expected.copy()))
        evidence.append(
            {
                "visible": size,
                "cards": len(cards) if cards is not None else None,
                "sql": len(queries),
                "page_bytes": len(result.content),
                "full_detail_bytes": len(json.dumps(expected, ensure_ascii=False).encode()),
            }
        )
    save("page_cost", evidence)
    for cards, details in pages:
        assert cards is not None and cards.keys() == details.keys()
        for identity, card in cards.items():
            original = details[identity]
            for key in ("work_id", "state", "goal", "revision", "updated_at", "source", "wait"):
                assert card.get(key) == original[key]
            assert card["root_id"] == original["budget"]["root_id"]
            assert "budget" not in card and "results" not in card
    assert evidence[1]["sql"] == evidence[2]["sql"]


async def test_parallel_personal_reads_and_delivery(app_env, database, monkeypatch):
    """C14/R02: fixed simultaneous HTTP batches and two app entries share a process.

    The link prompt, a quiet stream or another person's request must never be
    mistaken for delivery. Measure acceptance and full delivery separately.
    """
    import time
    from collections import Counter
    from contextlib import AsyncExitStack
    from uuid import uuid4

    import httpx
    from tests.integration.test_client_continuation import live
    from tests.integration.test_sse_shared_snapshot_e2e import next_frame
    from tests.unit.test_app_messages import drain
    from tests.unit.test_client_works import owner

    devices = [
        (await owner(app_env, database, account=account))[0] for account in ("1001", "1001", "1002")
    ]
    measurements = []
    counts = Counter()
    wake = database.commit_hints._wake

    def counted(queue):
        counts["wake"] += 1
        wake(queue)

    def sql(*_):
        counts["sql"] += 1

    def checkout(*_):
        counts["checkout"] += 1

    monkeypatch.setattr(database.commit_hints, "_wake", counted)
    event.listen(database.engine.sync_engine, "before_cursor_execute", sql)
    event.listen(database.engine.sync_engine, "checkout", checkout)
    async with live(app_env.app) as url, AsyncExitStack() as stack:
        clients = []
        streams = []
        for device in devices:
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    base_url=url + "/client/v1/", headers=bearer(device["token"]), trust_env=False
                )
            )
            clients.append(client)
            response = await stack.enter_async_context(client.stream("GET", "stream"))
            streams.append(response.aiter_lines())
            assert (await next_frame(streams[-1]))[0] == "sync"
        entries = [((await client.get("home")).json()["data"]["main"]) for client in clients]
        ids = [entry["conversation_id"] for entry in entries]
        assert ids[0] == ids[1] != ids[2]
        paths = [
            (client, path)
            for client, identity in zip(clients[1:], ids[1:], strict=True)
            for path in ("me", "character/status", f"conversations/{identity}/events?limit=50")
        ]

        async def post(index, sequence, start):
            receipt = await clients[index].post(
                "messages",
                json={"request_id": str(uuid4()), "text": f"turn {sequence} from device {index}"},
            )
            receipt.raise_for_status()
            assert receipt.json()["data"]["conversation_id"] == ids[index]
            return round(1000 * (time.perf_counter() - start), 2)

        for sequence, (peers, requests) in enumerate(((1, 0), (1, 1), (1, 6), (2, 6))):
            counts.clear()
            start = time.perf_counter()
            active = (0,) if peers == 1 else (0, 2)
            output = await asyncio.gather(
                *(post(index, sequence, start) for index in active),
                *(client.get(path) for client, path in paths[:requests]),
            )
            for read in output[peers:]:
                read.raise_for_status()
            await drain(app_env)
            assert counts["wake"] and len(database.commit_hints.subscribers) == len(streams)
            measurements.append(
                {
                    "sequence": sequence,
                    "background_gets": requests,
                    "accepted_ms": output[:peers],
                    "drained_ms": round(1000 * (time.perf_counter() - start), 2),
                    **counts,
                }
            )
        for index in (1, 2):
            page = (await clients[index].get(f"conversations/{ids[index]}/events")).json()["data"]
            incoming = [row["text"] for row in page["items"] if row["direction"] == "inbound"]
            outgoing = [row["text"] for row in page["items"] if row["direction"] == "outbound"]
            assert incoming == (
                [f"turn {sequence} from device 0" for sequence in range(4)]
                if index == 1
                else ["turn 3 from device 2"]
            )
            assert outgoing == ["App reply"] * len(incoming)
    save("concurrent", measurements)
