"""Yuki's own sent messages reach later requests as labelled user-side chat events.

Failure cases written before the implementation (see
docs/architecture/Yuki-出站消息统一投影任务书-2026-12-02.md §5):

* the next request shows Yuki's sent line as an assistant/model message, so in context
  Yuki "replies" with plain text instead of ``send``;
* the line loses its envelope (event number, ``presence:`` author) when its role changes;
* a real adapter refuses or reorders the all-user history (Chat Completions, Responses,
  Claude Messages, Gemini);
* the Responses explicit cache breakpoint stays on an earlier user message instead of
  the last public history line;
* the persisted public window or selected representation still freezes an assistant line.

Each dialect writes the actual turn-2 wire roles to
``test-results/outbound-projection/<label>/<protocol>.json`` (label from
``OUTBOUND_PROJECTION_LABEL``), so a run on the base revision and on this change can be
compared.
"""

import json
import os
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from tests.integration.test_current_material_main_contract import _catalog, _deployment, _profile
from tests.support.provider_wire import DIALECTS, answer
from tests.unit.test_ordinary_input_handoff import _tool

from yuki.conversation.observation_models import ContextSelectionModel
from yuki.conversation.projection_models import PromptProjectionChunkModel
from yuki.domain.messages import ChatResponse
from yuki.model_runtime.models import ModelCapability, ModelProtocol
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.persistence.models import ChatEventModel

REPLY = "OUTBOUND_UNIFORM_REPLY_LINE"
NEXT = "OUTBOUND_UNIFORM_NEXT_TURN"


def _items(body, protocol):
    """(role, text, item) for every conversational item, read from the captured bytes."""
    if protocol == "gemini":
        return [
            (item["role"], "".join(part.get("text", "") for part in item["parts"]), item)
            for item in body["contents"]
        ]
    key = "input" if protocol == "responses" else "messages"
    result = []
    for item in body[key]:
        content = item.get("content", "")
        text = (
            content
            if isinstance(content, str)
            else "".join(block.get("text", "") for block in content if isinstance(block, dict))
        )
        result.append((item.get("role", item.get("type")), text, item))
    return result


def _write(protocol, value):
    root = Path(__file__).resolve().parents[2]
    label = os.environ.get("OUTBOUND_PROJECTION_LABEL", "current")
    directory = root / "test-results" / "outbound-projection" / label
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{protocol}.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize(("vendor", "protocol"), DIALECTS)
async def test_own_sent_line_reaches_next_request_as_labelled_user_event(
    database, tmp_path, vendor, protocol
):
    captured = []
    responses = iter(
        [
            _tool("send", {"text": REPLY}, "first-send"),
            ChatResponse("", 0),
            ChatResponse("NO_REPLY", 0),
        ]
    )

    async def transport(request):
        captured.append(json.loads(request.content))
        return httpx.Response(200, json=answer(next(responses), protocol, len(captured)))

    async with httpx.AsyncClient(
        base_url="https://outbound-wire.invalid/v1/", transport=httpx.MockTransport(transport)
    ) as client:
        profile = _profile().model_copy(
            update={
                "provider": vendor,
                "protocol": ModelProtocol(protocol),
                "model": "synthetic",
                "base_url": "https://outbound-wire.invalid/v1/",
                "capabilities": _profile().capabilities
                | (
                    {ModelCapability.PROMPT_CACHE_BREAKPOINTS} if protocol == "responses" else set()
                ),
            }
        )
        adapter = create_model_provider(profile, "synthetic", client=client)
        app, _, message, sender = await _deployment(database, tmp_path, adapter)
        app.models.apply_catalog(
            _catalog(profile), ModelClientPool(injected_profiles={"main": adapter})
        )
        first = await app.processor.handle(message, sender)
        assert first.reason == "chat" and len(captured) == 2
        second = await app.processor.handle(
            replace(
                message,
                ingress_key="outbound-uniform-next",
                native_message_id="outbound-uniform-next",
                text=NEXT,
            ),
            sender,
        )
        assert second.reason == "chat" and len(captured) == 3

    async with database.read_session() as reader:
        sent = (
            await reader.scalars(
                select(ChatEventModel).where(
                    ChatEventModel.direction == "outbound", ChatEventModel.content == REPLY
                )
            )
        ).one()
        chunks = list(await reader.scalars(select(PromptProjectionChunkModel.payload_json)))
        selections = list(await reader.scalars(select(ContextSelectionModel.payload_json)))

    items = _items(captured[2], protocol)
    roles = [role for role, _, _ in items]
    _write(
        protocol,
        {
            "roles": roles,
            "own_line_roles": [role for role, text, _ in items if REPLY in text],
        },
    )
    # No history line poses as Yuki's own plain-text answer.
    assert not {"assistant", "model"} & set(roles)
    own = [(role, text, item) for role, text, item in items if REPLY in text]
    assert len(own) == 1
    role, text, _ = own[0]
    assert role == "user"
    assert f"presence:{sent.author_presence_id}" in text
    assert f"#{sent.id}>{REPLY}" in text
    if protocol == "responses":
        marked = [
            index
            for index, (_, _, value) in enumerate(items)
            if isinstance(value.get("content"), list)
            and any("prompt_cache_breakpoint" in block for block in value["content"])
            and value.get("role") != "developer"
        ]
        # The breakpoint covers the whole public history, ending at Yuki's line.
        assert marked == [items.index(own[0])]
    persisted = [
        entry["message"]["role"] for payload in chunks for entry in json.loads(payload)
    ] + [json.loads(payload)["message"]["role"] for payload in selections]
    assert persisted and set(persisted) == {"user"}
