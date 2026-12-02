"""Gemini ends a turn after a tool result with STOP and no parts; that is an empty answer.

Observed on gemini-4-neon (official API, 2026-12-02): after `send` succeeded the second
request returned `{"finishReason": "STOP", "content": {}}`, which the parser rejected as
invalid and turned every delivered reply into an llm_failure turn.
"""

import httpx
import pytest

from yuki.domain.messages import ChatMessage, ChatRequest, ModelResponseStatus
from yuki.llm.base import LLMInvalidResponseError
from yuki.llm.gemini import GeminiProvider

USAGE = {"promptTokenCount": 10, "candidatesTokenCount": 1, "totalTokenCount": 11}


async def complete(candidate: dict):
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"candidates": [candidate], "usageMetadata": USAGE})

    async with httpx.AsyncClient(
        base_url="https://model.invalid/", transport=httpx.MockTransport(reply)
    ) as client:
        adapter = GeminiProvider(
            base_url="https://model.invalid",
            api_key="offline",
            timeout_seconds=1,
            max_retries=0,
            client=client,
        )
        return await adapter.complete(
            ChatRequest((ChatMessage("user", "hi"),), model="gemini-test")
        )


@pytest.mark.parametrize(
    "candidate",
    [
        {"finishReason": "STOP", "content": {}},
        {"finishReason": "STOP", "content": {"role": "model"}},
        {"finishReason": "STOP"},
        {"finishReason": "STOP", "content": {"role": "model", "parts": []}},
    ],
    ids=["empty-content", "role-only", "no-content", "empty-parts"],
)
async def test_stop_without_parts_is_an_empty_completed_answer(candidate):
    response = await complete(candidate)
    assert response.content == ""
    assert response.tool_calls == ()
    assert response.status is ModelResponseStatus.COMPLETED


async def test_max_tokens_without_parts_stays_truncated():
    response = await complete({"finishReason": "MAX_TOKENS", "content": {}})
    assert response.content == ""
    assert response.status is not ModelResponseStatus.COMPLETED


@pytest.mark.parametrize(
    "candidate",
    [
        {"finishReason": "SAFETY", "content": {}},
        {"finishReason": "STOP", "content": {"parts": "not-a-list"}},
        {"finishReason": "STOP", "content": "not-an-object"},
    ],
    ids=["blocked", "parts-not-list", "content-not-object"],
)
async def test_blocked_or_malformed_responses_stay_invalid(candidate):
    with pytest.raises(LLMInvalidResponseError):
        await complete(candidate)
