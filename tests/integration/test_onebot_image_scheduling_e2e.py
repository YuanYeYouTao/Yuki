"""QQ transport through each actual sender. See speed-media-study for the failure matrix."""

import asyncio
import base64
import json
from pathlib import Path

import pytest

from yuki.adapters.onebot.sender import OneBotRouteSender, OneBotSender, OneBotSendError
from yuki.adapters.onebot.social import OneBotSocialOperations
from yuki.domain.messages import AttachmentKind, OutboundMedia, OutboundMessage
from yuki.gateway.social import TransportMedia, TransportMessage, TransportTarget

ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results/speed"
IMAGE = bytes(range(256)) * 16384 + b"!"
TARGET = TransportTarget("space", "2001")


def save(kind, facts):
    ARTIFACTS.mkdir(exist_ok=True, parents=True)
    (ARTIFACTS / f"media-{kind}.json").write_text(json.dumps(facts, indent=2))


class Bot:
    def __init__(self):
        self.calls = []

    async def call_api(self, action, **params):
        assert action == "send_group_msg" and params["group_id"] == 2001
        self.calls.append(params["message"])
        return {"message_id": 912}

    async def send(self, event, message):
        assert event is TARGET
        self.calls.append([{"type": s.type, "data": s.data} for s in message])
        return {"message_id": 912}


async def send(kind, bot):
    if kind == "social":
        result = await OneBotSocialOperations().send(
            bot,
            TARGET,
            TransportMessage(
                "text",
                reply_reference="13",
                media=TransportMedia("image", IMAGE, "item.png", "image/png", emoji=True),
            ),
        )
        return result.reference
    sender = (
        OneBotRouteSender(bot, group=True, target_id="2001")
        if kind == "route"
        else OneBotSender(bot, TARGET)
    )
    result = await sender.send(
        OutboundMessage(
            "text",
            "13",
            (
                OutboundMedia(AttachmentKind.IMAGE, IMAGE, emoji_id="face"),
                OutboundMedia(AttachmentKind.IMAGE, b"other"),
            ),
        )
    )
    return result.platform_message_id


@pytest.mark.parametrize("kind", ["social", "route", "ingress"])
async def test_large_image_yields_before_dispatch(kind, monkeypatch):
    bot = Bot()
    task = asyncio.create_task(send(kind, bot))
    await asyncio.sleep(0)
    before = len(bot.calls)
    receipt = await task
    assert receipt == "912" and len(bot.calls) == 1
    reply, text, *images = bot.calls[0]
    assert reply["type"] == "reply" and str(reply["data"]["id"]) == "13"
    assert text == {"type": "text", "data": {"text": "text"}}
    expected = [IMAGE] if kind == "social" else [IMAGE, b"other"]
    for image, data in zip(images, expected, strict=True):
        assert image["type"] == "image"
        wire = image["data"]["file"]
        assert wire.startswith("base64://")
        assert base64.b64decode(wire.removeprefix("base64://"), validate=True) == data
    assert images[0]["data"].get("sub_type") == (None if kind == "route" else 1)
    bot.calls.clear()
    task = asyncio.create_task(send(kind, bot))
    await asyncio.sleep(0)
    cancelled = task.cancel()
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await task
    facts = dict(bytes=len(IMAGE), early=before, receipt=receipt, after_cancel=len(bot.calls))
    save(kind, facts)
    assert before == 0 and cancelled and not bot.calls

    def fail(_):
        raise ValueError("encoding failed")

    monkeypatch.setattr(base64, "b64encode", fail)
    with pytest.raises(OneBotSendError if kind == "ingress" else ValueError):
        await send(kind, bot)
    assert not bot.calls
    await OneBotSocialOperations().send(bot, TARGET, TransportMessage("plain"))
    assert bot.calls == [[{"type": "text", "data": {"text": "plain"}}]]
