"""#808: one commit must not make every open /stream rebuild the same full sync().

Failure cases, written before the fix:
1. N streams of one device run N full sync() per commit.
2. Sharing drops a frame: some stream misses the change hint of a commit.
3. A snapshot that started before a commit is reused for a reader woken by that commit.
4. A new stream reuses an older shared snapshot, missing a commit or a write that never hinted.
5. Another Person or another device reads a shared snapshot.
6. Revocation leaves one of several shared streams open and still pushing.
7. Cancelling a stream that waits for the shared read stalls or cancels the others.
8. Closing the last stream leaves its commit-hint subscription behind.
9. A stream whose fresh first sync is newer than the shared snapshot steps back to it on wake.
10. Separate HTTP requests bypass sharing, or a link-code commit fails to refresh every reader.

The stream syncs only active root Works (#808, the full works mode is removed):
11. A plain /stream still syncs ended or child Works.
12. sync() still reads history: as ended Works accumulate (each with a tool effect) its SQL
    statements, the Works it reports, or the SQLite VM steps of its statements grow.
13. A client still sending works=active (Desktop) is refused, or its first frame differs from
    a plain connection's.
14. An active root Work that ends leaves a plain stream silent: no frame shows it left.
15. One device's works=active and plain streams keep separate snapshots, so one commit costs
    one sync() per former mode.
16. The SDK watch (no parameters) stops refreshing when an active Work changes or ends.

Real SQLite, identity, pairing and Work rows; only the chat model is faked.
Artifact: test-results/sse-shared-snapshot/<test>.json (sync and SQL counts per phase).
history_scale.json repeats exactly: per history size, the Works synced, the reads, the VM steps
beyond the smallest history and the Work query plans. history_scale_timing.json keeps the
absolute VM steps and median sync time, which vary by run and machine.
"""

import asyncio
import json
import sqlite3
import statistics
import subprocess
import time
from contextlib import AsyncExitStack
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, insert, update
from tests.integration.test_client_continuation import live
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_app_messages import app_env as app_fixture
from tests.unit.test_client_api import bearer, pair
from tests.unit.test_client_views import decode, setup_views
from tests.unit.test_client_works import owner, seeded

from yuki.client_sdk import Outbox, PersonalClient
from yuki.persistence.database import Database
from yuki.runtime.work_schema_v1 import effects, work

admin = admin_fixture
app_env = app_fixture
ROOT = Path(__file__).resolve().parents[2]
STREAMS = 100
HISTORY = (1, 2001, 10001)


def artifact(name, data):
    path = ROOT / "test-results" / "sse-shared-snapshot" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    path.write_text(json.dumps({"source_revision": revision, **data}, indent=2))


def count_syncs(views, monkeypatch):
    calls = []
    sync = views.sync

    async def counted(principal):
        calls.append(principal.device_id)
        return await sync(principal)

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


async def next_frame(lines):
    return decode("\n".join([await anext(lines) for _ in range(4)]))


async def add_child(database, parent):
    identity = str(uuid4())
    async with database.immediate_session() as session:
        await session.execute(
            insert(work).values(
                {**parent, "id": identity, "source_key": identity, "parent_work_id": parent["id"]}
            )
        )
    return identity


async def add_history(database, template, start, stop):
    """Ended root Works, each with one tool step, as a long-lived owner accumulates them."""
    identities = [f"history-{index:05d}" for index in range(start, stop)]
    if not identities:
        return
    async with database.immediate_session() as session:
        await session.execute(
            insert(work),
            [
                {**template, "id": identity, "source_key": identity, "state": "completed"}
                for identity in identities
            ],
        )
        await session.execute(
            insert(effects),
            [
                {
                    "effect_key": identity,
                    "work_id": identity,
                    "kind": "tool",
                    "state": "accepted",
                    "receipt_json": "{}",
                    "created": 1.0,
                    "updated": 1.0,
                }
                for identity in identities
            ],
        )


