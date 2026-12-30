"""Public history order of several sends in one activation.

Contract: public history follows the conversation order (event ID and time), and a
published public prefix only grows at its end. Failure cases, written before the test:

- P1 chat turn: Yuki sends one line per round; the next request shows them out of order.
- P2 one model response carries several send calls; same symptom.
- P3 Work activation (start round and resumed rounds) sends several lines; same symptom.
- P4 a send is duplicated or missing, or shown both on the Work chain and in public history.
- P5 cold reopen or projection rebuild orders them differently from incremental projection.
- P6 a later request rewrites an already published public prefix instead of appending.
- P7 delivery receipts, failed sends or retries change the order.
- P8 the measurement is void: no real outbound events, or non-contiguous IDs misread.
- P9 a trigger waits behind a Work that keeps sending. The delayed Main or the next
  chat moves a later line ahead of the trigger or an earlier line.

Main, Social, projection and SQLite are real; model replies are scripted. The artifact
records, for each later request, the event IDs of the visible public messages in order.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from sqlalchemy import select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import chained
from tests.integration.test_work_wake_rule_e2e import _calls
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env

from yuki.domain.messages import ChatResponse
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel

OUT = Path("test-results/public-send-order")


def _ids(request, marker: str) -> list[tuple[int, str]]:
    """Visible public messages carrying a marker, as (event id, marker) in request order."""
    out = []
    for message in request.messages:
        for identity, text in re.findall(r"(?m)^#(\d+)>(\S+)", message.content or ""):
            if text.startswith(marker):
                out.append((int(identity), text))
    return out


async def _run(database, tmp_path, scripts: dict[str, list], turns: list[str]):
    env = await social_env(database, tmp_path)
    label = {"now": None}

    def respond(request):
        queue = scripts.get(label["now"]) or []
        if not queue:
            return ChatResponse("NO_REPLY", 0)
        return queue.pop(0)

    provider = FakeLLMProvider(respond)
    settings = make_settings(database.url, enabled_groups_csv="20001", runtime_work_enabled=True)
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    seen = []
    for turn in turns:
        label["now"] = turn
        before = len(provider.requests)
        await harness.processor.handle(chained(env, f"USER_{turn}", turn), MemorySender())
        seen.append((turn, provider.requests[before:]))
    async with database.read_session() as reader:
        events = [
            (row.id, row.direction, (row.content or "")[:12], row.occurred_at.isoformat())
            for row in await reader.scalars(select(ChatEventModel).order_by(ChatEventModel.id))
        ]
    return seen, events


def _write(name: str, report: dict) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(report, indent=1, default=str) + "\n")


def _send(text: str, call: str):
    return _calls(("send", {"text": text}, call))


async def test_sends_in_separate_rounds_keep_event_order(database, tmp_path):
    scripts = {
        "t1": [_send("SEND_a", "c1"), _send("SEND_b", "c2"), _send("SEND_c", "c3")],
        "t2": [],
        "t3": [],
    }
    seen, events = await _run(database, tmp_path, scripts, ["t1", "t2", "t3"])
    shown = {turn: [_ids(r, "SEND_") for r in requests] for turn, requests in seen}
    report = {"events": events, "shown": shown}
    _write("separate-rounds", report)
    t2 = shown["t2"][0]
    t3 = shown["t3"][0]
    assert [i for i, _ in t2] == sorted(i for i, _ in t2), report  # P1
    assert t3[: len(t2)] == t2, report  # P6


async def test_sends_in_one_response_keep_event_order(database, tmp_path):
    batch = _calls(*(("send", {"text": f"SEND_{x}"}, f"c{x}") for x in "abc"))
    scripts = {"t1": [batch], "t2": []}
    seen, events = await _run(database, tmp_path, scripts, ["t1", "t2"])
    shown = {turn: [_ids(r, "SEND_") for r in requests] for turn, requests in seen}
    report = {"events": events, "shown": shown}
    _write("one-response", report)
    t2 = shown["t2"][0]
    assert [i for i, _ in t2] == sorted(i for i, _ in t2), report  # P2


async def test_sends_in_a_work_start_keep_event_order(database, tmp_path):
    start = _calls(("manage_task", {"action": "start", "goal": "PROJECT_X track"}, "begin"))
    wait = _calls(("wait", {"for": [{"seconds": 3600}]}, "w"))
    scripts = {
        "t1": [start, _send("SEND_a", "c1"), _send("SEND_b", "c2"), _send("SEND_c", "c3"), wait],
        "t2": [],
        "t3": [],
    }
    seen, events = await _run(database, tmp_path, scripts, ["t1", "t2", "t3"])
    shown = {turn: [_ids(r, "SEND_") for r in requests] for turn, requests in seen}
    report = {"events": events, "shown": shown}
    _write("work-start", report)
    t2 = shown["t2"][0]
    t3 = shown["t3"][0]
    assert {i for i, _ in t2} == {i for i, (_, d, *_) in enumerate(events, 1) if d == "outbound"}
    assert [i for i, _ in t2] == sorted(i for i, _ in t2), report  # P3
    assert t3[: len(t2)] == t2, report  # P6


async def test_sends_seen_by_another_work_wake_keep_event_order(database, tmp_path, monkeypatch):
    """P3/P6 through the scheduler: B sends three messages, then A wakes, then a chat turn."""
    from tests.integration.test_work_wake_cache_layout_e2e import Story

    s = Story(database, tmp_path, "deepseek", monkeypatch)
    await s.open()
    try:
        await s.turn("seed", 0, "Please record this.")
        start_a = _calls(("manage_task", {"action": "start", "goal": "PROJECT_A"}, "a-begin"))
        await s.turn("startA", 0.1, "PROJECT_A please", start_a, s.wait(1, "a-wait"))
        start_b = _calls(("manage_task", {"action": "start", "goal": "PROJECT_B"}, "b-begin"))
        sends = [_send(f"SEND_b{i}", f"b-send{i}") for i in range(3)]
        await s.turn("startB", 0.2, "PROJECT_B please", start_b, *sends, s.wait(2, "b-wait"))
        assert await s.wake("A1", 1, s.wait(3, "a1-wait")) == 1
        wake_sends = [_send(f"SEND_w{i}", f"w-send{i}") for i in range(3)]
        assert await s.wake("B1", 2, *wake_sends, s.wait(4, "b1-wait")) == 1
        assert await s.wake("A2", 3, s.wait(5, "a2-wait")) == 1
        await s.turn("chat", 3.5, "USER_chat")
    finally:
        await s.close()
        async with s.database.read_session() as reader:
            events = [
                (row.id, row.direction, (row.content or "")[:12], row.occurred_at.isoformat())
                for row in await reader.scalars(select(ChatEventModel).order_by(ChatEventModel.id))
            ]
        await s.database.close()
    shown = {
        f"{label}#{i}": _ids(item["request"], "SEND_")
        for i, (label, item) in enumerate(zip(s.labels, s.sent, strict=True))
        if label in {"A1", "A2", "chat"}
    }
    report = {"events": events, "shown": shown, "labels": s.labels}
    _write("work-wake", report)
    for key, ids in shown.items():
        assert [i for i, _ in ids] == sorted(i for i, _ in ids), (key, report)  # P3


async def test_sends_after_public_compaction_keep_event_order(database, tmp_path, monkeypatch):
    """P1/P3/P6 once the conversation has a compact checkpoint (the trace shape)."""
    from tests.integration.test_work_wake_cache_layout_e2e import Story

    s = Story(database, tmp_path, "deepseek", monkeypatch)
    await s.open()
    try:
        await s.turn("seed", 0, "Please record this.")
        await s.command("compact", 0.05, "/ai compact")
        start_a = _calls(("manage_task", {"action": "start", "goal": "PROJECT_A"}, "a-begin"))
        await s.turn("startA", 0.1, "PROJECT_A please", start_a, s.wait(1, "a-wait"))
        start_b = _calls(("manage_task", {"action": "start", "goal": "PROJECT_B"}, "b-begin"))
        sends = [_send(f"SEND_b{i}", f"b-send{i}") for i in range(4)]
        await s.turn("startB", 0.2, "PROJECT_B please", start_b, *sends, s.wait(2, "b-wait"))
        assert await s.wake("A1", 1, s.wait(3, "a1-wait")) == 1
        chat_sends = [_send(f"SEND_c{i}", f"c{i}") for i in range(3)]
        await s.turn("chat", 1.5, "USER_chat", *chat_sends)
        await s.turn("chat2", 1.6, "USER_chat2")
        await s.reopen()
        await s.turn("chat3", 1.7, "USER_chat3")
    finally:
        await s.close()
        async with s.database.read_session() as reader:
            events = [
                (row.id, row.direction, (row.content or "")[:12], row.occurred_at.isoformat())
                for row in await reader.scalars(select(ChatEventModel).order_by(ChatEventModel.id))
            ]
        await s.database.close()
    shown = {
        f"{label}#{i}": _ids(item["request"], "SEND_")
        for i, (label, item) in enumerate(zip(s.labels, s.sent, strict=True))
        if label in {"A1", "chat", "chat2", "chat3"}
    }
    rendered = [
        [m.role, (m.content or "").replace("\n", " | ")[:160]]
        for m in s.sent[s.labels.index("chat2")]["request"].messages
        if "SEND_" in (m.content or "")
    ]
    report = {"events": events, "shown": shown, "labels": s.labels, "rendered": rendered}
    _write("after-compaction", report)
    bad = {k: v for k, v in shown.items() if [i for i, _ in v] != sorted(i for i, _ in v)}
    assert not bad, (bad, report)


async def test_trigger_queued_behind_work_sends_keeps_event_order(database, tmp_path, monkeypatch):
    """P9: a user line arrives mid Work; its queued Main renders Yuki's lines around it."""
    from tests.integration.test_queued_trigger_order_e2e import _history, _story

    events, requests = await _story(
        database, tmp_path, monkeypatch, compact=True, arrive=True, after=2
    )
    seen = [(label, r) for label, r, _ in requests if label in {"mid", "chat"}]
    public = [_history(r) for _, r in seen]
    shown = [_ids(r, "SEND_b") for _, r in seen]
    report = {"events": events, "labels": [k for k, _ in seen], "public": public, "shown": shown}
    _write("queued-trigger", report)

    (mid,) = [i for i, d, text in events if d == "inbound" and text == "USER_mid"]
    sends = [(i, text) for i, d, text in events if d == "outbound" and text.startswith("SEND_b")]
    assert [text for _, text in sends] == ["SEND_b0", "SEND_b1", "SEND_b2"], report
    assert sends[0][0] < mid < sends[1][0], report  # P8
    assert report["labels"] == ["mid", "chat"], report
    assert shown == [sends, sends], report  # P4/P9
    waited, later = public
    assert waited == sorted(waited) and waited.count(mid) == 1, report
    assert later[: len(waited)] == waited, report  # P6
