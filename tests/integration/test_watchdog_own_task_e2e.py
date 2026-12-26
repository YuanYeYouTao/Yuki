"""E2E: the person who started a task hears that a runtime error stopped it.

Production fact (Work 8b51b40e): a person's task stopped with
``work_response_not_persisted`` while they had been told it was running. They found out
48 minutes later; only the owner was told by the watchdog.

Failure cases written before the implementation:

P1  the person is not told, or the owner's own notice changes or disappears;
P2  the person is shown another person's task, any other issue, an internal ID, a
    revision, an error code or management advice;
P3  someone is told about a task no person started (SELF, plugin background, an autonomous
    group reply) or one the model ended by itself;
P4  a superuser is told twice about their own task;
P5  one failure is told twice (later ticks, a restart), or two failures inside the minimum
    interval open two turns;
P6  failures the owner already heard about before this release reach people afterwards;
P7  a task that already goes on (or was given up) is still announced as stopped;
P8  a group task's notice does not say that "continue" belongs in that group (a private
    chat cannot resume it), or a task that cannot go on is called continuable;
P9  without a set private route a model request is made, or another way is tried;
P10 the notice turn runs anything but ``send``: it acts as Yuki herself, and her reads are
    not limited to what this person may see;
P11 a person disabled before the turn starts is still told;
P12 "继续" after the notice does not continue the original task.

Real private and group turns of two people, the real Main, Work admission,
``recover_failure``, scheduler, Social and proactive route; only model replies are scripted
and time is moved. No paid call. Artifact: ``test-results/watchdog-own-task-e2e.json`` with
internal IDs replaced by labels, written even when an assertion fails.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, func, update
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as chat_scene
from tests.integration.test_watchdog_capacity_incident_e2e import (
    CHECK,
    MIN_INTERVAL,
    _call,
    _runtime_context,
    _tool_results,
)
from tests.integration.test_watchdog_failed_work_e2e import FailScene
from tests.support.canonical_identity import ensure_person

from yuki.conversation.canonical_db_models import PersonActiveRouteModel
from yuki.domain.messages import SenderIdentity
from yuki.identity.db_models import CanonicalPersonModel
from yuki.runtime.proactive_schema import proactive_turns, watchdog_issues
from yuki.runtime.work_schema_v1 import work

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "watchdog-own-task-e2e.json"
RESULTS: dict[str, Any] = {}
OWN = "own_"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {"suite": "tests/integration/test_watchdog_own_task_e2e.py", **RESULTS},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


class People(FailScene):
    """The owner (10001) and one ordinary person (10002) with their own private chat."""

    async def build(self) -> People:
        self.speaker = "10001"
        self.own_requests: list[Any] = []
        self.own_mode = "send"
        await super().build()
        async with self.database.immediate_session() as writer:
            self.other = await ensure_person(writer, "10002")
        self.label(self.other, "person")
        async with self.speaking():
            await self.turn("在吗", "hello-other", ["在"])
        assert await self.env.router.cas_takeover_person(self.other) == "taken"
        return self

    def speaking(self):
        scene = self

        class Speaker:
            async def __aenter__(self):
                scene.speaker = "10002"

            async def __aexit__(self, *_):
                scene.speaker = "10001"

        return Speaker()

    def _as(self, message):
        if self.speaker == "10001":
            return message
        return replace(
            message,
            sender=SenderIdentity("10002", nickname="Other"),
            person_id=getattr(self, "other", None),
        )

    def message(self, text: str, key: str):
        return self._as(super().message(text, key))

    async def group_work(self, text: str, key: str, script: list[Any]) -> str:
        before = await self.work_ids()
        self.script = list(script)
        await self.harness.processor.handle(
            self._as(chat_scene._group(self.env, text, key)), MemorySender()
        )
        assert self.script == [], self.script
        (created,) = (await self.work_ids()) - before
        return created

    def respond(self, request):
        context = _runtime_context(request)
        if context is None or "stopped_tasks" not in context:
            return super().respond(request)
        self.own_requests.append(request)
        if _tool_results(request):
            return "说完了"
        if self.own_mode == "read":
            return chat_scene.ChatResponse(
                "",
                0,
                tool_calls=tuple(
                    call
                    for response in (
                        _call("search_memory", {"query": "资料"}, "r1"),
                        _call("read_chat", {"limit": 5}, "r2"),
                        _call("set_short_note", {"slot": 1, "text": "x"}, "r3"),
                        _call("send", {"text": "有件事停了"}, "r4"),
                    )
                    for call in response.tool_calls
                ),
            )
        said = "；".join(task["task"] for task in context["stopped_tasks"])
        return _call("send", {"text": f"停了：{said}"}, "own-notice")

    def sent_to(self, account: str) -> list[str]:
        return [
            "".join(part["data"]["text"] for part in params["message"] if part["type"] == "text")
            for action, params in self.env.bot.calls
            if action == "send_private_msg" and str(params["user_id"]) == account
        ]

    async def own_rows(self) -> list[dict[str, Any]]:
        return await self.rows(watchdog_issues, watchdog_issues.c.issue_key.startswith(OWN))

    async def person_turns(self) -> list[dict[str, Any]]:
        return await self.rows(proactive_turns, proactive_turns.c.person_id == self.other)

    def told(self) -> list[dict[str, Any]]:
        """The material of each notice turn of the ordinary person."""
        return [
            _runtime_context(request)["stopped_tasks"]
            for request in self.own_requests
            if not _tool_results(request)
        ]


async def _scene(database, tmp_path) -> People:
    return await People(database, tmp_path).build()


def _broken() -> httpx.RemoteProtocolError:
    return httpx.RemoteProtocolError("SECRET-CMD peer closed connection without response")


async def _failed(scene: People, name: str, *, goal: str | None = None) -> str:
    """One private task of the current speaker, stopped by a connection error."""
    first = (
        _call("manage_task", {"action": "start", "goal": goal}, name)
        if goal
        else _call("read_chat", {"limit": 1}, name)
    )
    identity = await scene.new_work(f"帮我整理{name}", name, [first, _broken()])
    row = await scene.work(identity)
    assert (row["state"], row["reason"]) == ("failed", "RemoteProtocolError")
    return scene.label(identity, name)


async def test_the_person_and_the_owner_are_each_told_once(database, tmp_path):
    """P1, P2, P5."""
    scene = await _scene(database, tmp_path)
    before = len(scene.sent_to("10001"))
    async with scene.speaking():
        first = await _failed(scene, "资料甲", goal="把资料甲整理成一页")
    mine = await _failed(scene, "机主的事", goal="机主自己的任务")
    outcomes = await scene.tick()
    owner_issues = [
        sorted(
            scene.labels[issue["facts"]["work_id"]]
            for issue in _runtime_context(r)["watchdog"]["issues"]
        )
        for r in scene.notice_requests
        if not _tool_results(r)
    ]
    first_material = scene.told()
    # A second failure inside the minimum interval waits; ticks and a restart add nothing.
    async with scene.speaking():
        await _failed(scene, "资料乙")
    await scene.tick(CHECK)
    scene.restart()
    await scene.tick(CHECK)
    early = len(scene.told())
    await scene.tick(MIN_INTERVAL)
    await scene.tick(MIN_INTERVAL)
    context = json.dumps(
        [_runtime_context(r) for r in scene.own_requests if not _tool_results(r)],
        ensure_ascii=False,
    )
    facts = scene.norm(
        {
            "first_tick": sorted(outcomes),
            "owner_told_about": owner_issues[:1],
            "owner_messages": len(scene.sent_to("10001")) - before,
            "person_first_material": first_material,
            "person_turns_inside_the_interval": early,
            "person_materials": [[item["task"] for item in tasks] for tasks in scene.told()],
            "person_messages": scene.sent_to("10002"),
            "person_requests": len(scene.own_requests),
            "leaked": [
                word
                for word in (first, mine, "机主", "RemoteProtocolError", "revision", "peer closed")
                if word in context
            ],
            "stored_goal_text": any("整理" in row["facts_json"] for row in await scene.own_rows()),
        }
    )
    for tasks in facts["person_first_material"]:
        for item in tasks:
            assert item.pop("stopped_at")
    RESULTS["each_told_once"] = facts
    assert facts == {
        "first_tick": ["finished", "finished"],
        "owner_told_about": [sorted(["<资料甲>", "<机主的事>"])],
        "owner_messages": 2,
        "person_first_material": [
            [{"task": "把资料甲整理成一页", "can_continue": True, "where": "这个私聊"}]
        ],
        "person_turns_inside_the_interval": 1,
        "person_materials": [["把资料甲整理成一页"], ["帮我整理资料乙"]],
        "person_messages": ["停了：把资料甲整理成一页", "停了：帮我整理资料乙"],
        "person_requests": 4,
        "leaked": [],
        "stored_goal_text": False,
    }


async def test_only_tasks_a_person_started_are_told(database, tmp_path):
    """P3, P4: every other origin, and the model's own ending."""
    scene = await _scene(database, tmp_path)
    async with scene.speaking():
        changed = {
            "self_initiative": {"$.origin": "self_initiative", "$.principal_kind": "self"},
            "plugin_background": {"$.owner": "plugin_background"},
            "autonomous_group": {"$.origin": "autonomous_group"},
        }
        for name, source in changed.items():
            identity = await _failed(scene, name)
            values = [part for pair in source.items() for part in pair]
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(work)
                    .where(work.c.id == identity)
                    .values(source_json=func.json_set(work.c.source_json, *values))
                )
        await scene.new_work(
            "帮我做丙",
            "丙",
            [
                _call("read_chat", {"limit": 1}, "丙"),
                _call("manage_task", {"action": "fail", "text": "做不了"}, "stop"),
            ],
        )
    await _failed(scene, "机主的事")
    outcomes = await scene.tick()
    owner = scene.env.person
    facts = {
        "outcomes": outcomes,
        "person_turns": len(await scene.person_turns()),
        "own_rows": len(await scene.own_rows()),
        "owner_rows": len(await scene.failed_keys(owner)),
        "owner_turns": len(await scene.rows(proactive_turns, proactive_turns.c.person_id == owner)),
    }
    RESULTS["origins"] = facts
    assert facts == {
        "outcomes": ["finished"],
        "person_turns": 0,
        "own_rows": 0,
        "owner_rows": 4,
        "owner_turns": 1,
    }


