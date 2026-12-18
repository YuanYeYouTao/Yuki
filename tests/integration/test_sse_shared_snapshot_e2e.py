"""#808: one commit must not make every open /stream rebuild the same full sync().

Failure cases, written before the fix:
1. N streams of one device run N full sync() per commit.
2. Sharing drops a frame: some stream misses the change hint of a commit.
3. A snapshot that started before a commit is reused for a reader woken by that commit.
4. A new stream reuses an older shared snapshot, missing a commit or a write that never hinted.
5. Another Person, another device or the other works mode reads a shared snapshot.
6. Revocation leaves one of several shared streams open and still pushing.
7. Cancelling a stream that waits for the shared read stalls or cancels the others.
8. Closing the last stream leaves its commit-hint subscription behind.
9. A stream whose fresh first sync is newer than the shared snapshot steps back to it on wake.
10. Separate HTTP requests bypass sharing, or a link-code commit fails to refresh every reader.

Real SQLite, identity, pairing and Work rows; only the chat model is faked.
Artifact: test-results/sse-shared-snapshot/<test>.json (sync and SQL counts per phase).
"""

import asyncio
import json
import subprocess
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, update
from tests.integration.test_client_continuation import live
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_app_messages import app_env as app_fixture
from tests.unit.test_client_api import bearer, pair
from tests.unit.test_client_views import decode, setup_views
from tests.unit.test_client_works import owner, seeded

from yuki.persistence.database import Database
from yuki.runtime.work_schema_v1 import work

admin = admin_fixture
app_env = app_fixture
ROOT = Path(__file__).resolve().parents[2]
STREAMS = 100


def artifact(name, data):
    path = ROOT / "test-results" / "sse-shared-snapshot" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    path.write_text(json.dumps({"source_revision": revision, **data}, indent=2))


def count_syncs(views, monkeypatch):
    calls = []
    sync = views.sync

    async def counted(principal, *, active=False):
        calls.append((principal.device_id, active))
        return await sync(principal, active=active)

    monkeypatch.setattr(views, "sync", counted)
    return calls


def count_sql(database):
    statements = []
    event.listen(
        database.engine.sync_engine,
        "before_cursor_execute",
        lambda *args: statements.append(args[2]),
    )
    return statements


async def bump(database, work_id):
    async with database.immediate_session() as session:
        await session.execute(
            update(work).where(work.c.id == work_id).values(revision=work.c.revision + 1)
        )


async def until_work(stream, work_id, revision):
    while True:
        kind, data = decode(await anext(stream))
        if kind in {"work", "sync"}:
            items = data["works"] if kind == "sync" else [data]
            if any(i["work_id"] == work_id and i["revision"] == revision for i in items):
                return


async def test_streams_of_one_device_share_one_sync_per_commit(app_env, database, monkeypatch):
    env = app_env
    _, _, principal, views = await setup_views(env, database)
    item = await seeded(env, database, group=True)
    calls, statements = count_syncs(views, monkeypatch), count_sql(database)
    streams = [views.stream(principal) for _ in range(STREAMS)]
    for stream in streams:
        kind, initial = decode(await anext(stream))
        assert kind == "sync" and item.row["id"] in {w["work_id"] for w in initial["works"]}
    connect = {"syncs": len(calls), "sql": len(statements)}
    calls.clear()
    statements.clear()
    await bump(database, item.row["id"])
    revision = item.row["revision"] + 1
    await asyncio.wait_for(
        asyncio.gather(*(until_work(s, item.row["id"], revision) for s in streams)), 10
    )
    commit = {"syncs": len(calls), "sql": len(statements)}
    for stream in streams:
        await stream.aclose()
    artifact(
        "one_device",
        {"streams": STREAMS, "connect": connect, "one_commit": commit},
    )
    # Every (re)connect reads afresh; sharing applies to commit wakeups.
    assert connect["syncs"] == STREAMS
    assert commit["syncs"] == 1
    assert not database.commit_hints.subscribers


