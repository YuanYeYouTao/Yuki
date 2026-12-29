"""Failure matrix before implementation. SQLite writer through the real SSE iterator.

A. Closed before subscribe, closure/overflow while initial or later sync is in flight,
   cancellation and device revocation can leave a reader or emit stale data.
B. Savepoint rollback can leak a receipt or silence its outer commit. A committed savepoint
   can publish before an outer rollback. Multiple scopes may wake the same stream twice.
C. A callback can throw after commit, losing the confirmed outcome or other readers.
D. Delivery-only and local activity read the whole snapshot. An already-known Work might
   refresh every active root. An unrelated subscription may be touched. Late association,
   revision-stable changes, terminal removal or pending progress may disappear.
E. An unchanged SDK Home can recopy every cached event, or reuse a changed entry.
   Original event watch and full Home need different signals. A stream may not see a
   second change during a scoped read. Further cases in the joint X01-X06 matrix.
"""

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import update
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_app_messages import app_env as app_fixture
from tests.unit.test_client_views import decode, setup_views
from tests.unit.test_client_works import seeded

from yuki.persistence import commit_hints as changes
from yuki.runtime.work_schema_v1 import work

admin = admin_fixture
app_env = app_fixture


def evidence(name, data):
    path = Path("test-results/scoped-sync") / f"{name}.json"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(data, indent=2))


async def bump(session, identity):
    await session.execute(
        update(work).where(work.c.id == identity).values(revision=work.c.revision + 1)
    )


@pytest.mark.parametrize("when", ["before", "during", "overflow"])
async def test_finished_stream_never_reregisters(app_env, database, monkeypatch, when):
    _, _, principal, views = await setup_views(app_env, database)
    hints = database.commit_hints
    original = views.sync
    reads = []

    async def closing(reader):
        value = await original(reader)
        reads.append(1)
        if when == "during":
            hints.close()
        if when == "overflow":
            (queue,) = hints.subscribers
            for _ in range(queue.maxsize + 1):
                hints.publish()
        return value

    monkeypatch.setattr(views, "sync", closing)
    if when == "before":
        hints.close()
    stream = views.stream(principal)
    try:
        response = await anext(stream, None)
        evidence(when, {"reads": len(reads), "sent": bool(response)})
        assert response is None and len(reads) == int(when != "before")
        assert not hints._people and not hints._readers and not hints._activity
    finally:
        await stream.aclose()


async def test_savepoints_and_callback_do_not_lose_committed_work(app_env, database):
    _, _, principal, views = await setup_views(app_env, database)
    item = await seeded(app_env, database)
    stream = views.stream(principal)
    hints = database.commit_hints
    try:
        await anext(stream)
        (queue,) = hints.subscribers
        called = []
        identity = item.row["id"]
        with pytest.raises(ValueError, match="outer"):
            async with database.immediate_session() as session:
                async with session.begin_nested():
                    await bump(session, identity)
                    changes.mark_change(session, "delivery", person=principal.person_id)
                assert queue.empty()
                raise ValueError("outer")
        assert queue.empty()
        async with database.immediate_session() as session:
            with pytest.raises(ValueError, match="inner"):
                async with session.begin_nested():
                    await bump(session, identity)
                    changes.mark_change(session, "delivery", person=principal.person_id)
                    changes.notify_only(session, lambda: called.append("revoked"))
                    raise ValueError("inner")
            await bump(session, identity)
        kind, value = decode(await asyncio.wait_for(anext(stream), 3))
        assert kind == "work" and value["revision"] == item.row["revision"] + 1

        def broken():
            called.append("failed")
            raise ValueError("after commit")

        async with database.immediate_session() as session:
            await bump(session, identity)
            changes.notify_only(session, broken)
            changes.notify_only(session, lambda: called.append("other"))
        assert called == ["failed", "other"]
        kind, value = decode(await asyncio.wait_for(anext(stream), 3))
        assert kind == "work" and value["revision"] == item.row["revision"] + 2
        evidence("savepoint", {"after_commit": called, "frame": kind})
    finally:
        await stream.aclose()


