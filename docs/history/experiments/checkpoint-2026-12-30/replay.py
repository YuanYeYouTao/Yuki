"""#984 before/after. Run with pytest on this file, using only loopback.

Failure cases fixed before implementation:
A) changing one tool result changes the protocol prefix, bytes or order of earlier items.
B) a missing response, repeated purchase, tool or send makes the smaller result meaningless.
C) serialization is shifted from the journal into a different object or the SQL manifest.
D) a warm read masks an invalid durable journal. Decode in an independent store.
E) terminal, acceptance and tool gaps are counted together, or the growing HTTP
   payload is mistaken for a local storage improvement. Record them separately.
"""

import hashlib
import json
import os
import time
from pathlib import Path
from statistics import median

import httpx
import pytest
from tests.conftest import MemorySender
from tests.integration import test_chatgpt_plan_e2e as plan
from tests.integration import test_execution_continuity_e2e as scene

from yuki.capabilities.coordinator import ToolInvocationCoordinator
from yuki.llm.chatgpt_plan import ChatGPTPlanProvider
from yuki.runtime import protocol_store
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_journal import decode_transcript
from yuki.runtime.work_schema_v1 import journal, work

pytest_plugins = ["tests.conftest"]


def source_digest():
    source = Path(protocol_store.__file__)
    if tree := os.environ.get("REPLAY_SOURCE"):
        assert source.resolve().is_relative_to(Path(tree).resolve())
    return hashlib.sha256(source.read_bytes()).hexdigest()


@pytest.mark.parametrize("rounds", [2, 4, 8, 16])
@pytest.mark.parametrize("size", [64, 8192])
async def test_chain(database, tmp_path, monkeypatch, rounds, size):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    tokens = [f"item-{i:02d}-" + "x" * size for i in range(rounds)]

    def content(items):
        return [
            part["text"]
            for item in items
            for part in item.get("content", [])
            if isinstance(part, dict) and part.get("type") == "output_text"
        ]

    answers = [
        plan._answer(
            {**plan._message(token), "id": f"msg_{i}"},
            plan._call("set_short_note", {"slot": 1, "text": str(i)}, f"note{i}"),
        )
        for i, token in enumerate(tokens)
    ]
    answers.append(plan._answer(plan._call("send", {"text": "fixture"}, "say")))
    answers.append(plan._answer(plan._message("done")))
    put = ProtocolStore.put_bytes
    manifest = ProtocolStore.manifest
    send = httpx.AsyncClient.send
    complete = ChatGPTPlanProvider.complete
    batch = ToolInvocationCoordinator.execute_batch
    platform = env.bot.call_api
    confirmations = []
    offers, objects, manifests, http = [], {}, [], []
    dispatch, received, entered, exited = [], [], [], []

    async def offered(store, content):
        digest = await put(store, content)
        objects[digest] = len(content)
        offers.append(len(content))
        return digest

    async def saved(store, *args, **kwargs):
        result = await manifest(store, *args, **kwargs)
        manifests.append(len(json.dumps(result, ensure_ascii=False).encode()))
        return result

    async def post(client, request, *args, **kwargs):
        if request.url.path.endswith("/responses"):
            http.append(len(request.content))
            dispatch.append(time.perf_counter())
        return await send(client, request, *args, **kwargs)

    async def returned(*args, **kwargs):
        response = await complete(*args, **kwargs)
        received.append(time.perf_counter())
        return response

    async def confirmed(action, **kwargs):
        receipt = await platform(action, **kwargs)
        if action == "send_private_msg":
            assert receipt["message_id"]
            confirmations.append(time.perf_counter())
        return receipt

    async def tool(*args, **kwargs):
        entered.append(time.perf_counter())
        result = await batch(*args, **kwargs)
        exited.append(time.perf_counter())
        return result

    monkeypatch.setattr(ProtocolStore, "put_bytes", offered)
    monkeypatch.setattr(ProtocolStore, "manifest", saved)
    monkeypatch.setattr(httpx.AsyncClient, "send", post)
    monkeypatch.setattr(env.bot, "call_api", confirmed)
    monkeypatch.setattr(ChatGPTPlanProvider, "complete", returned)
    monkeypatch.setattr(ToolInvocationCoordinator, "execute_batch", tool)
    async with plan._openai(monkeypatch, *answers) as server:
        executor = plan._executor(
            database, await plan._signed_in(server, tmp_path), plan._plan(server)
        )
        chat.runtime.runner._models = executor
        try:
            start = time.perf_counter()
            result = await harness.processor.handle(
                scene._private(env, "sample", "start"), MemorySender()
            )
            elapsed = time.perf_counter() - start
        finally:
            await executor.close()

    assert result.reason == "chat", result
    (root,) = await scene._rows(database, work)
    (budget,) = await scene._rows(database, budgets)
    (row,) = await scene._rows(database, journal)
    stored = await ProtocolStore(database).hydrate(json.loads(row["payload_json"]))
    restored = decode_transcript(stored["transcript"]).request()
    assert len(scene._private_sends(env)) == len(confirmations) == 1
    assert root["state"] == "completed"
    assert budget["models"] == len(dispatch) == len(received) == len(server.bodies) == rounds + 2
    assert len(entered) == len(exited) == rounds + 1
    for index, body in enumerate(server.bodies):
        assert content(body["input"]) == tokens[:index]
    assert restored.continuation
    assert content(restored.continuation.payload)[:rounds] == tokens
    before = [round(1000 * (entered[i] - received[i]), 3) for i in range(1, rounds)]
    after = [round(1000 * (dispatch[i + 1] - exited[i]), 3) for i in range(1, rounds)]
    stats = {
        "source_sha256": source_digest(),
        "rounds": rounds,
        "size": size,
        "requests": len(http),
        "tools": budget["tools"],
        "sends": len(scene._private_sends(env)),
        "encoded_bytes": sum(offers),
        "unique_bytes": sum(objects.values()),
        "manifest_bytes": sum(manifests),
        "wire_bytes": sum(http),
        "first_http_ms": round(1000 * (dispatch[0] - start), 3),
        "first_confirmation_ms": round(1000 * (confirmations[0] - start), 3),
        "objects": len(objects),
        "before_ms": before,
        "after_ms": after,
        "medians_ms": [median(before), median(after)],
        "elapsed_ms": round(1000 * elapsed, 3),
    }
    path = Path("test-results/checkpoint-growth") / os.environ.get("SAMPLE", "latest")
    path.mkdir(exist_ok=True, parents=True)
    (path / f"{rounds}-{size}.json").write_text(json.dumps(stats, indent=2) + "\n")