async def test_snapshot_is_shared_only_by_same_device_and_mode(app_env, database, monkeypatch):
    env = app_env
    first, _, principal, views = await setup_views(env, database)
    mine = await seeded(env, database, group=True)
    await seeded(env, database, account="1002")
    other_device, _ = await owner(env, database, account="1002")
    second_device = await env.identity.issue_for_operator(
        (await env.identity.authenticate(first["token"])).person_id, str(uuid4()), str(uuid4())
    )
    sibling = await env.identity.authenticate(
        (await pair(env.client, second_device["code"]))["token"]
    )
    other = await env.identity.authenticate(other_device["token"])
    calls = count_syncs(views, monkeypatch)
    readers = {
        "full": (principal, False),
        "active": (principal, True),
        "sibling": (sibling, False),
        "other": (other, False),
    }
    streams = {name: views.stream(p, active=a) for name, (p, a) in readers.items()}
    initial = {}
    for name, stream in streams.items():
        kind, initial[name] = decode(await anext(stream))
        assert kind == "sync"
        expected = await views.sync(readers[name][0], active=readers[name][1])
        assert initial[name] == expected, name
    assert mine.row["id"] not in {w["work_id"] for w in initial["other"]["works"]}
    assert initial["other"]["conversations"] != initial["full"]["conversations"]
    calls.clear()
    await bump(database, mine.row["id"])
    revision = mine.row["revision"] + 1
    await asyncio.wait_for(
        asyncio.gather(
            *(until_work(streams[n], mine.row["id"], revision) for n in ("full", "sibling"))
        ),
        10,
    )
    other_frame = decode(await asyncio.wait_for(anext(streams["other"]), 10))
    assert mine.row["id"] not in json.dumps(other_frame)
    await asyncio.wait_for(anext(streams["active"]), 10)
    for stream in streams.values():
        await stream.aclose()
    artifact("isolation", {"readers": len(readers), "syncs_for_one_commit": len(calls)})
    assert sorted(calls) == sorted((p.device_id, a) for p, a in readers.values())
    assert not database.commit_hints.subscribers


async def test_commit_during_shared_sync_is_never_served_stale(app_env, database, monkeypatch):
    env = app_env
    _, _, principal, views = await setup_views(env, database)
    item = await seeded(env, database, group=True)
    sync, gate, entered = views.sync, asyncio.Event(), asyncio.Event()
    gate.set()

    async def gated(actor, *, active=False):
        result = await sync(actor, active=active)
        entered.set()
        await gate.wait()
        return result

    monkeypatch.setattr(views, "sync", gated)
    first, late, abandoned = (views.stream(principal) for _ in range(3))
    for stream in (first, late, abandoned):
        await anext(stream)
    gate.clear()
    entered.clear()
    await bump(database, item.row["id"])
    pending = asyncio.create_task(until_work(first, item.row["id"], item.row["revision"] + 1))
    await asyncio.wait_for(entered.wait(), 10)
    # The in-flight shared read already saw revision+1; this commit lands after it.
    await bump(database, item.row["id"])
    latest = item.row["revision"] + 2
    woken = asyncio.create_task(anext(late))
    dropped = asyncio.create_task(anext(abandoned))
    await asyncio.sleep(0.05)
    assert not woken.done() and not dropped.done()
    dropped.cancel()
    with pytest.raises(asyncio.CancelledError):
        await dropped
    gate.set()
    await asyncio.wait_for(pending, 10)
    kind, data = decode(await asyncio.wait_for(woken, 10))
    assert (kind, data["work_id"], data["revision"]) == ("work", item.row["id"], latest)
    await asyncio.wait_for(until_work(first, item.row["id"], latest), 10)
    for stream in (first, late, abandoned):
        await stream.aclose()
    assert not database.commit_hints.subscribers