async def test_failures_from_before_this_release_stay_quiet(database, tmp_path):
    """P6: the owner's rows exist, the people's do not."""
    scene = await _scene(database, tmp_path)
    async with scene.speaking():
        await _failed(scene, "旧任务")
    await scene.tick()
    async with database.immediate_session() as writer:
        await writer.execute(
            delete(watchdog_issues).where(watchdog_issues.c.issue_key.startswith(OWN))
        )
        await writer.execute(
            delete(proactive_turns).where(proactive_turns.c.person_id == scene.other)
        )
    before = len(scene.sent_to("10002"))
    scene.restart()
    await scene.tick(CHECK)
    await scene.tick(MIN_INTERVAL)
    facts = {
        "own_rows": len(await scene.own_rows()),
        "person_turns": len(await scene.person_turns()),
        "messages": len(scene.sent_to("10002")) - before,
    }
    RESULTS["stock"] = facts
    assert facts == {"own_rows": 0, "person_turns": 0, "messages": 0}


async def test_the_notice_says_where_and_whether_to_continue(database, tmp_path):
    """P7, P8: read when the turn starts, not when the failure was registered."""
    scene = await _scene(database, tmp_path)
    async with scene.speaking():
        await _failed(scene, "先停的")
    await scene.tick()  # opens the minimum interval
    async with scene.speaking():
        group = await scene.group_work(
            "@Yuki 群里的事",
            "group-task",
            [_call("manage_task", {"action": "start", "goal": "群里的事"}, "g"), _broken()],
        )
        await _failed(scene, "续不了的", goal="续不了的事")
        resumed = await _failed(scene, "已经继续的", goal="已经继续的事")
    assert (await scene.work(group))["state"] == "failed"
    await scene.tick(CHECK)
    waiting = [row["state"] for row in await scene.person_turns()]
    async with scene.speaking():
        await scene.turn(
            "继续",
            "go-on",
            [_call("manage_task", {"action": "resume", "id": resumed}, "go-on"), "好"],
        )
    async with database.immediate_session() as writer:
        # A Work whose original run can no longer be proven refuses to resume.
        await writer.execute(update(work).where(work.c.goal == "续不了的事").values(generation=99))
    await scene.tick(MIN_INTERVAL)
    material = scene.told()[-1]
    facts = {
        "turns_before": sorted(waiting),
        "told": sorted([item["task"], item["where"], item["can_continue"]] for item in material),
    }
    RESULTS["where_and_whether"] = facts
    assert facts == {
        "turns_before": ["finished", "pending"],
        "told": sorted([["群里的事", "原来的群聊", True], ["续不了的事", "这个私聊", False]]),
    }


