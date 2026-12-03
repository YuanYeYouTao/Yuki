"""Yuki's own sent messages reach later requests as assistant/model lines.

#749 made them user-side events. On Gemini adjacent user Contents merge, so the whole
public history became one user Content, and Gemini's implicit cache only carries a
prefix across turns up to a model Content: every turn's first request paid for the full
history again (production 2026-12-03, closed experiment in
docs/architecture/Yuki-出站消息统一投影任务书-2026-12-02.md §9).

Failure cases written before the revert:

* the next request shows Yuki's sent line on the user side, so on Gemini the public
  history has no model Content and no cross-turn cache boundary;
* the line loses its envelope (event number, ``presence:`` author);
* a real adapter refuses or reorders the history (Chat Completions, Responses, Claude
  Messages, Gemini);
* the persisted public window or selected representation freezes the line on the user
  side.

Each dialect writes the actual turn-2 wire roles to
``test-results/outbound-projection/<label>/<protocol>.json`` (label from
``OUTBOUND_PROJECTION_LABEL``).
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
async def test_own_sent_line_reaches_next_request_as_model_line(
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
    own = [(role, text, item) for role, text, item in items if REPLY in text]
    assert len(own) == 1
    role, text, _ = own[0]
    assert role == ("model" if protocol == "gemini" else "assistant")
    assert f"presence:{sent.author_presence_id}" in text
    assert f"#{sent.id}>{REPLY}" in text
    # The model line sits in the public history, before the current trigger.
    assert items.index(own[0]) < next(
        index for index, (_, value, _) in enumerate(items) if NEXT in value
    )
    persisted = {
        entry["message"]["role"]
        for payload in chunks
        for entry in json.loads(payload)
        if REPLY in entry["message"]["content"]
    } | {
        json.loads(payload)["message"]["role"]
        for payload in selections
        if REPLY in json.loads(payload)["message"]["content"]
    }
    assert persisted == {"assistant"}