async def test_new_stream_reads_writes_that_never_hinted(app_env, database):
    env = app_env
    _, _, principal, views = await setup_views(env, database)
    item = await seeded(env, database, group=True)
    online = views.stream(principal)
    await anext(online)
    await bump(database, item.row["id"])
    await asyncio.wait_for(until_work(online, item.row["id"], item.row["revision"] + 1), 10)
    # Another process (for example the yuki CLI) owns its own Database and hints nobody here.
    other = Database(database.url)
    try:
        await bump(other, item.row["id"])
    finally:
        await other.close()
    reconnect = views.stream(principal)
    kind, snapshot = decode(await anext(reconnect))
    revisions = {w["work_id"]: w["revision"] for w in snapshot["works"]}
    assert kind == "sync" and revisions[item.row["id"]] == item.row["revision"] + 2
    await online.aclose()
    await reconnect.aclose()
    assert not database.commit_hints.subscribers


async def test_fresh_first_sync_never_steps_back_to_older_shared_snapshot(
    app_env, database, monkeypatch
):
    env = app_env
    _, _, principal, views = await setup_views(env, database)
    item = await seeded(env, database, group=True)
    online = views.stream(principal)
    await anext(online)
    sync, armed, woken = views.sync, [True], []

    async def interleaved(actor, *, active=False):
        if armed and armed.pop():
            # The joiner has subscribed: a hinted commit wakes the online stream first,
            # then another process writes before the joiner's own first read.
            await bump(database, item.row["id"])
            woken.append(asyncio.create_task(anext(online)))
            await asyncio.wait(woken, timeout=0.5)
            other = Database(database.url)
            try:
                await bump(other, item.row["id"])
            finally:
                await other.close()
        return await sync(actor, active=active)

    monkeypatch.setattr(views, "sync", interleaved)
    joiner = views.stream(principal)
    kind, snapshot = decode(await asyncio.wait_for(anext(joiner), 10))
    latest = item.row["revision"] + 2
    assert kind == "sync"
    assert {w["work_id"]: w["revision"] for w in snapshot["works"]}[item.row["id"]] == latest
    kind, data = decode(await asyncio.wait_for(anext(joiner), 10))
    assert kind == "refresh", (kind, data)
    kind, data = decode(await asyncio.wait_for(woken[0], 10))
    assert kind == "work" and data["work_id"] == item.row["id"]
    await online.aclose()
    await joiner.aclose()
    assert not database.commit_hints.subscribers


async def test_revocation_ends_every_shared_stream(app_env, database):
    env = app_env
    device, _, principal, views = await setup_views(env, database)
    streams = [views.stream(principal) for _ in range(5)]
    for stream in streams:
        await anext(stream)
    await env.identity.revoke(principal, device["device_id"], str(uuid4()))
    for stream in streams:
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), 10)
    assert not database.commit_hints.subscribers


async def test_link_code_refresh_over_http_does_not_scale_reads_with_streams(
    app_env, database, monkeypatch
):
    device, _ = await owner(app_env, database)
    ended = await seeded(app_env, database, state="completed")
    calls = count_syncs(app_env.files.views, monkeypatch)
    statements = count_sql(database)
    readers, phases = [], []

    async def frame(lines):
        return decode("\n".join([await anext(lines) for _ in range(4)]))

    async with (
        live(app_env.app) as url,
        httpx.AsyncClient(
            base_url=url + "/client/v1/", headers=bearer(device["token"]), trust_env=False
        ) as client,
        AsyncExitStack() as connections,
    ):
        for size in (1, 12):
            while len(readers) < size:
                response = await connections.enter_async_context(client.stream("GET", "stream"))
                response.raise_for_status()
                lines = response.aiter_lines()
                kind, data = await frame(lines)
                assert kind == "sync" and ended.row["id"] in {w["work_id"] for w in data["works"]}
                readers.append(lines)
            calls.clear()
            statements.clear()
            (await client.post("link-codes")).raise_for_status()
            received = await asyncio.gather(*(frame(reader) for reader in readers))
            assert received == [("refresh", {})] * size
            phases.append({"streams": size, "syncs": len(calls), "sql": len(statements)})
        (await client.delete("devices/" + device["device_id"])).raise_for_status()
        assert await asyncio.gather(*(anext(reader, None) for reader in readers)) == [None] * size

    artifact("link_codes", {"commits": phases, "closed_on_revocation": len(readers)})
    assert phases[0]["syncs"] == phases[1]["syncs"]
    assert not database.commit_hints.subscribers
