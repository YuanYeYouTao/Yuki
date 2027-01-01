"""#983/#984. Compare resource use, never require a particular machine's latency.

Failure matrix written before changing the runtime (phase3-runtime.md R01–R16):
- Cold/warm direct, silent and Work turns misattribute preparation, HTTP, control,
  tools, actual delivery or diagnostic drain. Passive reads hold the writer or another
  writer takes a pooled connection while queued. Count each wait at its own boundary.
- Generation, revocation, cross-source, lease, budget and permission changes between
  snapshots are missed, unpublished candidates become public, cancellation leaks a lock.
- The first response is saved twice or skipped. A later same-ID response reuses the
  prior key, tool receipt or budget. A refusal or control barrier looks like idle time.
- Increasing history, observations or output size multiplies re-encoding. Reuse mixes
  roots or aliases equal messages with distinct rendering hints, skips a changed or
  media-bearing record, loses an input, bypasses verification, or races cancellation/GC.
- Recovery at dispatch or T1/T2/T3 buys a lost response again or repeats a tool.
  Compaction, continuation and interleaved roots must preserve exact paid history.
- A long stream requires two decodes. Missing terminal, invalid suffix, refusal after
  output or a charged rejection switches providers, executes a partial tool, loses
  usage, or leaks a connection. Empty terminal output drops the preceding items.
- The paired cancellation, authority, crash, compact, GC, quota and concurrency tests
  in the task book exercise the fault boundaries. Here one real ingress drives the
  local HTTP server and SQLite together. No chat text or credentials in artifacts.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections import Counter
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from sqlalchemy import event, text
from tests.conftest import MemorySender
from tests.integration import test_chatgpt_plan_e2e as plan
from tests.integration import test_execution_continuity_e2e as scene

from yuki.domain.messages import ChatMessage
from yuki.execution_trace.recorder import TraceRecorder
from yuki.llm import chatgpt_plan
from yuki.llm.base import LLMInvalidResponseError, LLMUnavailableError
from yuki.persistence.diagnostic_writer import DiagnosticWriter
from yuki.runtime.protocol_schema import objects
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_journal import decode_transcript
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import journal, work
from yuki.services.turn_execution import _PrimaryDispatch


def save(name, payload):
    root = Path("test-results/phase3/runtime") / os.environ.get("YUKI_RUNTIME_SAMPLE", "latest")
    root.mkdir(exist_ok=True, parents=True)
    (root / f"{name}.json").write_text(json.dumps(payload, indent=2) + "\n")


class Sample:
    def __init__(self, database, monkeypatch):
        self.clock = time.perf_counter()
        self.starting = asyncio.Event()
        self.counts = Counter()
        self.sessions = Counter()
        self.events = []
        self.engine = database.engine.sync_engine
        for kind in ("read_session", "immediate_session"):
            monkeypatch.setattr(database, kind, self.watch_sessions(getattr(database, kind)))
        predicate = WorkRepository._business_input_clause
        classify = ProtocolStore.cacheable_record

        def checked(**options):
            start = time.perf_counter()
            result = predicate(**options)
            self.counts["predicate_us"] += round((time.perf_counter() - start) * 1e6)
            self.counts["predicate_requests"] += 1
            return result

        def classified(record):
            self.counts["record_classifications"] += 1
            return classify(record)

        monkeypatch.setattr(WorkRepository, "_business_input_clause", staticmethod(checked))
        monkeypatch.setattr(ProtocolStore, "cacheable_record", staticmethod(classified))
        timing = database._record_timing
        put = ProtocolStore.put
        verify = ProtocolStore._verify
        compare = ChatMessage.__eq__
        fingerprint = ChatMessage.__hash__
        select_boundary = _PrimaryDispatch.__post_init__
        selecting = False
        send = httpx.AsyncClient.send
        stream = chatgpt_plan._events

        def timed(phase, seconds):
            self.counts[phase + "_us"] += round(seconds * 1e6)
            timing(phase, seconds)

        async def encoded(store, value):
            digest = await put(store, value)
            self.counts["encoded_bytes"] += store.prepared_sizes[digest]
            if isinstance(value, dict) and "native_tool_events" in value:
                self.counts["observation_encodes"] += 1
                self.counts["observation_bytes"] += store.prepared_sizes[digest]
            return digest

        def verified(store, digest):
            self.counts["verified"] += 1
            return verify(store, digest)

        def selected(dispatch):
            nonlocal selecting
            selecting = True
            try:
                select_boundary(dispatch)
            finally:
                selecting = False

        def compared(message, other):
            self.counts["message_equality"] += 1
            if selecting:
                self.counts["boundary_comparisons"] += 1
            return compare(message, other)

        def hashed(message):
            if selecting:
                self.counts["boundary_hashes"] += 1
            return fingerprint(message)

        async def sent(client, request, *args, **kwargs):
            if not request.url.path.endswith("/responses"):
                return await send(client, request, *args, **kwargs)
            self.counts["wire_request_bytes"] += len(request.content)
            self.mark("http_send")
            result = await send(client, request, *args, **kwargs)
            self.mark("http_received")
            return result

        def decoded(*args, **kwargs):
            started = time.perf_counter()
            try:
                self.counts["stream_passes"] += 1
                yield from stream(*args, **kwargs)
            finally:
                self.counts["stream_us"] += round((time.perf_counter() - started) * 1e6)

        monkeypatch.setattr(database, "_record_timing", timed)
        monkeypatch.setattr(ProtocolStore, "put", encoded)
        monkeypatch.setattr(ProtocolStore, "_verify", verified)
        monkeypatch.setattr(ChatMessage, "__eq__", compared)
        monkeypatch.setattr(ChatMessage, "__hash__", hashed)
        monkeypatch.setattr(_PrimaryDispatch, "__post_init__", selected)
        monkeypatch.setattr(httpx.AsyncClient, "send", sent)
        monkeypatch.setattr(chatgpt_plan, "_events", decoded)

    def watch_sessions(self, context):
        def enter(*args, **kwargs):
            frame = sys._getframe(1)
            self.sessions[
                f"{context.__name__} {frame.f_globals['__name__']}.{frame.f_code.co_name}"
            ] += 1
            return context(*args, **kwargs)

        return enter

    def checkout(self, *_):
        self.counts["checkouts"] += 1

    def statement(self, _conn, _cursor, statement, _args, context, _many):
        self.counts["sql"] += 1
        if statement == "BEGIN IMMEDIATE":
            self.counts["begin_us"] += round((time.perf_counter() - self.begin) * 1e6)
        if context.isupdate and context.compiled.statement.table is objects:
            self.counts["object_updates"] += 1
        if context.isinsert and context.compiled.statement.table.name == journal.name:
            self.mark(context.compiled_parameters[0]["phase"])

    def before(self, _conn, _cursor, statement, *_):
        if statement == "BEGIN IMMEDIATE":
            self.begin = time.perf_counter()
            self.starting.set()

    def mark(self, stage):
        self.events.append(
            dict(
                stage=stage,
                us=round((time.perf_counter() - self.clock) * 1e6),
                counts=dict(self.counts),
                sessions=dict(self.sessions),
            )
        )

    def __enter__(self):
        event.listen(self.engine, "checkout", self.checkout)
        event.listen(self.engine, "before_cursor_execute", self.before)
        event.listen(self.engine, "after_cursor_execute", self.statement)
        return self

    def __exit__(self, *_):
        event.remove(self.engine, "checkout", self.checkout)
        event.remove(self.engine, "before_cursor_execute", self.before)
        event.remove(self.engine, "after_cursor_execute", self.statement)


@pytest.mark.parametrize(
    "turn,diagnostics",
    [("silent", False), ("direct", False), ("work", False), ("work", True), ("group", False)],
)
async def test_first_http_dispatch(database, tmp_path, monkeypatch, turn, diagnostics):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    answers = []
    if turn in ("work", "group"):
        answers.append(
            plan._answer(plan._call("set_short_note", {"slot": 1, "text": "one"}, "note"))
        )
    if turn != "silent":
        answers.append(plan._answer(plan._call("send", {"text": "fixture"}, "say")))
    answers.append(plan._answer(plan._message("done")))
    async with plan._openai(monkeypatch, *answers, *answers) as server:
        executor = plan._executor(
            database, await plan._signed_in(server, tmp_path), plan._plan(server)
        )
        chat.runtime.runner._models = executor
        writer = DiagnosticWriter()
        if diagnostics:
            await writer.start()
            executor.traces = TraceRecorder(database, writer=writer)
        try:
            with Sample(database, monkeypatch) as sample:
                for key in ("cold", "warm"):
                    inbound = scene._group if turn == "group" else scene._private
                    sample.mark(key)
                    result = await harness.processor.handle(inbound(env, key, key), MemorySender())
                    sample.mark("returned")
                    assert result.reason == "chat", result
        finally:
            if diagnostics:
                await writer.close()
            await executor.close()
    roots = await scene._rows(database, work)
    sends = len(scene._private_sends(env))
    save(
        f"{turn}-{diagnostics}",
        dict(
            requests=len(server.bodies), roots=len(roots), private_sends=sends, events=sample.events
        ),
    )
    assert sample.counts["stream_passes"] == len(server.bodies) == 2 * len(answers)
    assert len(roots) == (2 if turn in ("work", "group") else 0)
    assert all(root["state"] == "completed" for root in roots)
    if turn != "group":
        assert sends == (0 if turn == "silent" else 2)


@pytest.mark.parametrize("rounds,size", [(2, 64), (8, 64), (8, 8192)])
async def test_long_prefix_and_cold_read(database, tmp_path, monkeypatch, rounds, size):
    def respond(_):
        step = len(provider.requests)
        sample.mark("model")
        if step <= rounds:
            response = scene._call("set_short_note", {"slot": 1, "text": str(step)}, "same")
            return replace(response, content=f"{step}-" + "x" * size)
        if step == rounds + 1:
            return scene._call("send", {"text": "sent once"}, "say")
        return "done"

    provider = scene.ScriptedProvider(respond)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    with Sample(database, monkeypatch) as sample:
        result = await harness.processor.handle(
            scene._private(env, "fixture", "start"), MemorySender()
        )
        sample.mark("returned")
    assert result.reason == "chat"
    (root,) = await scene._rows(database, work)
    (budget,) = await scene._rows(database, budgets)
    (row,) = await scene._rows(database, journal)
    fresh = ProtocolStore(database)
    raw = await fresh.hydrate(json.loads(row["payload_json"]))
    restored = decode_transcript(raw["transcript"]).request()
    observations = raw["metadata"]["progress"]["model_observations"]
    save(
        f"prefix-{rounds}-{size}",
        dict(
            models=budget["models"],
            tools=budget["tools"],
            restored=len(restored.messages),
            observations=len(observations),
            events=sample.events,
        ),
    )
    assert budget["models"] == root["model_requests"] == len(provider.requests) == rounds + 2
    assert len(scene._private_sends(env)) == 1
    assert [item["content"] for item in observations[:rounds]] == [
        f"{index + 1}-" + "x" * size for index in range(rounds)
    ]
    assert restored.messages[: len(provider.requests[0].messages)] == provider.requests[0].messages


@pytest.mark.parametrize("suffix", ["success", "malformed", "failed"])
async def test_terminal_does_not_hide_suffix(database, monkeypatch, tmp_path, suffix):
    events = plan._answer(plan._message("last"))
    events[1:1] = [{"type": "response.output_text.delta", "delta": "x" * 64}] * 2048
    events[-1]["response"]["output"] = []
    data = plan._sse(events)
    if suffix == "malformed":
        data += b"data: {\n\n"
    elif suffix == "failed":
        data += plan._sse(plan._refused("rate_limit_exceeded"))
    async with plan._openai(monkeypatch, data) as server:
        executor = plan._executor(
            database, await plan._signed_in(server, tmp_path), plan._plan(server)
        )
        try:
            with Sample(database, monkeypatch) as sample:
                error, response = await plan._outcome(executor)
                sample.mark("returned")
        finally:
            await executor.close()
    save(
        f"stream-{suffix}",
        dict(
            bytes=len(data),
            attempts=len(server.bodies),
            events=sample.events,
            error=type(error).__name__ if error else None,
        ),
    )
    assert sample.counts["stream_passes"] == len(server.bodies) == 1
    if suffix == "success":
        assert error is None
        assert response.content == "last" and response.completion_tokens == 10
    else:
        expected = LLMInvalidResponseError if suffix == "malformed" else LLMUnavailableError
        assert isinstance(error, expected) and response is None


async def test_real_writer_waits(database, monkeypatch):
    async def write(label):
        sample.mark(f"{label}_waiting")
        async with database.immediate_session() as session:
            sample.mark(f"{label}_acquired")
            await session.execute(text("CREATE TABLE IF NOT EXISTS sample (n INTEGER)"))
            await session.execute(text("INSERT INTO sample VALUES(1)"))
        sample.mark(f"{label}_committed")

    with Sample(database, monkeypatch) as sample:
        async with AsyncExitStack() as held:
            blocker = await held.enter_async_context(database.engine.connect())
            await blocker.execute(text("BEGIN IMMEDIATE"))
            one = asyncio.create_task(write("one"))
            sample.starting.clear()
            await asyncio.wait_for(sample.starting.wait(), 5)
            two = asyncio.create_task(write("two"))
            await asyncio.sleep(0.02)
            sample.mark("release")
            assert sample.counts["checkouts"] == 2
        await asyncio.gather(one, two)
    save("sqlite", sample.events)
    async with database.read_session() as reader:
        assert await reader.scalar(text("SELECT COUNT(*) FROM sample")) == 2


async def test_cold_rendering_hints_and_changed_observations(database):
    # The hints are intentionally excluded from ordinary membership equality.
    # The next protocol request must nevertheless reproduce each item's own hints.
    store = ProtocolStore(database)
    plain = ChatMessage("user", "same")
    records = (plain, replace(plain, cache_breakpoint=True), replace(plain, chat_span=(0, 4)))
    assert all(item == plain for item in records)
    digests = tuple([await store.put_record(item) for item in records])
    observation = dict(sequence=1, content="before", tool_calls=[])
    payload = dict(
        transcript=dict(
            chain_id="chain",
            items=[{} for _ in records],
            messages_count=len(records),
            continuation=None,
        ),
        pending=[],
        metadata={"progress": {"model_observations": [observation]}},
    )
    first = await store.manifest(payload, item_digests=digests)
    async with store.publication("owner"):
        pass
    observation["tool_calls"].append({"id": "new"})
    for item in records:
        await store.put_record(item)
    second = await store.manifest(payload, item_digests=digests)
    async with store.publication("owner"):
        pass
    cold = ProtocolStore(database)
    prior = await cold.hydrate(first)
    updated = await cold.hydrate(second)
    restored = decode_transcript(updated["transcript"]).request().messages
    hints = [(record.cache_breakpoint, record.chat_span) for record in restored]
    save("hints", dict(hints=hints, objects=len(set(digests))))
    assert prior["metadata"]["progress"]["model_observations"][0]["tool_calls"] == []
    assert updated["metadata"]["progress"]["model_observations"] == [observation]
    assert hints == [(item.cache_breakpoint, item.chat_span) for item in records]


async def test_reused_observation_still_verified(database):
    # A previous manifest does not establish that a file still exists or is valid.
    store = ProtocolStore(database)
    payload = dict(
        transcript=dict(chain_id="chain", items=[], messages_count=0, continuation=None),
        pending=[],
        metadata={"progress": {"model_observations": [{"content": "immutable"}]}},
    )
    original = await store.manifest(payload)
    async with store.publication("owner"):
        pass
    metadata = await store.get(original["metadata_ref"])
    (digest,) = metadata["progress"]["model_observation_refs"]
    path = store._path(digest)
    path.unlink()
    renewed = await store.manifest(payload)
    async with store.publication("owner"):
        pass
    assert await store.hydrate(renewed) == {**payload, "file_media": []}
    path.write_bytes(b"damaged")
    with pytest.raises(ValueError, match="work_protocol_object_corrupt"):
        await store.manifest(payload)
        async with store.publication("owner"):
            pytest.fail("published a corrupted object")
    save("verification", dict(missing_repaired=True, corrupt_refused=True))


@pytest.mark.parametrize("arrivals", [1, 8, 16])
async def test_arrivals_share_the_next_dispatch(database, tmp_path, monkeypatch, arrivals):
    # During a paid call, new directed messages must remain in public order. No
    # amount of equal payloads permits consuming the next admission by accident.
    def respond(request):
        step = len(provider.requests)
        if step <= 2:
            return scene._call("set_short_note", {"slot": 1, "text": str(step)}, f"note{step}")
        # More than one page of pending admissions can reject the first send.
        previous = scene._tool_results(request).get(f"say{step - 1}", {})
        if step == 3 or previous.get("error") == "new_input_before_execution":
            return scene._call("send", {"text": "sent once"}, f"say{step}")
        return "done"

    provider = scene.ScriptedProvider(respond, pauses=(2,))
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)

    async def receive(identity):
        return await harness.processor.handle(
            scene._private(env, identity, identity), MemorySender()
        )

    first = asyncio.create_task(receive("start"))
    await provider.wait(2)
    keys = [f"part-{index:02d}" for index in range(arrivals)]
    try:
        for key in keys:
            accepted = await receive(key)
            assert accepted.reason == "work_input_queued"
    finally:
        provider.release[2].set()
    with Sample(database, monkeypatch) as sample:
        result = await asyncio.wait_for(first, 10)
        sample.mark("returned")
    request = scene._plain(provider.requests[2])
    positions = [request.index(key) for key in keys]
    save(
        f"boundary-{arrivals}",
        dict(
            events=sample.events,
            arrived=arrivals,
            ordered=positions == sorted(positions),
            sent=len(scene._private_sends(env)),
        ),
    )
    assert result.reason == "chat" and len(scene._private_sends(env)) == 1
    assert positions == sorted(positions)
    assert scene._tool_results(provider.requests[2])["note2"]["executed"] is False


async def test_live_storage_policy_at_the_next_checkpoint(database, tmp_path, monkeypatch):
    # Narrow reads must still follow the current global overrides after the turn
    # starts. The deployment's physical capacity is independent of a Person.
    provider = scene.ScriptedProvider(
        lambda _: (
            scene._call("set_short_note", {"slot": 1, "text": "tune"}, "note")
            if len(provider.requests) == 1
            else "done"
        ),
        pauses=(2,),
    )
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    config = chat._runtime_config
    resolve = config._resolve
    refresh = ProtocolStore.refresh_policy
    phases = []
    reads = 0

    def counted(*args, **kwargs):
        nonlocal reads
        reads += 1
        return resolve(*args, **kwargs)

    async def checked(store):
        start = reads
        await refresh(store)
        phases.append(dict(resolved=reads - start, limit=store.policy.object_max_bytes))

    monkeypatch.setattr(config, "_resolve", counted)
    monkeypatch.setattr(ProtocolStore, "refresh_policy", checked)
    first = asyncio.create_task(
        harness.processor.handle(scene._private(env, "storage policy", "policy"), MemorySender())
    )
    await provider.wait(2)
    try:
        before = (await config.snapshot()).work_storage
        changed = await config.set_override(
            "storage.protocol_object_max_bytes",
            before.object_max_bytes // 2,
            scope_type="global",
            scope_id="",
            actor_user_id="10001",
            trigger_message_id="policy-edit",
        )
        assert changed.success
        current = (await config.snapshot()).work_storage
    finally:
        provider.release[2].set()
    result = await asyncio.wait_for(first, 10)
    save("live-policy", {"samples": phases, "requests": len(provider.requests)})
    assert result.reason == "chat"
    assert phases[0]["limit"] == before.object_max_bytes
    assert phases[-1]["limit"] == current.object_max_bytes != before.object_max_bytes


async def test_pool_wait_does_not_block_checkin(database, monkeypatch):
    # An occupied pool blocks checkout, not SQLite. A second writer must remain
    # outside the pool, and cancelling that waiter must not drop the first commit.
    engine = database.engine
    pool = engine.sync_engine.pool
    waiting = asyncio.Event()
    acquired = asyncio.Event()

    async def write():
        waiting.set()
        async with database.immediate_session() as session:
            acquired.set()
            await session.execute(text("CREATE TABLE pool_sample (n INTEGER)"))
            await session.execute(text("INSERT INTO pool_sample VALUES(1)"))

    async with AsyncExitStack() as held:
        for _ in range(pool.size() + pool._max_overflow):
            await held.enter_async_context(engine.connect())
        with Sample(database, monkeypatch) as sample:
            one = asyncio.create_task(write())
            await waiting.wait()
            waiting.clear()
            two = asyncio.create_task(write())
            await waiting.wait()
            await asyncio.sleep(0.02)
            sample.mark("saturated")
            assert not acquired.is_set() and sample.counts["checkouts"] == 0
            two.cancel()
            with pytest.raises(asyncio.CancelledError):
                await two
            sample.mark("first_checkin")
            await held.aclose()
            await asyncio.wait_for(one, 10)
            sample.mark("committed")
    async with database.read_session() as reader:
        assert await reader.scalar(text("SELECT COUNT(*) FROM pool_sample")) == 1
    save("pool", sample.events)
