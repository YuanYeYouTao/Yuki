"""Someone in a group only @s Yuki: the model reads it like any other line of the chat.

Failures listed before the change:

F1  The line lacks its sender, so whoever asked last seems to be the one calling.
F2  The line reads differently from an ordinary ``@Yuki …`` line.
F3  Something the person never said is added, such as how to answer.
F4  The next request shows the line differently, which breaks the cached prefix.
F5  The line of a second person who only @s Yuki is taken for the first one's.
F6  With a quote, the quoted words or the @ are lost.
F7  An event that carries nothing at all still reaches the model.

Each case starts from a real OneBot event; the requests are kept in
``test-results/bare-mention/requests.json``.
"""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment
from nonebot.adapters.onebot.v11.event import Reply, Sender
from tests.conftest import MemorySender, build_harness, make_settings

from yuki.adapters.onebot.normalizer import normalize_event
from yuki.llm.fake import FakeLLMProvider

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "bare-mention" / "requests.json"
BOT, ASKER, CALLER, OTHER = 9999, 1001, 1002, 1003
NAMES = {ASKER: "甲", CALLER: "乙", OTHER: "丙"}
LINE = re.compile(
    r"\[\d\d:\d\d:\d\d｜(?P<name>[^|\]]+)\|person:(?P<person>[0-9a-f-]{36})\]\n"
    r"#(?P<id>\d+)\|提及:(?P<target>[^>]+)>(?P<words>[^\n]*)"
)


def said(user: int, number: int, *parts: MessageSegment, quote: str | None = None):
    message = Message(list(parts))
    sender = Sender(user_id=user, nickname=NAMES[user], card=NAMES[user])
    event = GroupMessageEvent(
        time=int(datetime.now(UTC).timestamp()),
        self_id=BOT,
        post_type="message",
        sub_type="normal",
        user_id=user,
        message_type="group",
        message_id=number,
        message=message,
        original_message=message,
        raw_message=str(message),
        font=0,
        sender=sender,
        group_id=2001,
    )
    if quote is not None:
        event.reply = Reply(
            time=event.time,
            message_type="group",
            message_id=number - 1,
            real_id=number - 1,
            sender=Sender(user_id=ASKER, nickname=NAMES[ASKER]),
            message=Message(quote),
        )
    return normalize_event(event)


def shown(request) -> str:
    return "\n".join(str(item.content or "") for item in request.messages if item.role != "system")


async def test_a_bare_mention_is_shown_like_any_other_line(database):
    provider = FakeLLMProvider(lambda _: "NO_REPLY")
    processor = build_harness(database, make_settings(database.url), provider).processor
    at = MessageSegment.at(BOT)
    for message in (
        said(ASKER, 11, at, MessageSegment.text(" 帮我看看这个安装脚本")),
        said(CALLER, 12, at),
        said(OTHER, 13, at),
        said(CALLER, 15, at, quote="装之前要注意什么"),
    ):
        assert (await processor.handle(message, MemorySender())).reason == "chat"
    requests = [shown(item) for item in provider.requests]
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(requests, ensure_ascii=False, indent=1))
    asked, called, other, quoted = requests

    ordinary = LINE.search(asked)
    assert ordinary and ordinary["name"] == "甲"
    name = ordinary["words"].split()[0]
    assert name.startswith("@") and ordinary["words"] == f"{name} 帮我看看这个安装脚本"

    # F1, F2, F3: the same shape, its own sender, and nothing after the name.
    bare = list(LINE.finditer(called))[-1]
    assert (bare["name"], bare["words"], bare["target"]) == ("乙", name, ordinary["target"])
    assert bare["person"] != ordinary["person"]
    assert called.rstrip().endswith(bare[0])

    # F4: the next request keeps the line byte for byte. F5: the second caller is separate.
    assert bare[0] in other
    second = list(LINE.finditer(other))[-1]
    assert (second["name"], second["words"]) == ("丙", name)
    assert other.rstrip().endswith(second[0])

    # F6
    assert "装之前要注意什么" in quoted
    assert list(LINE.finditer(quoted.replace("|回复:账本外消息|", "|")))[-1]["words"] == name


async def test_an_event_that_carries_nothing_never_reaches_the_model(database):
    provider = FakeLLMProvider(lambda _: "NO_REPLY")
    processor = build_harness(database, make_settings(database.url), provider).processor
    nothing = replace(
        said(CALLER, 21, MessageSegment.at(BOT)), text="", raw_text="", mentions=(), segments=()
    )
    assert nothing.mentions_bot
    result = await processor.handle(nothing, MemorySender())
    assert result.handled and result.reason == "empty"
    assert not provider.requests
