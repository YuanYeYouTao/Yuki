"""Isolated #911 experiment at 648dd214. Synthetic people, temporary SQLite and local HTTP."""

import asyncio
import json
import os
from collections import Counter
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from tests.conftest import MemorySender
from tests.integration import test_chatgpt_plan_e2e as plan
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_shared_local_agent_e2e import _pair_desktop, _person
from tests.support.client_identity import client_identity_service
from tests.unit.test_client_views import decode

from yuki.client_api.identity import ClientError
from yuki.client_api.views import ClientViews
from yuki.client_api.works import ClientWorks, personal_work
from yuki.execution_trace.recorder import TraceRecorder
from yuki.persistence import commit_hints
from yuki.persistence.diagnostic_writer import DiagnosticWriter
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work


def trial(monkeypatch, hints, actor, mode, totals):
    # Only this fixture knows the complete reader set before the run. It is checked
    # separately with personal_work. Never infer a general audience from one actor.
    mark = ContextVar("trial", default=None)

    def instrument(cls, fn):
        @wraps(fn)
        async def run(*args, **kwargs):
            token = mark.set((asyncio.current_task(), fn, kwargs.get("publication")))
            try:
                return await fn(*args, **kwargs)
            finally:
                mark.reset(token)

        monkeypatch.setattr(cls, fn.__name__, run)

    for method in (
        WorkRepository.checkpoint,
        WorkRepository.prepare_effect,
        WorkRepository.admit_dispatch,
        WorkRepository.record_effect,
    ):
        instrument(WorkRepository, method)
    save = WorkJournal.save
    instrument(WorkJournal, save)
    original = hints.committed
    publish = hints.publish

    def count_publish():
        totals["global"] += 1
        publish()

    def commit(session):
        totals["committed"] += 1
        scope = mark.get()
        if (
            mode == "original"
            or not scope
            or scope[0] is not asyncio.current_task()
            or any(
                k in session.info
                for k in (commit_hints._CHANGE, commit_hints._NOTIFY, commit_hints.AGENT_PROGRESS)
            )
        ):
            return original(session)
        _, fn, publication = scope
        if fn is save:
            if publication is not None:
                return original(session)
            totals["internal"] += 1
            return hints.internal_commit()
        if mode != "indexed":
            return original(session)
        # Keep the original unscoped notification for actual readers. Change only
        # the recipients of these four operations, never the write or the reads.
        totals["targeted"] += 1
        hints.generation += 1
        for queue in tuple(hints._people.get(actor, ())):
            hints._readers[queue].refresh.add(None)
            hints._wake(queue)

    monkeypatch.setattr(hints, "publish", count_publish)
    monkeypatch.setattr(hints, "committed", commit)