def capture_reads(database):
    captured = []

    def record(_connection, _cursor, statement, parameters, _context, _many):
        if statement.lstrip().upper().startswith(("SELECT", "WITH")):
            captured.append((statement, parameters))

    event.listen(database.engine.sync_engine, "before_cursor_execute", record)
    return captured


def replay(path, statements):
    """Re-run captured reads on a plain connection; VM steps grow with every row visited."""
    connection = sqlite3.connect(path)
    steps = 0

    def step():
        nonlocal steps
        steps += 1
        return 0

    plans = set()
    try:
        for statement, parameters in statements:
            connection.set_progress_handler(step, 1)
            connection.execute(statement, parameters).fetchall()
            connection.set_progress_handler(None, 1)
            plans.update(
                row[3]
                for row in connection.execute("EXPLAIN QUERY PLAN " + statement, parameters)
                if "runtime_work" in row[3]
            )
    finally:
        connection.close()
    return steps, sorted(plans)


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


async def test_snapshot_is_shared_only_by_same_device(app_env, database, monkeypatch):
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
    readers = {"mine": principal, "sibling": sibling, "other": other}
    streams = {name: views.stream(reader) for name, reader in readers.items()}
    initial = {}
    for name, stream in streams.items():
        kind, initial[name] = decode(await anext(stream))
        assert kind == "sync"
        assert initial[name] == await views.sync(readers[name]), name
    assert mine.row["id"] not in {w["work_id"] for w in initial["other"]["works"]}
    assert initial["other"]["conversations"] != initial["mine"]["conversations"]
    calls.clear()
    await bump(database, mine.row["id"])
    revision = mine.row["revision"] + 1
    await asyncio.wait_for(
        asyncio.gather(
            *(until_work(streams[n], mine.row["id"], revision) for n in ("mine", "sibling"))
        ),
        10,
    )
    other_frame = decode(await asyncio.wait_for(anext(streams["other"]), 10))
    assert mine.row["id"] not in json.dumps(other_frame)
    for stream in streams.values():
        await stream.aclose()
    artifact("isolation", {"readers": len(readers), "syncs_for_one_commit": len(calls)})
    assert sorted(calls) == sorted(reader.device_id for reader in readers.values())
    assert not database.commit_hints.subscribers


async def test_commit_during_shared_sync_is_never_served_stale(app_env, database, monkeypatch):
    env = app_env
    _, _, principal, views = await setup_views(env, database)
    item = await seeded(env, database, group=True)
    sync, gate, entered = views.sync, asyncio.Event(), asyncio.Event()
    gate.set()

    async def gated(actor):
        result = await sync(actor)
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
    # Both unscoped writes reached the late reader together. The general
    # invalidation must not suppress the newest concrete revision, or vice versa.
    assert decode(await asyncio.wait_for(woken, 10)) == ("refresh", {})
    kind, data = decode(await asyncio.wait_for(anext(late), 10))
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

    async def interleaved(actor):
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
        return await sync(actor)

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
    current = await seeded(app_env, database)
    calls = count_syncs(app_env.files.views, monkeypatch)
    statements = count_sql(database)
    readers, phases = [], []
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
                kind, data = await next_frame(lines)
                assert kind == "sync" and current.row["id"] in {w["work_id"] for w in data["works"]}
                readers.append(lines)
            calls.clear()
            statements.clear()
            (await client.post("link-codes")).raise_for_status()
            received = await asyncio.gather(*(next_frame(reader) for reader in readers))
            assert received == [("refresh", {"areas": ["me"]})] * size
            phases.append({"streams": size, "syncs": len(calls), "sql": len(statements)})
        (await client.delete("devices/" + device["device_id"])).raise_for_status()
        assert await asyncio.gather(*(anext(reader, None) for reader in readers)) == [None] * size

    artifact("link_codes", {"commits": phases, "closed_on_revocation": len(readers)})
    assert phases[0]["syncs"] == phases[1]["syncs"]
    assert not database.commit_hints.subscribers