@pytest.mark.parametrize("missing", ["route", "paused", "disabled"])
async def test_without_a_way_to_reach_the_person_nothing_is_bought(database, tmp_path, missing):
    """P9, P11."""
    scene = await _scene(database, tmp_path)
    async with scene.speaking():
        await _failed(scene, "资料甲")
    async with database.immediate_session() as writer:
        route = PersonActiveRouteModel.person_id == scene.other
        if missing == "route":
            await writer.execute(delete(PersonActiveRouteModel).where(route))
        elif missing == "paused":
            await writer.execute(update(PersonActiveRouteModel).where(route).values(paused=True))
        else:
            await writer.execute(
                update(CanonicalPersonModel)
                .where(CanonicalPersonModel.id == scene.other)
                .values(enabled=False)
            )
    await scene.tick()
    await scene.tick(CHECK)
    turns = [[row["state"], row["reason"], row["attempts"]] for row in await scene.person_turns()]
    facts = {
        "turns": turns,
        "requests": len(scene.own_requests),
        "messages": scene.sent_to("10002"),
        "owner_told": len(await scene.failed_keys(scene.env.person)),
    }
    RESULTS[f"unreachable_{missing}"] = facts
    assert facts == {
        "turns": {
            "route": [["pending", "route_none", 0]],
            "paused": [["pending", "route_paused", 0]],
            "disabled": [],
        }[missing],
        "requests": 0,
        "messages": [],
        "owner_told": 1,
    }