@pytest.mark.parametrize(
    "layout,devices,mode",
    [("paired", n, mode) for n in (0, 1, 2, 4, 8, 16) for mode in ("original", "indexed")][
        :: -1 if os.getenv("SYNC_CURVE") == "reverse" else 1
    ]
    if os.getenv("SYNC_CURVE")
    else [
        ("people", 1, "original"),
        ("one-token", 8, "original"),
        ("devices", 8, "original"),
        ("people", 8, "original"),
        ("people", 8, "internal"),
        ("people", 8, "indexed"),
        ("people", 16, "original"),
        ("people", 16, "indexed"),
    ],
)
async def test_replay(database, tmp_path, monkeypatch, layout, devices, mode):
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    identity = client_identity_service(database, env.router)
    fixture = SimpleNamespace(database=database, env=env, chat=identity)
    actor = await _person(fixture, "10001", private=True)
    assert actor == env.person
    principals = []
    for i in range(16 if layout == "paired" else devices):
        if i and layout == "one-token":
            principals.append(principals[0])
        else:
            person = (
                await _person(fixture, str(10001 + i), private=True)
                if i and layout in ("people", "paired")
                else actor
            )
            principals.append(await identity.authenticate(await _pair_desktop(fixture, person)))
    owner_credential = principals[0]
    paired = len(set(principals))
    if layout == "paired":
        assert len({p.person_id for p in principals}) == paired == 16
        for p in principals:
            assert len((await identity.me(p))["devices"]) == 1
        principals = principals[:devices]
    unique = set(principals)
    assert len(unique) == (1 if layout == "one-token" else devices)
    assert len({p.person_id for p in unique}) == (devices if layout in ("people", "paired") else 1)
    directory_count = (
        devices
        if layout == "paired"
        else sum([len((await identity.me(p))["devices"]) for p in unique])
    )
    answers = [
        plan._answer(plan._call("set_short_note", {"slot": 1, "text": str(i)}, "note" + str(i)))
        for i in range(8)
    ]
    answers.extend(
        (
            plan._answer(plan._call("send", {"text": "fixture"}, "say")),
            plan._answer(plan._message("done")),
        )
    )
    writer = DiagnosticWriter()
    await writer.start()
    async with plan._openai(monkeypatch, *answers) as server:
        executor = plan._executor(
            database, await plan._signed_in(server, tmp_path), plan._plan(server)
        )
        chat.runtime.runner._models = executor
        executor.traces = TraceRecorder(database, writer=writer)
        executor._invocations.writer = writer
        views = ClientViews(
            identity, ClientWorks(identity, {}, external_agents=None), executor.traces
        )
        hints = database.commit_hints
        queues = []
        streams = []
        frames = [Counter() for _ in principals]
        initial = []
        for p in principals:
            before = hints.subscribers.copy()
            stream = views.stream(p)
            kind, body = decode(await anext(stream))
            assert kind == "sync" and body["conversations"]
            initial.append(body)
            streams.append(stream)
            (q,) = hints.subscribers - before
            queues.append(q)

        totals = Counter()
        trial(monkeypatch, hints, actor, mode, totals)
        applied = deepcopy(initial)

        def watch(q, p):
            # The generator calling get again with nothing pending means it has
            # yielded all frames of its prior batch, including replacement sync.
            idle = asyncio.Event()
            get, put = q.get, q.put_nowait

            async def next_hint():
                if q.empty():
                    idle.set()
                return await get()

            def arrive(value):
                idle.clear()
                if value:
                    totals["wake_actor" if p.person_id == actor else "wake_other"] += 1
                put(value)

            monkeypatch.setattr(q, "get", next_hint)
            monkeypatch.setattr(q, "put_nowait", arrive)
            return idle

        idle = [watch(q, p) for q, p in zip(queues, principals, strict=True)]
        confirmed = []
        committed = hints.committed

        def timestamped(session):
            committed(session)
            if posting.get():
                confirmed.append(perf_counter())
                posting.set(False)

        posting = ContextVar("fixture_outgoing", default=False)
        monkeypatch.setattr(hints, "committed", timestamped)

        listener = ContextVar("listener", default=None)
        sql = Counter()

        def after(_conn, _cursor, _statement, _parameters, ctx, _many):
            table = getattr(
                getattr(getattr(ctx, "compiled", None), "statement", None), "table", None
            )
            if ctx.isinsert and getattr(table, "name", None) == "chat_events":
                posting.set(True)

            i = listener.get()
            sql[
                "runtime" if i is None else "actor" if principals[i].person_id == actor else "other"
            ] += 1

        engine = database.engine.sync_engine
        event.listen(engine, "after_cursor_execute", after)

        async def drain(i, stream):
            listener.set(i)
            async for frame in stream:
                kind, body = decode(frame)
                frames[i][kind] += 1
                if principals[i].person_id != actor:
                    assert kind == "refresh" and not body
                if kind == "sync":
                    assert body.pop("replacement", False)
                    applied[i] = body
                elif kind in ("conversation", "activity", "work"):
                    field, key = {
                        "conversation": ("conversations", "conversation_id"),
                        "work": ("works", "work_id"),
                        "activity": ("activity", "conversation_id"),
                    }[kind]
                    current = applied[i][field]
                    pos = next(
                        (j for j, x in enumerate(current) if x[key] == body[key]), len(current)
                    )
                    current[pos : pos + 1] = [body]

        tasks = [asyncio.create_task(drain(i, stream)) for i, stream in enumerate(streams)]
        try:
            async with asyncio.timeout(60):
                await asyncio.gather(*(e.wait() for e in idle))
                start = perf_counter()
                result = await harness.processor.handle(
                    scene._private(env, "fixture", "start"), MemorySender()
                )
                elapsed = perf_counter() - start
                await writer.drain()
                while not all(e.is_set() for e in idle):
                    await asyncio.gather(*(e.wait() for e in idle))
                assert all(not task.done() for task in tasks)
                for q in queues:
                    q.put_nowait(False)
                await asyncio.gather(*tasks)
            assert not hints._readers and not hints._activity and not hints._people
            assert not hints.subscribers and result.reason == "chat"
            assert len(server.bodies) == len(answers) and len(scene._private_sends(env)) == 1
            health = await writer.health()
            assert health["failures"] == health["dropped"] == 0
        finally:
            event.remove(engine, "after_cursor_execute", after)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await writer.close()
            await executor.close()
        (root,) = await scene._rows(database, work)
        (budget,) = await scene._rows(database, budgets)
        assert root["state"] == "completed" and (budget["models"], budget["tools"]) == (10, 9)
        if not principals:
            async with database.read_session() as session:
                row = await personal_work(session, owner_credential.person_id, root["id"])
                assert row["state"] == "completed"
        for i, p in enumerate(principals):
            owner = p.person_id == actor
            final = await views.sync(p)
            assert applied[i] == final
            async with database.read_session() as session:
                if owner:
                    row = await personal_work(session, p.person_id, root["id"])
                    assert row["state"] == "completed"
                    assert final["conversations"] != initial[i]["conversations"]
                    assert frames[i]["conversation"] and frames[i]["work"]
                else:
                    with pytest.raises(ClientError) as denied:
                        await personal_work(session, p.person_id, root["id"])
                    assert denied.value.code == "not_found"
                    assert final == initial[i]
                    assert not frames[i]["work"] and not frames[i]["conversation"]
        assert len(confirmed) == 2  # one incoming and one outgoing, both committed
        data = dict(
            confirmation_ms=round((confirmed[-1] - start) * 1000, 2),
            revision=os.environ["REPLAY_REVISION"],
            trial=os.environ.get("TRIAL", "standalone"),
            verified_views=len(applied),
            layout=layout,
            streams=devices,
            credentials=len(unique),
            mode=mode,
            paired=paired,
            devices_in_me=directory_count,
            processor_ms=round(elapsed * 1000, 2),
            sql=sql,
            hints=totals,
            unrelated_refresh=sum(
                f["refresh"]
                for f, p in zip(frames, principals, strict=True)
                if p.person_id != actor
            ),
            models=budget["models"],
            tools=budget["tools"],
            delivered=len(scene._private_sends(env)),
            frames=frames,
        )
        dest = Path(os.environ["REPLAY_OUT"])
        (dest / f"{layout}-{devices}-{mode}.json").write_text(json.dumps(data, indent=2))
        print({k: v for k, v in data.items() if k != "frames"}, flush=True)