async def test_sync_reads_only_active_roots_however_long_the_history(app_env, database):
    env = app_env
    _, _, principal, views = await setup_views(env, database)
    current = await seeded(env, database)
    reads = capture_reads(database)
    rows, steps, timings, history = [], {}, {}, 0
    for size in HISTORY:
        # Include the first ended Work in the same series, with its tool step.
        # A separate random root can leave the active key last in the index
        # only for the baseline, changing SQLite's final range check.
        await add_history(database, current.row, history, size)
        history = size
        reads.clear()
        snapshot = await views.sync(principal)
        measured = list(reads)
        assert [item["work_id"] for item in snapshot["works"]] == [current.row["id"]]
        steps[str(size)], plans = replay(database.engine.url.database, measured)
        rows.append(
            {
                "history_works": size,
                "synced_works": len(snapshot["works"]),
                "sql_statements": len(measured),
                "extra_vm_steps": steps[str(size)] - steps[str(HISTORY[0])],
                "work_plans": plans,
            }
        )
        elapsed = []
        for _ in range(21):
            started = time.perf_counter()
            await views.sync(principal)
            elapsed.append(time.perf_counter() - started)
        timings[str(size)] = round(statistics.median(elapsed) * 1000, 2)
    artifact("history_scale", {"history": rows})
    # Absolute steps and wall time vary by run and machine; history_scale.json must repeat.
    artifact("history_scale_timing", {"vm_steps": steps, "median_sync_ms": timings, "runs": 21})
    costs = [
        {key: row[key] for key in ("synced_works", "sql_statements", "extra_vm_steps")}
        for row in rows
    ]
    assert costs == [{**costs[0], "extra_vm_steps": 0}] * len(HISTORY), costs


async def test_works_active_and_plain_streams_share_the_same_snapshot(
    app_env, database, monkeypatch
):
    device, _ = await owner(app_env, database)
    current = await seeded(app_env, database)
    ended = await seeded(app_env, database, state="completed")
    child = await add_child(database, current.row)
    calls = count_syncs(app_env.files.views, monkeypatch)
    statuses, first, woke = {}, {}, {}
    async with (
        live(app_env.app) as url,
        httpx.AsyncClient(
            base_url=url + "/client/v1/", headers=bearer(device["token"]), trust_env=False
        ) as client,
        AsyncExitStack() as connections,
    ):
        readers = {}
        for name, path in (("plain", "stream"), ("works_active", "stream?works=active")):
            response = await connections.enter_async_context(client.stream("GET", path))
            statuses[name] = response.status_code
            response.raise_for_status()
            readers[name] = response.aiter_lines()
            first[name] = await next_frame(readers[name])
        calls.clear()
        await bump(database, current.row["id"])
        for name, lines in readers.items():
            woke[name] = await asyncio.wait_for(next_frame(lines), 10)
    synced = {
        name: [item["work_id"] for item in data["works"]] for name, (_, data) in first.items()
    }
    artifact(
        "former_modes",
        {
            "statuses": statuses,
            "first_frames_equal": first["plain"] == first["works_active"],
            "synced": {
                name: {
                    "current": current.row["id"] in works,
                    "ended": ended.row["id"] in works,
                    "child": child in works,
                }
                for name, works in synced.items()
            },
            "syncs_for_one_commit": len(calls),
            "woke": {name: kind for name, (kind, _) in woke.items()},
        },
    )
    assert statuses == {"plain": 200, "works_active": 200}
    assert synced["plain"] == [current.row["id"]], synced
    assert first["plain"] == first["works_active"]
    assert len(calls) == 1, calls
    assert woke["plain"] == woke["works_active"]
    assert woke["plain"][0] == "work" and woke["plain"][1]["work_id"] == current.row["id"]
    assert not database.commit_hints.subscribers


