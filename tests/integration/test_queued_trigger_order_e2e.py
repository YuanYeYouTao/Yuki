"""Public order of a message observed while an activation keeps sending (#901).

Contract: public history follows the conversation order (event ID), and a published
public prefix only grows at its end. Failure cases, written before the test:

- Q1 a Work sends a line, another member's message arrives, and the Work's next
  observation boundary publishes that message ahead of the Work's earlier line, which
  is still unpublished; every later request shows the message before the line.
- Q2 the same when an earlier boundary already read the line with nothing else to show
  (its watermark passed the line without publishing it).
- Q3 the Work's own chain gets its own line again as observed input.
- Q4 a later request shows one of Yuki's lines twice, or drops it.
- Q5 without anything observed between them, Yuki's lines change role or grouping in the
  next request (shape changes where no order needed fixing).
- Q6 a later request rewrites the published prefix instead of appending.
- Q7 a compact checkpoint changes any of the above (the production views were compacted).
- Q8 the measurement is void: the message is not between the lines by event ID, or the
  Work's boundary never showed it.

Main, Work, Social, projection and SQLite are real; model replies are scripted. The
artifact records, for each later request, the event IDs of its public history in order.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration.test_work_wake_rule_e2e import _calls
from tests.support.canonical_identity import ensure_person
from tests.support.commands_and_chat_helpers import inbound

from yuki.persistence.models import ChatEventModel

OUT = Path("test-results/queued-trigger-order")
MARKER = re.compile(r"(?m)^#(\d+)>")


def _write(name: str, report: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(report, indent=1, default=str) + "\n")


def _send(text: str, call: str):
    return _calls(("send", {"text": text}, call))


def _history(request) -> list[int]:
    """Event IDs of the public history, without the current message at the end."""
    return [int(i) for m in request.messages[:-1] for i in MARKER.findall(m.content or "")]


async def _story(database, tmp_path, monkeypatch, *, compact: bool, arrive: bool, after: int):
    """B starts, then on a wake sends a line, (a member speaks), sends more and waits."""
    from tests.integration.test_work_wake_cache_layout_e2e import Story

    s = Story(database, tmp_path, "deepseek", monkeypatch)
    queued = []

    def speak(request):
        # Another member addresses Yuki while B holds the conversation. It is not input
        # from B's requester, so B only observes it and its own Main queues for the lock.
        message = replace(
            inbound(
                "USER_mid", message_id="mid", user_id="10002", group_id="20001", mentions_bot=True
            ),
            bot_user_id="80001",
            conversation_id=s.env.context.conversation_id,
            person_id=other,
            space_id=s.env.space,
            presence_id=s.env.presence,
        )
        handle = s.harness.processor.handle(message, MemorySender())
        queued.append(asyncio.get_running_loop().create_task(handle))
        return _calls(("read_chat", {}, "peek"))

    await s.open()
    async with s.database.immediate_session() as writer:
        other = await ensure_person(writer, "10002")
    try:
        await s.turn("seed", 0, "Please record this.")
        if compact:
            await s.command("compact", 0.05, "/ai compact")
        start_b = _calls(("manage_task", {"action": "start", "goal": "PROJECT_B"}, "b-begin"))
        await s.turn("startB", 0.1, "PROJECT_B please", start_b, s.wait(1, "b-wait"))
        script = [
            _send("SEND_b0", "b-send0"),
            # Q2: this request's boundary reads b0 alone; the member speaks during it.
            speak if arrive else _calls(("read_chat", {}, "peek")),
            *(_send(f"SEND_b{i}", f"b-send{i}") for i in range(1, after + 1)),
            s.wait(2, "b1-wait"),
        ]
        assert await s.wake("B1", 1, *script) == 1
        await asyncio.gather(*queued)
        await s.turn("chat", 1.5, "USER_chat")
    finally:
        await s.close()
        async with s.database.read_session() as reader:
            events = [
                (row.id, row.direction, (row.content or "")[:12])
                for row in await reader.scalars(select(ChatEventModel).order_by(ChatEventModel.id))
            ]
        await s.database.close()
    assert len(s.labels) == len(s.raw) == len(s.sent), (s.labels, len(s.raw), len(s.sent))
    requests = []
    for label, item, raw in zip(s.labels, s.sent, s.raw, strict=True):
        request = item["request"]
        # The queued Main runs under the story label of the Work it waited for.
        if "USER_mid" in (request.messages[-1].content or ""):
            label = "mid"
        requests.append((label, request, raw))
    return events, requests


@pytest.mark.parametrize("compact", [False, True], ids=["plain", "compacted"])
async def test_message_observed_between_work_lines_keeps_event_order(
    database, tmp_path, monkeypatch, compact
):
    events, requests = await _story(
        database, tmp_path, monkeypatch, compact=compact, arrive=True, after=1
    )
    (mid,) = [i for i, d, text in events if d == "inbound" and text.startswith("USER_mid")]
    sends = [i for i, d, text in events if d == "outbound" and text.startswith("SEND_b")]
    later = {f"{label}#{n}": _history(r) for n, (label, r, _) in enumerate(requests)}
    later = {key: ids for key, ids in later.items() if key.startswith(("mid#", "chat#"))}
    work = [raw for label, _, raw in requests if label == "B1"]
    report = {"events": events, "history": later, "labels": [r[0] for r in requests]}
    _write(f"observed-between-{'compacted' if compact else 'plain'}", report)

    # Q8: the member's message sits between B's lines and B's boundary showed it.
    assert sends[0] < mid < sends[1], report
    assert any(f"#{mid}>".encode() in raw for raw in work), report
    # Q3: B's chain never gets its own line back as observed input.
    assert not any(f"#{sends[0]}>".encode() in raw for raw in work), report
    for key, ids in later.items():
        assert ids == sorted(ids), (key, report)  # Q1 Q2 Q7
        assert all(ids.count(i) == 1 for i in [*sends, mid]), (key, report)  # Q4
    (queued,) = [ids for key, ids in later.items() if key.startswith("mid#")]
    (chat,) = [ids for key, ids in later.items() if key.startswith("chat#")]
    assert chat[: len(queued)] == queued, report  # Q6
    (request,) = [r for label, r, _ in requests if label == "chat"]
    roles = {int(i): m.role for m in request.messages[:-1] for i in MARKER.findall(m.content or "")}
    assert [roles[i] for i in sends] == ["assistant"] * len(sends), (roles, report)  # Q5


async def test_work_lines_with_nothing_between_keep_their_shape(database, tmp_path, monkeypatch):
    """Q5 control: no observed message, so the next Main renders B's lines as before."""
    events, requests = await _story(
        database, tmp_path, monkeypatch, compact=False, arrive=False, after=1
    )
    sends = [i for i, d, text in events if d == "outbound" and text.startswith("SEND_b")]
    (chat,) = [r for label, r, _ in requests if label == "chat"]
    carrying = [
        (m.role, [int(i) for i in MARKER.findall(m.content or "")])
        for m in chat.messages[:-1]
        if set(sends) & {int(i) for i in MARKER.findall(m.content or "")}
    ]
    report = {"events": events, "carrying": carrying}
    _write("nothing-between", report)
    assert carrying == [("assistant", sends)], report
