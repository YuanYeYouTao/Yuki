"""#922 — a Work without a business goal is listed by the message behind it.

The host admits a Work for a plain request before its first business call, so
its goal stays empty. The App and get_tasks used to show an unnamed row; in
production several of them stood side by side with nothing to tell them apart.

Failure cases, written before the change (2026-12-22):

* T1 The App list or detail still shows an empty title.
* T2 The title is stored as the goal. A plain final then keeps the Work open
     and buys another round.
* T3 A root taken over from an interjection shows the first request, not the
     message it was opened for.
* T4 get_tasks in a group shows the text of a private message.
* T5 A named goal is replaced, or a client cannot tell a title from a goal.
* T6 The message is gone. The list fails or invents a title.
* T7 A long message floods the list.
* T8 The next round learns only that some Work waits, not which request it is
     on, and does that request again. Replayed with the production model on
     2026-12-22, a remark sent during an installation started it a second time.

Real processor, personal API, SQLite; the model is scripted.
Artifact: ``test-results/work-unnamed-title-922.json``.
Run: ``uv run pytest -q tests/integration/test_work_unnamed_title_e2e.py``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_foreground_e2e import _drain
from tests.support.client_identity import client_identity_service

from yuki.client_api.works import ClientWorks
from yuki.persistence.models import ChatEventModel
from yuki.runtime.foreground import repair_foreground
from yuki.runtime.other_works import HEADING
from yuki.runtime.work_queries import request_texts
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work

REQUEST = "把上周的会议纪要整理一下 " + "并按部门分开，" * 60
EVIDENCE: dict[str, object] = {}


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    yield
    path = Path(__file__).resolve().parents[2] / "test-results" / "work-unnamed-title-922.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(EVIDENCE, ensure_ascii=False, sort_keys=True, indent=2) + "\n")


async def test_unnamed_works_carry_their_request(database, tmp_path):
    """T1-T7 on one ledger: two private requests, one named task, one group reader."""
    listed: dict[str, dict] = {}
    private = {"A": REQUEST, "B": "再看一下预算表"}

    begun: dict[int, dict] = {}

    def respond(request):
        n = len(provider.entered)
        if n in {3, 8}:
            begun[n] = scene._runtime_context(request)
        if n == 1:
            return scene._call("read_chat", {"limit": 1}, "look")
        if n == 2:
            return scene._call("wait", {"for": [{"seconds": 3600}]}, "park")
        if n == 3:
            return scene._call("manage_task", {"action": "start", "goal": "核对预算"}, "name")
        if n == 4:
            return scene._call("wait", {"for": [{"seconds": 3600}]}, "park")
        if n == 5:
            return scene._call("read_chat", {"limit": 1}, "look")
        if n in {6, 8}:
            return scene._call("get_tasks", {"status": "all"}, f"list-{n}")
        if n in {7, 9}:
            listed["private" if n == 7 else "group"] = scene._tool_results(request)[f"list-{n - 1}"]
            return "done"
        raise AssertionError("an extra round was paid")

    provider = scene.ScriptedProvider(respond)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)

    async def send(text, key, inbound=scene._private):
        return await harness.processor.handle(inbound(env, text, key), MemorySender())

    await send(private["A"], "A")
    await send(private["B"], "B")
    events = {key: await scene._event_id(database, key) for key in private}
    rows = {r["goal"]: r for r in await scene._rows(database, work)}
    assert set(rows) == {"", "核对预算"}
    unnamed = rows[""]
    assert json.loads(unnamed["source_json"])["trigger_event_id"] == events["A"]

    identity = client_identity_service(database, env.router)
    ticket = await identity.issue_for_operator(env.person, str(uuid4()), str(uuid4()))
    device = await identity.pair(ticket["code"], "test")
    principal = await identity.authenticate(device["token"])
    api = ClientWorks(identity, {}, external_agents=None)

    async def app():
        page = await api.list(principal, "active", "all", None, 20)
        return {item["work_id"]: item for item in page["works"]}

    shown = await app()
    detail = await api.get(principal, unnamed["id"])
    # T1, T7: the list carries an excerpt, the detail the whole message.
    assert shown[unnamed["id"]]["goal"] == REQUEST[:240] and detail["goal"] == REQUEST
    assert shown[unnamed["id"]]["goal_source"] == detail["goal_source"] == "request"
    # T5: a real goal is untouched.
    named = shown[rows["核对预算"]["id"]]
    assert named["goal"] == "核对预算" and named["goal_source"] == "goal"

    # T2: the third request reads the directory and ends in its first final.
    await send("现在有哪些任务", "C")
    third = next(
        r
        for r in await scene._rows(database, work)
        if json.loads(r["source_json"])["trigger_event_id"] not in events.values()
    )
    assert third["goal"] == "" and third["state"] == "completed"
    assert len(provider.entered) == 7
    items = {item["id"]: item for item in listed["private"]["tasks"]}
    assert items[unnamed["id"]]["goal"] == ""
    assert items[unnamed["id"]]["request"] == REQUEST[:160]
    assert "request" not in items[named["work_id"]]

    # T4: the same person asks in a group. The private words stay private.
    await send("大家的任务进度怎么样", "G", scene._group)
    items = {item["id"]: item for item in listed["group"]["tasks"]}
    assert unnamed["id"] in items and "request" not in items[unnamed["id"]]

    # T8: a new round is told what the waiting Work is on, only in its own scope.
    [waiting] = begun[3][HEADING]
    assert waiting.startswith(unnamed["id"]) and f"原消息：“{REQUEST[:160]}…”" in waiting
    assert begun[3]["recent_execution"]["request"] == REQUEST[:160]
    assert REQUEST[:20] not in json.dumps(begun[8], ensure_ascii=False)

    # T6: the message left the ledger.
    async with database.immediate_session() as writer:
        await writer.execute(
            update(ChatEventModel)
            .where(ChatEventModel.id == events["A"])
            .values(suppression_status="duplicate")
        )
    gone = (await app())[unnamed["id"]]
    assert gone["goal"] == "" and gone["goal_source"] is None
    async with database.read_session() as reader:
        assert await reader.scalar(select(work.c.goal).where(work.c.id == unnamed["id"])) == ""
    EVIDENCE["unnamed"] = {
        "app_list": shown[unnamed["id"]]["goal"],
        "app_detail_characters": len(detail["goal"]),
        "get_tasks_private": REQUEST[:160],
        "get_tasks_group": None,
        "next_round_other_work": waiting.split("｜", 1)[1],
        "after_message_left": gone["goal"],
        "paid_requests": len(provider.entered),
    }


async def test_takeover_shows_the_message_it_was_opened_for(database, tmp_path):
    """T3. The original handler ended before it read the interjection."""

    def respond(request):
        n = len(provider.entered)
        if n == 1:
            return scene._call("read_chat", {"limit": 1}, "look")
        if n == 2:
            return scene._call("manage_task", {"action": "finish"}, "finish")
        return "好的。"

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)

    async def send(text, key):
        return await harness.processor.handle(scene._private(env, text, key), MemorySender())

    running = asyncio.create_task(send("先整理纪要", "A"))
    try:
        await provider.wait(2)
        assert (await send("另外查一下天气", "B")).reason == "work_input_queued"
    finally:
        provider.release[2].set()
        await asyncio.wait_for(running, 10)
    await repair_foreground(WorkRepository(database))
    await _drain(database, harness, env.router)
    rows = await scene._rows(database, work)
    assert len(rows) == 2 and not any(row["goal"] for row in rows)
    async with database.read_session() as reader:
        titles = await request_texts(reader, [row["id"] for row in rows])
    assert sorted(titles.values()) == ["先整理纪要", "另外查一下天气"]
    EVIDENCE["takeover"] = sorted(titles.values())