async def test_plain_stream_and_sdk_watch_follow_active_work_change_and_end(
    app_env, database, tmp_path
):
    device, _ = await owner(app_env, database)
    changing = await seeded(app_env, database)
    ending = await seeded(app_env, database)
    observed = {}

    async def watched(watch, identity, check):
        refreshes = 0
        while True:
            home = await anext(watch)
            refreshes += 1
            found = [item for item in home["works"] if item["work_id"] == identity]
            if found and check(found[0]):
                return refreshes

    async def until_left(lines, identity, revision):
        while True:
            kind, data = await next_frame(lines)
            if kind == "sync" and identity not in {item["work_id"] for item in data["works"]}:
                return kind
            if kind == "work" and data["work_id"] == identity and data["revision"] > revision:
                return kind

    async with (
        live(app_env.app) as url,
        httpx.AsyncClient(
            base_url=url + "/client/v1/", headers=bearer(device["token"]), trust_env=False
        ) as client,
    ):
        sdk = PersonalClient(url, device["token"], Outbox(tmp_path / "watch.sqlite"))
        watch = sdk.watch(reconnect_delay=0.01)
        try:
            await asyncio.wait_for(anext(watch), 10)
            async with client.stream("GET", "stream") as response:
                lines = response.aiter_lines()
                assert (await next_frame(lines))[0] == "sync"
                await bump(database, changing.row["id"])
                kind, data = await asyncio.wait_for(next_frame(lines), 10)
                observed["change_frame"] = [kind, data.get("revision")]
                observed["change_refreshes"] = await asyncio.wait_for(
                    watched(
                        watch,
                        changing.row["id"],
                        lambda item: item["revision"] == changing.row["revision"] + 1,
                    ),
                    10,
                )
                cancelled = await client.post(
                    f"works/{ending.row['id']}/cancel",
                    json={"request_id": str(uuid4()), "expected_revision": ending.row["revision"]},
                )
                cancelled.raise_for_status()
                observed["end_frame"] = await asyncio.wait_for(
                    until_left(lines, ending.row["id"], ending.row["revision"]), 10
                )
                observed["end_refreshes"] = await asyncio.wait_for(
                    watched(watch, ending.row["id"], lambda item: item["state"] == "cancelled"),
                    10,
                )
        finally:
            await watch.aclose()
            await sdk.close()
    artifact("active_work_change_and_end", observed)
    assert observed["change_frame"] == ["work", changing.row["revision"] + 1]
    assert observed["end_frame"] in {"sync", "work"}
    assert not database.commit_hints.subscribers


async def test_sdk_refreshes_associations_without_a_message_edit(app_env, database, tmp_path):
    """C13: a stable event cursor cannot certify that its work is unchanged."""
    device, _ = await owner(app_env, database)
    current = await seeded(app_env, database)
    identity = current.row["id"]
    revisions = []
    async with live(app_env.app) as url:
        sdk = PersonalClient(url, device["token"], Outbox(tmp_path / "associations.sqlite"))
        watch = sdk.watch()
        try:
            # "failed" changes only a terminal record outside the root snapshot.
            for state in (None, "completed", "failed", "queued"):
                if state:
                    async with database.immediate_session() as writer:
                        await writer.execute(
                            update(work)
                            .where(work.c.id == identity)
                            .values(state=state, revision=work.c.revision + 1)
                        )
                snapshot = await asyncio.wait_for(anext(watch), 10)
                row = next(item for item in snapshot["works"] if item["work_id"] == identity)
                message = next(
                    item
                    for item in sdk.events[current.event.canonical_conversation_id]
                    if item["event_id"] == current.event.id
                )
                revisions.append([row["revision"], message["work_card_revisions"][identity]])
        finally:
            await watch.aclose()
            await sdk.close()
    artifact("sdk_associations", {"revisions": revisions})
    assert all(home == page for home, page in revisions)