async def test_a_person_disabled_before_the_turn_is_not_told(database, tmp_path):
    """P11: registered while the route was paused, disabled when it could start."""
    scene = await _scene(database, tmp_path)
    async with scene.speaking():
        await _failed(scene, "资料甲")
    route = PersonActiveRouteModel.person_id == scene.other
    async with database.immediate_session() as writer:
        await writer.execute(update(PersonActiveRouteModel).where(route).values(paused=True))
    await scene.tick()
    async with database.immediate_session() as writer:
        await writer.execute(update(PersonActiveRouteModel).where(route).values(paused=False))
        await writer.execute(
            update(CanonicalPersonModel)
            .where(CanonicalPersonModel.id == scene.other)
            .values(enabled=False)
        )
    facts = {
        "outcome": await scene.tick(CHECK),
        "requests": len(scene.own_requests),
        "messages": scene.sent_to("10002"),
    }
    RESULTS["disabled_before_the_turn"] = facts
    assert facts == {"outcome": ["recipient_disabled"], "requests": 0, "messages": []}


async def test_the_notice_turn_can_only_send(database, tmp_path):
    """P10."""
    scene = await _scene(database, tmp_path)
    scene.own_mode = "read"
    async with scene.speaking():
        await _failed(scene, "资料甲")
    await scene.tick()
    results = _tool_results(scene.own_requests[-1])
    facts = {
        "refused": [results[name].get("error") for name in ("r1", "r2", "r3")],
        "messages": scene.sent_to("10002"),
    }
    RESULTS["send_only"] = facts
    assert facts == {
        "refused": ["report_only_source"] * 3,
        "messages": ["有件事停了"],
    }


async def test_continue_after_the_notice_goes_on_with_the_task(database, tmp_path):
    """P12."""
    scene = await _scene(database, tmp_path)
    async with scene.speaking():
        identity = await _failed(scene, "资料甲", goal="把资料甲整理成一页")
        await scene.tick()
        shown: list[list[bool]] = []

        def go_on(request):
            said = chat_scene._plain(request)
            shown.append(["停了：把资料甲整理成一页" in said, identity in said])
            return _call("manage_task", {"action": "resume", "id": identity}, "go")

        await scene.turn("继续", "go", [go_on, "好"])
        queued = (await scene.work(identity))["state"]
        await scene.drain([_call("manage_task", {"action": "finish", "result": "好了"}, "end")])
    facts = {
        "notice_and_task_are_in_the_chat": shown,
        "after_continue": queued,
        "final": (await scene.work(identity))["state"],
    }
    RESULTS["continue"] = facts
    assert facts == {
        "notice_and_task_are_in_the_chat": [[True, True]],
        "after_continue": "queued",
        "final": "completed",
    }
