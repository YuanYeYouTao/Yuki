"""Add receive and decode timing to the existing local Responses HTTP E2E."""

import httpx
import pytest

from yuki.llm import chatgpt_plan


@pytest.fixture(autouse=True)
def wire_boundaries(monkeypatch, request):
    sample = request.module.Sample
    initialize = sample.__init__
    original = httpx.Response.aiter_raw

    def setup(self, *args, **kwargs):
        async def chunks(response, *args, **kwargs):
            first = True
            async for chunk in original(response, *args, **kwargs):
                if first and response.request.url.path.endswith("/responses"):
                    self.mark("first_body_chunk")
                    first = False
                yield chunk

        def events(content):
            for event in decode(content):
                if (
                    event["type"] == "response.output_item.done"
                    and event["item"]["type"] == "function_call"
                ):
                    self.mark("complete_tool_decoded")
                yield event

        initialize(self, *args, **kwargs)
        decode = chatgpt_plan._events
        monkeypatch.setattr(httpx.Response, "aiter_raw", chunks)
        monkeypatch.setattr(chatgpt_plan, "_events", events)

    monkeypatch.setattr(sample, "__init__", setup)