async def test_receipt_and_scoped_work_do_not_read_full_home(app_env, database, monkeypatch):
    _, _, principal, views = await setup_views(app_env, database)
    item = await seeded(app_env, database)
    hints = database.commit_hints
    stream = views.stream(principal)
    original = views.sync
    full = []

    async def observe(reader):
        full.append(True)
        return await original(reader)

    async def frame():
        return decode(await asyncio.wait_for(anext(stream), 3))

    try:
        assert (await frame())[0] == "sync"
        monkeypatch.setattr(views, "sync", observe)
        hints.delivery_changed(principal.conversation_id)
        assert await frame() == ("receipts", {"areas": ["delivery"]})
        assert not full
        (queue,) = hints.subscribers
        identity = item.row["id"]
        async with database.immediate_session() as session:
            async with session.begin_nested():
                await bump(session, identity)
                changes.mark_change(session, "delivery", conversation=principal.conversation_id)
            changes.mark_work_change(
                session,
                identity,
                people={principal.person_id},
                conversations={principal.conversation_id},
            )
            changes.scope_commit(session)
        assert queue.qsize() == 1
        assert await frame() == ("receipts", {"areas": ["delivery"]})
        kind, data = await frame()
        assert kind == "work" and data["revision"] == item.row["revision"] + 1
        assert not full
        async with database.immediate_session() as session:
            await session.execute(
                update(work).where(work.c.id == identity).values(state="completed")
            )
            changes.mark_work_change(
                session,
                identity,
                people={principal.person_id},
                conversations=set(),
            )
            changes.scope_commit(session)
        kind, replacement = await frame()
        assert kind == "sync" and replacement.pop("replacement")
        assert replacement == await original(principal)
        evidence("scoped", {"full_reads": len(full), "terminal": kind})
    finally:
        await stream.aclose()


async def test_sdk_reuses_unchanged_history_and_only_resolves_sent(app_env, database, tmp_path):
    from uuid import uuid4

    from tests.integration.test_phase2_client_receipts import send
    from tests.unit.test_app_messages import drain
    from tests.unit.test_client_works import owner

    from yuki.client_sdk import Outbox, PersonalClient

    a, _ = await owner(app_env, database)
    outbox = Outbox(tmp_path / "scoped.sqlite")
    sdk = PersonalClient("http://test", a["token"], outbox, http=app_env.client)
    draft = await sdk.prepare_message("unsent")
    await send(app_env, a["token"], str(uuid4()))
    await drain(app_env)
    first = await sdk.refresh()
    entry = first["main"]["conversation_id"]
    rows = sdk.events[entry]
    assert len(rows) == 2
    await sdk.refresh()
    assert sdk.events[entry] is rows
    assert outbox.get(draft)["state"] == "draft"
    await send(app_env, a["token"], str(uuid4()))
    await drain(app_env)
    await sdk.refresh()
    assert len(sdk.events[entry]) == 4 and len(rows) == 2
    assert [row["request_id"] for row in outbox.pending()] == [draft]
    evidence("sdk", {"before": len(rows), "after": len(sdk.events[entry])})


@pytest.mark.parametrize("length", [0, 1000])
async def test_step_projection_does_not_reread_a_long_history(app_env, database, length):
    """Insert, update a prior step, tie, backwards clock and coalesced writes.

    Compare tokens to a fresh aggregate after every batch. No read of historical effects
    is needed for a known insert followed by a later receipt. Existing max can fall.
    """
    from sqlalchemy import event, insert

    from yuki.runtime.work_schema_v1 import effects

    _, _, principal, views = await setup_views(app_env, database)
    item = await seeded(app_env, database)
    identity = item.row["id"]
    if length:
        async with database.immediate_session() as writer:
            await writer.execute(
                insert(effects),
                [
                    dict(
                        effect_key=f"external-{i}",
                        work_id=identity,
                        kind="tool",
                        state="accepted",
                        created=float(i),
                        updated=float(i),
                    )
                    for i in range(length)
                ],
            )
    stream = views.stream(principal)
    assert decode(await anext(stream))[0] == "sync"
    base = 10000000000.0
    counts = []
    engine = database.engine.sync_engine
    queries = []

    def capture(_connection, _cursor, sql, *_):
        if "runtime_work_effects" in sql and "SELECT" in sql:
            queries.append(1)

    async def change(key, stamp, *, new):
        async with database.immediate_session() as writer:
            if new:
                await writer.execute(
                    insert(effects).values(
                        effect_key=key,
                        work_id=identity,
                        kind="tool",
                        state="prepared",
                        created=stamp,
                        updated=stamp,
                    )
                )
            else:
                await writer.execute(
                    update(effects).where(effects.c.effect_key == key).values(updated=stamp)
                )
            changes.mark_work_change(
                writer,
                identity,
                people={principal.person_id},
                conversations=set(),
                step=changes.StepChange(inserted=new, updated=stamp),
            )
            changes.scope_commit(writer)

    try:
        for batch in [
            [("a", base, True)],
            [("a", base + 1, False), ("b", base + 2, True)],
            [("c", base + 2, True)],
            [("c", base - 1, False), ("b", base - 2, False)],
        ]:
            for key, stamp, new in batch:
                await change(key, stamp, new=new)
            event.listen(engine, "before_cursor_execute", capture)
            try:
                kind, current = decode(await asyncio.wait_for(anext(stream), 4))
            finally:
                event.remove(engine, "before_cursor_execute", capture)
            counts.append(len(queries))
            queries.clear()
            assert kind == "work"
            assert current in (await views.sync(principal))["works"]
        evidence(f"steps-{length}", {"length": length, "effect_reads": counts})
        assert counts[:2] == [0, 0]
    finally:
        await stream.aclose()


