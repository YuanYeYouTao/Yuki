"""Offline cost of preparing a subscription request and decoding complete SSE.

Run at the repository root. The adapter only serializes synthetic messages and
parses local byte strings. Its client cannot send a request.
"""

import asyncio
import json
import statistics
import time
from pathlib import Path

import httpx

from yuki.domain.messages import ChatMessage, ChatRequest
from yuki.llm.chatgpt_plan import ChatGPTPlanProvider
from yuki.llm.json_http import _tools_digest
from yuki.runtime.subagent_tools import subagent_tools
from yuki.runtime.work_control import work_control_tools
from yuki.sandbox.environment_tools import environment_tools
from yuki.social.tools import social_tool_definitions
from yuki.workspace.tools import workspace_tools


def offline(_):
    raise AssertionError("the assembly experiment has no upstream")


def stream(count):
    event = json.dumps({"type": "response.output_text.delta", "delta": "文字"}, ensure_ascii=False)
    final = json.dumps(
        {"type": "response.completed", "response": {"output": [], "status": "completed"}}
    )
    body = f"data: {event}\n\n" * count + f"data: {final}\n\n"
    return httpx.Response(200, content=body.encode())


def measure(provider, request, prepared, response):
    samples = {"prepare": [], "digest": [], "sse": []}
    for index in range(110):
        for label, fn in (
            ("prepare", lambda: provider._prepare(request)),
            ("digest", lambda: _tools_digest(prepared.payload["tools"])),
            ("sse", lambda: provider._decode(response)),
        ):
            start = time.perf_counter()
            result = fn()
            elapsed = time.perf_counter() - start
            if index >= 10:
                samples[label].append(elapsed * 1000)
            if label == "prepare":
                assert result.request.content == prepared.request.content
                assert result.tools_sha256 == prepared.tools_sha256
            elif label == "digest":
                assert result == prepared.tools_sha256
            else:
                assert result == ({"output": [], "status": "completed"}, None)
    return {
        k: {"median_ms": round(statistics.median(v), 4), "p90_ms": round(sorted(v)[89], 4)}
        for k, v in samples.items()
    }


async def main():
    url = "https://example.invalid"
    async with httpx.AsyncClient(base_url=url, transport=httpx.MockTransport(offline)) as client:
        provider = ChatGPTPlanProvider(
            accounts=None,
            account="",
            client=client,
            base_url=url,
            timeout_seconds=30,
            max_retries=0,
        )
        tools = (
            *social_tool_definitions(),
            *workspace_tools(),
            *environment_tools(),
            *subagent_tools(),
            *work_control_tools(),
        )
        messages = tuple(
            ChatMessage("user" if i % 2 else "assistant", "聊天文本。" * 20) for i in range(800)
        )
        request = ChatRequest(messages=messages, model="sample", tools=tools)
        prepared = provider._prepare(request)
        return {
            "request_bytes": len(prepared.request.content),
            "tools": len(tools),
            "messages": len(messages),
            "by_delta_count": {
                count: measure(provider, request, prepared, stream(count)) for count in (50, 1000)
            },
        }


if __name__ == "__main__":
    output = Path("test-results/model-http-followup/assembly.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(asyncio.run(main()), indent=2) + "\n")
    print(output)
