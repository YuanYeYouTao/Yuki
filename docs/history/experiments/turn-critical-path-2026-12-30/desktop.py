"""Local Desktop reference server. Only the model and the web endpoint are scripted."""

import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from tests.support import desktop_reference_server, soul_reference_server

from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider
from yuki.web.deepseek import DeepSeekWebSearchProvider

container = soul_reference_server.ApplicationContainer
calls = []
step = 0
case = -1


def web(request):
    path = request.url.path
    data = json.loads(request.content)
    calls.append((case, path))
    page = f"https://example.org/report/{case}"
    if path == "/v1/tools/search":
        assert data["query"] == f"report {case}"
        return httpx.Response(
            200, json={"results": [{"title": "Report", "url": page, "snippet": f"Index {case}"}]}
        )
    assert path == "/v1/tools/fetch" and data == {"url": page}
    return httpx.Response(
        200, json={"title": "Report", "content": f"Figure {case} " + "data " * 12000}
    )


def runtime(*args, **kwargs):
    app = container(*args, **kwargs)
    app.web_provider.activate(
        DeepSeekWebSearchProvider(
            api_key="fixture",
            client=httpx.AsyncClient(
                base_url=DeepSeekWebSearchProvider.base_url, transport=httpx.MockTransport(web)
            ),
        )
    )
    return app


def response(*tools):
    return ChatResponse(
        content="",
        latency_seconds=0,
        tool_calls=tuple(
            ToolCall(str(uuid4()), ToolFunction(name, json.dumps(args))) for name, args in tools
        ),
    )


async def answer(self, request):
    global case, step
    if step == 0:
        case += 1
    if case == 0:
        # The reference server first submits its fixture publisher's own upload.
        return response(("send", {"text": "Fixture ready", "end_turn": True}))
    mode = (case - 1) % 3
    page = f"https://example.org/report/{case}"
    if step:
        evidence = str(request.messages) + str(request.continuation_items)
        assert (f"Index {case}" if step == 1 else f"Figure {case}") in evidence
        if step == 1:
            assert page in evidence
    if step < mode:
        step += 1
        if step == 1:
            return response(("web_search", {"query": f"report {case}"}))
        return response(("read_webpage", {"url": page}))
    assert [p for i, p in calls if i == case] == ["/v1/tools/search", "/v1/tools/fetch"][:mode]
    step = 0
    text = ("Direct", "Index", "Figure")[mode] + f" {case}"
    if not mode:
        return response(("send", {"text": text, "end_turn": True}))
    return response(
        ("send", {"text": text + "\nSource " + page}),
        ("manage_task", {"action": "finish", "result": text}),
    )


if __name__ == "__main__":
    with (
        patch.object(soul_reference_server, "ApplicationContainer", runtime),
        patch.object(FakeLLMProvider, "_complete", answer),
    ):
        desktop_reference_server.main()
    Path("calls.json").write_text(json.dumps(calls))
