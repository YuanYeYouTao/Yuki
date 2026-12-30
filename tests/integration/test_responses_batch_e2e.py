"""#984. One ordered Responses delta through real HTTP preparation and parsing.

Failure cases before changing the adapter:
- More outputs rescan every old identity when sending the request or parsing the reply.
- A repeated or partial result moves across control text or images, a missing id
  merges equal messages, or a native item loses its order, id or unhashable output.
- A legacy collision prevents unrelated input, a touched collision slips through,
  a conflicting return triggers a retry, or ambiguous provider calls are dispatched.
- A rejected or incomplete response changes the fallback profile or loses original
  evidence. Also replay test_chatgpt_plan_e2e and test_model_fallback_chain_e2e.
"""

import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from tests.integration.test_chatgpt_plan_e2e import _PIXEL, _call, _message

from yuki.domain.messages import (
    ChatImage,
    ChatMessage,
    ChatRequest,
    FunctionCallOutput,
    ProviderContinuation,
)
from yuki.llm.base import LLMInvalidRequestError
from yuki.llm.deepseek_responses import DeepSeekResponsesProvider
from yuki.llm.openai_responses import OpenAICompatibleResponsesProvider, OpenAIResponsesProvider


def result(key, value):
    return {"type": "function_call_output", "call_id": key, "output": value}


def save(provider, case, values):
    path = Path("test-results/speed") / f"context-{provider}-{case}.json"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(values, indent=2, sort_keys=True) + "\n")


@pytest.fixture(
    params=[DeepSeekResponsesProvider, OpenAIResponsesProvider, OpenAICompatibleResponsesProvider]
)
async def adapter(request):
    bodies, returned = [], []

    async def respond(req):
        bodies.append(req.content)
        return httpx.Response(200, json={"output": returned})

    async with httpx.AsyncClient(
        base_url="https://wire.invalid/", transport=httpx.MockTransport(respond)
    ) as client:
        provider = request.param(
            base_url=str(client.base_url),
            api_key="synthetic",
            timeout_seconds=1,
            max_retries=0,
            client=client,
        )
        yield provider, bodies, returned


@pytest.mark.parametrize("history", [8, 128])
async def test_wire_and_return_each_visit_old_results_once_per_pass(adapter, monkeypatch, history):
    provider, bodies, returned = adapter
    original = provider._item_identity
    visits = [0, 0]

    def count(item):
        if item.get("call_id", "").startswith("old"):
            visits[bool(bodies)] += 1
        return original(item)

    monkeypatch.setattr(provider, "_item_identity", count)
    base = tuple(result(f"old{i}", str(i)) for i in range(history))
    note = {"type": "message", "role": "system", "content": "新观察"}
    photo = {
        "type": "message",
        "role": "user",
        "content": [
            {"type": "input_text", "text": "image"},
            {"type": "input_image", "image_url": _PIXEL},
        ],
    }
    nested = result("paired", [{"z": [1], "a": 2}])
    replay = ProviderContinuation(provider.provider_name, "responses", (nested,))
    value = {"type": "reasoning", "encrypted_content": "same"}
    returned.extend([nested, value, value, _message("done")])
    facts = []
    for width in (1, 8, 32):
        bodies.clear()
        visits[:] = [0, 0]
        delta = tuple(FunctionCallOutput(f"new{i}", "ok") for i in range(width))
        req = ChatRequest(
            (),
            model="fixture",
            continuation=ProviderContinuation(provider.provider_name, "responses", base),
            continuation_items=(
                delta[0],
                ChatMessage("system", "新观察"),
                delta[0],
                ChatMessage("user", "image", images=(ChatImage(_PIXEL),)),
                ChatMessage("assistant", response_item=replay),
                *delta[1:],
            ),
        )
        reply = await provider.complete(req)
        (wire,) = bodies
        inputs = [*base, result("new0", "ok"), note, photo, nested]
        inputs.extend(result(item.call_id, "ok") for item in delta[1:])
        expected = {"model": "fixture", "input": inputs, "stream": False}
        if isinstance(provider, OpenAIResponsesProvider):
            expected.update(store=False, include=["reasoning.encrypted_content"])
        assert wire == httpx.Request("POST", "https://wire.invalid", json=expected).content
        assert reply.continuation.payload == (*inputs, *returned[1:])
        facts.append(
            dict(width=width, visits=list(visits), size=len(wire), sha256=sha256(wire).hexdigest())
        )
    save(provider.provider_name, f"batch-{history}", facts)
    assert all(row["visits"] == facts[0]["visits"] for row in facts)


async def test_collision_rejection_stays_at_its_original_boundary(adapter):
    provider, bodies, returned = adapter
    native = {"type": "reasoning", "id": "fresh", "summary": []}
    prior = (native, result("legacy", "one"), result("legacy", "two"))
    req = ChatRequest(
        (),
        model="fixture",
        continuation=ProviderContinuation(provider.provider_name, "responses", prior),
        continuation_items=(FunctionCallOutput("fresh", "one"),),
    )
    call = _call("read_fixture", {}, "unpaired")
    returned.extend([call, call])
    reply = await provider.complete(req)
    assert reply.incomplete_reason == "duplicate_tool_call_id" and not reply.tool_calls
    assert reply.continuation.payload == (*prior, result("fresh", "one"), call)
    for delta in (
        (FunctionCallOutput("legacy", "one"),),
        (*req.continuation_items, FunctionCallOutput("fresh", "two")),
        (
            ChatMessage(
                "user",
                response_item=ProviderContinuation(
                    provider.provider_name, "responses", (result("fresh", "two"),)
                ),
            ),
            *req.continuation_items,
        ),
    ):
        with pytest.raises(LLMInvalidRequestError, match="conflicting results"):
            await provider.complete(replace(req, continuation_items=delta))
    assert len(bodies) == 1
    returned[:] = [result("fresh", "two")]
    with pytest.raises(LLMInvalidRequestError, match="conflicting results"):
        await provider.complete(req)
    assert len(bodies) == 2
    save(provider.provider_name, "collisions", dict(attempts=len(bodies), status=reply.status))