async def test_revoked_between_receipt_and_work_never_delivers_late_frame(app_env, database):
    """The first receipt may leave the socket blocked until after a device revocation."""
    from uuid import uuid4

    device, _, actor, views = await setup_views(app_env, database)
    item = await seeded(app_env, database)
    stream = views.stream(actor)
    try:
        await anext(stream)
        async with database.immediate_session() as session:
            await bump(session, item.row["id"])
            changes.mark_change(session, "delivery", conversation=actor.conversation_id)
        assert decode(await anext(stream))[0] == "receipts"
        await app_env.identity.revoke(actor, device["device_id"], str(uuid4()))
        frame = await asyncio.wait_for(anext(stream, None), 3)
        evidence("revoked", {"late_frame": bool(frame)})
        assert frame is None
    finally:
        await stream.aclose()


@pytest.mark.parametrize("case", ["memory", "input"])
async def test_wait_and_resume_do_not_refresh_unrelated_desktop(app_env, database, tmp_path, case):
    """Native two-instance replay showed broadcasts from both writes.

    Old owner, distinct offline identity, repeated UUID, original charge and memory
    evidence all have to survive. Only the actual recipient sees the input.
    """
    from sqlalchemy import select
    from tests.unit.test_client_works import owner

    from yuki.client_sdk import Outbox, PersonalClient
    from yuki.persistence.models import MemoryToolReceiptModel
    from yuki.tool_results.recorder import ToolReceiptRepository

    device, _, actor, views = await setup_views(app_env, database)
    item = await seeded(app_env, database, group=True, state="waiting_user")
    stranger, _ = await owner(app_env, database, account="1002")
    other = await app_env.identity.authenticate(stranger["token"])
    hints = database.commit_hints
    streams = [views.stream(principal) for principal in (other, actor)]
    try:
        _, initial = decode(await anext(streams[0]))
        (unrelated,) = hints.subscribers
        await anext(streams[1])
        (mine,) = hints.subscribers - {unrelated}
        if case == "memory":
            await ToolReceiptRepository(database).record_receipt(
                provider_id="core",
                tool_name="terminal_exec",
                success=True,
                error_category=None,
                result_excerpt="fixture",
                trigger_event_id=item.event.id,
                bot_user_id=item.source.as_json()["bot_user_id"],
                canonical_conversation_id=item.event.canonical_conversation_id,
                tool_call_id="original-call",
                execution_id="original-execution",
            )
            async with database.read_session() as reader:
                receipt = await reader.scalar(select(MemoryToolReceiptModel))
                assert receipt.trigger_event_id == item.event.id
        else:
            sdk = PersonalClient(
                "http://test",
                device["token"],
                Outbox(tmp_path / "outbox.sqlite"),
                http=app_env.client,
            )
            request = await sdk.prepare_input(item.row["id"], "answer")
            result = await sdk.submit(request)
            assert result["state"] == "accepted" and result["result"]["input_id"]
            assert (await sdk.resolve(request))["result"]["target"] == item.row["id"]
        evidence(case, {"other": unrelated.qsize(), "actor": mine.qsize()})
        assert (await views.sync(other)) == initial and unrelated.empty()
        assert mine.qsize() == int(case == "input")
        if case == "input":
            kind, change = decode(await anext(streams[1]))
            assert kind == "receipts" and "delivery" in change["areas"]
    finally:
        for stream in streams:
            await stream.aclose()
