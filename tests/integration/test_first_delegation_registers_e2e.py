"""E2E: a delegation that opens a conversation's work registers that Work by itself.

Before: ``start_subtask`` without a current Work was refused with
``subtask_requires_current_task`` and the model had to call ``manage_task(start)`` and
delegate again. Real delegations of 2026-12-25 met it on 5 of 6 Works, each time with no
other open Work, at 7-11 s and two more requests.

Failure cases, written before the implementation:

R1  Direct: a message answered with ``send`` + ``start_subtask`` is refused, needs another
    request, registers under another message, or starts the agent without a parent.
R2  Same batch: the ``send`` before the delegation stays outside the Work, so a restart
    could send it again.
R3  Several delegations of one response become several Works.
R4  Misplaced: while this Person has another open task here that the message may belong
    to, a delegation registers a second Work without asking, reaches the agent, or the
    refusal does not name the open task and both ways on.
R5  After that refusal, ``resume`` does not put the delegation on the original Work, or
    ``start`` does not make a new one.
R6  Too strict: a finished task, or another member's task in a group, blocks it.
R7  Empty Work: a delegation that is refused itself (unknown agent, subtasks switched
    off, invalid arguments) leaves a registered Work behind, or the refusal no longer
    says what was wrong.
R8  ``observe`` registers a Work.
R9  After ``resume`` in the same response, a delegation registers a third Work, or the
    refusal does not say which task goes on.
R10 ``start_subtask`` followed by ``manage_task(start)`` in one response makes two Works.
R11 A process death between the registration and the delegation asks the model again,
    loses the delegation or creates it twice.

Boundary: real ingress, Main, Work, SQLite and TLS device protocol; the model is scripted
and the computer is a protocol double. No paid call.

Artifact: ``test-results/first-delegation-registers-e2e.json``: counts, states and error
codes only.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import MemorySender, make_settings
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_external_agent_bridge import NativeComputer, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_work_foreground_e2e import _reopen
from tests.support.work_deployment import redeploy
from tests.support.work_runner_helpers import case

from yuki.domain.messages import (
    ChatMessage,
    ChatResponse,
    SenderIdentity,
    ToolCall,
    ToolFunction,
)
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_schema_v1 import effects, work

ARTIFACT = (
    Path(__file__).resolve().parents[2] / "test-results" / "first-delegation-registers-e2e.json"
)
RESULTS: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _batch(*calls: tuple[str, dict[str, Any], str]) -> ChatResponse:
    return ChatResponse(
        "",
        0,
        tool_calls=tuple(
            ToolCall(identity, ToolFunction(name, json.dumps(arguments, ensure_ascii=False)))
            for name, arguments, identity in calls
        ),
    )


class Chat:
    """The real processor over one scripted model, with one computer online."""

    def __init__(self, bridge, *, subagents_enabled: bool = True) -> None:
        self.bridge = bridge
        self.database = bridge.database
        self.steps: list[Any] = []
        self.provider = scene.ScriptedProvider(self._respond)
        settings = make_settings(
            self.database.url, runtime_work_enabled=True, enabled_groups_csv="20001"
        )
        self.harness, self.router = _reopen(self.database, settings, self.provider, bridge.env)
        self.chat = self.harness.processor._chat
        redeploy(self.chat, subagents_enabled=subagents_enabled, external_agents=bridge.service)
        self.count = 0

    def _respond(self, request):
        step = self.steps.pop(0) if self.steps else ""
        return step(request) if callable(step) else step

    async def say(self, text: str, *steps: Any, message=scene._private) -> list[Any]:
        """One message, the responses it gets, and the requests they took."""
        self.count += 1
        before = len(self.provider.entered)
        self.steps = list(steps)
        inbound = message(self.bridge.env, text, f"message-{self.count}")
        await self.harness.processor.handle(inbound, MemorySender())
        assert self.steps == [], "the model was asked fewer times than scripted"
        return self.provider.entered[before:]

    async def event(self) -> int:
        return await scene._event_id(self.database, f"message-{self.count}")

    async def rows(self, table, *where):
        return await scene._rows(self.database, table, *where)

    async def roots(self) -> list[dict[str, Any]]:
        rows = await self.rows(work, work.c.parent_work_id.is_(None))
        return sorted(rows, key=lambda row: row["created"])

    async def subtasks(self, parent: str) -> list[dict[str, Any]]:
        return await self.rows(work, work.c.parent_work_id == parent)


def _trigger(row: dict[str, Any]) -> int | None:
    return json.loads(row["source_json"])["trigger_event_id"]


def _native(goal: str, identity: str = "delegate"):
    return ("start_subtask", {"goal": goal}, identity)


def _external(agent: str, goal: str, identity: str = "delegate", **extra):
    return ("start_subtask", {"goal": goal, "executor": {"agent": agent}, **extra}, identity)


def _result(requests: list[Any], identity: str = "delegate") -> dict[str, Any]:
    found = [
        scene._tool_results(request)[identity]
        for request in requests
        if identity in scene._tool_results(request)
    ]
    assert found, "the model never read the delegation's result"
    return found[-1]


@pytest.fixture
async def computer(bridge):
    peer = await NativeComputer(bridge).start()
    try:
        yield peer
    finally:
        await peer.close()


async def test_send_and_delegate_register_the_message_itself(bridge, computer):
    """R1, R2."""
    agent, _ = await directory(bridge)
    chat = Chat(bridge)
    requests = await chat.say(
        "让 Codex 看下构建为什么失败",
        _batch(
            ("send", {"text": "好，交给 Codex 了。"}, "reply"),
            _external(agent, "查清构建失败的原因"),
        ),
        "",
    )
    await settled(bridge)
    result = _result(requests)
    [root] = await chat.roots()
    [child] = await chat.subtasks(root["id"])
    [record] = await chat.rows(children, children.c.work_id == child["id"])
    owned = await chat.rows(effects, effects.c.work_id == root["id"])
    prompts = [command for command in computer.commands if command["action"] == "prompt"]
    facts = RESULTS["R1_R2"] = {
        "requests": len(requests),
        "result": {"ok": "error" not in result, "status": result.get("status")},
        "roots": len(await chat.roots()),
        "trigger_is_the_message": _trigger(root) == await chat.event(),
        "child_is_the_result": child["id"] == result.get("id"),
        "external": record["executor_json"] is not None,
        "prompts": len(prompts),
        "goal_reached_the_agent": "查清构建失败的原因" in json.dumps(prompts, ensure_ascii=False),
        "calls_owned_by_the_work": sorted(
            json.loads(row["receipt_json"])["outcome"]["tool"] for row in owned
        ),
        "sent": len(scene._private_sends(bridge.env)),
        "root_state": root["state"],
        "paid_requests_counted": root["model_requests"],
    }
    assert facts == {
        "requests": 2,
        "result": {"ok": True, "status": "running"},
        "roots": 1,
        "trigger_is_the_message": True,
        "child_is_the_result": True,
        "external": True,
        "prompts": 1,
        "goal_reached_the_agent": True,
        "calls_owned_by_the_work": ["send", "start_subtask"],
        "sent": 1,
        "root_state": "waiting_external",
        "paid_requests_counted": 2,
    }


async def test_one_response_with_several_delegations_is_one_work(bridge, computer):
    """R3."""
    agent, _ = await directory(bridge)
    chat = Chat(bridge)
    requests = await chat.say(
        "前端你自己看，后端交给 Codex",
        _batch(_native("检查前端", "front"), _external(agent, "检查后端", "back")),
        "",
    )
    [root] = await chat.roots()
    started = await chat.subtasks(root["id"])
    facts = RESULTS["R3"] = {
        "requests": len(requests),
        "roots": 1,
        "subtasks": len(started),
        "results_name_them": {row["id"] for row in started}
        == {_result(requests, "front")["id"], _result(requests, "back")["id"]},
    }
    assert facts == {"requests": 2, "roots": 1, "subtasks": 2, "results_name_them": True}


async def test_an_open_task_is_never_guessed(bridge, computer):
    """R4, R5."""
    agent, _ = await directory(bridge)
    chat = Chat(bridge)
    await chat.say("让 Codex 做登录页", _batch(_external(agent, "做登录页", "first")), "")
    await settled(bridge)
    [original] = await chat.roots()
    before = len(computer.commands)

    # The next message may be about the login page or about something new.
    requests = await chat.say(
        "再让它把按钮改大一点", _batch(_external(agent, "按钮改大", "unclear")), ""
    )
    refused = _result(requests, "unclear")
    detail = json.dumps(refused, ensure_ascii=False)
    after_refusal = {
        "error": refused.get("error"),
        "names_the_task": original["id"] in detail,
        "says_what_it_is": "让 Codex 做登录页" in detail,
        "offers_resume": "action=resume" in detail,
        "offers_start": "action=start" in detail,
        "roots": len(await chat.roots()),
        "subtasks": len(await chat.subtasks(original["id"])),
        "native_commands": len(computer.commands) - before,
    }

    # It is a new goal: the explicit start is the way on.
    await chat.say(
        "另外单独查一下磁盘占用",
        _batch(
            ("manage_task", {"action": "start", "goal": "查磁盘占用"}, "start"),
            _native("统计磁盘占用", "separate"),
        ),
        "",
    )
    roots = await chat.roots()
    separate = await chat.subtasks(roots[-1]["id"])

    # It belongs to the open task: handed over, the delegation is refused here and named.
    event = {}

    def hand_over(_request):
        return _batch(
            (
                "manage_task",
                {"action": "resume", "id": original["id"], "event_id": event["id"]},
                "resume",
            ),
            _native("按钮再大一点", "after-resume"),
        )

    def remember(request):
        event["id"] = scene._shown_event(request, "登录页按钮再大一点")
        return hand_over(request)

    await chat.say("登录页按钮再大一点", remember)
    [handed] = [
        row
        for row in await chat.rows(effects, effects.c.work_id == original["id"])
        if "after-resume" in row["effect_key"]
    ] or [None]
    facts = RESULTS["R4_R5"] = {
        "refused": after_refusal,
        "after_start": {"roots": len(roots), "subtasks_of_the_new": len(separate)},
        "after_resume": {
            "roots": len(await chat.roots()),
            "delegated_under_the_handover": handed is not None,
            "subtasks_of_the_original": len(await chat.subtasks(original["id"])),
        },
    }
    assert facts == {
        "refused": {
            "error": "subtask_requires_current_task",
            "names_the_task": True,
            "says_what_it_is": True,
            "offers_resume": True,
            "offers_start": True,
            "roots": 1,
            "subtasks": 1,
            "native_commands": 0,
        },
        "after_start": {"roots": 2, "subtasks_of_the_new": 1},
        # R9: the open task goes on with the message; nothing else is registered here.
        "after_resume": {
            "roots": 2,
            "delegated_under_the_handover": False,
            "subtasks_of_the_original": 1,
        },
    }


async def test_a_refusal_after_resume_names_the_task_that_goes_on(bridge, computer):
    """R9, as the control itself answers it."""
    agent, _ = await directory(bridge)
    chat = Chat(bridge)
    await chat.say("看下日志", _batch(_external(agent, "看日志", "first")), "")
    await settled(bridge)
    [original] = await chat.roots()
    seen: dict[str, Any] = {}
    outcome = WorkControl.tool_outcome

    async def recorded(control, name, args, call_key, **kwargs):
        result = await outcome(control, name, args, call_key, **kwargs)
        if name == "start_subtask":
            seen["error"], seen["message"] = result.error_code, result.public_message
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(WorkControl, "tool_outcome", recorded)
        await chat.say(
            "日志再往前看一天",
            lambda request: _batch(
                (
                    "manage_task",
                    {
                        "action": "resume",
                        "id": original["id"],
                        "event_id": scene._shown_event(request, "日志再往前看一天"),
                    },
                    "resume",
                ),
                _native("再看一天", "again"),
            ),
        )
    facts = RESULTS["R9"] = {
        "error": seen.get("error"),
        "names_the_task": original["id"] in (seen.get("message") or ""),
        "roots": len(await chat.roots()),
    }
    assert facts == {
        "error": "subtask_requires_current_task",
        "names_the_task": True,
        "roots": 1,
    }


async def test_finished_and_other_peoples_tasks_do_not_block(bridge, computer):
    """R6."""
    chat = Chat(bridge)
    # A task of this Person that is already done.
    await chat.say(
        "记一下",
        _batch(
            ("manage_task", {"action": "start", "goal": "记一下"}, "start"),
            ("manage_task", {"action": "finish", "result": "记好了"}, "finish"),
        ),
    )
    finished = [row["state"] for row in await chat.roots()]
    await chat.say("看下日志", _batch(_native("看日志", "mine")), "")
    private = await chat.roots()

    # In a group: another member's open task, then this Person's first delegation there.
    def of(member: str, person: str | None):
        def message(env, text, key):
            inbound = scene._group(env, text, key)
            return replace(
                inbound, sender=SenderIdentity(member, nickname=member), person_id=person
            )

        return message

    other = of("10002", None)
    await chat.say(
        "@Yuki 帮我整理周报",
        _batch(_native("整理周报", "theirs")),
        lambda request: _batch(
            ("wait", {"for": [{"run": _result([request], "theirs")["id"]}]}, "wait")
        ),
        message=other,
    )
    theirs = (await chat.roots())[-1]
    requests = await chat.say(
        "@Yuki 看下磁盘", _batch(_native("看磁盘", "mine-in-group")), "", message=scene._group
    )
    mine = (await chat.roots())[-1]
    facts = RESULTS["R6"] = {
        "finished": finished,
        "after_finished": len(private),
        "their_state": theirs["state"],
        "different_people": json.loads(theirs["source_json"])["actor_person_id"]
        != json.loads(mine["source_json"])["actor_person_id"],
        "mine_started": _result(requests, "mine-in-group").get("status"),
        "roots": len(await chat.roots()),
    }
    assert facts == {
        "finished": ["completed"],
        "after_finished": 2,
        "their_state": "waiting_external",
        "different_people": True,
        "mine_started": "running",
        "roots": 4,
    }


@pytest.mark.parametrize("why", ["unknown_agent", "subtasks_off", "invalid_arguments", "observe"])
async def test_a_refused_or_observing_call_registers_nothing(bridge, computer, why):
    """R7, R8."""
    agent, session = await directory(bridge)
    chat = Chat(bridge, subagents_enabled=why != "subtasks_off")
    call = {
        "unknown_agent": _external("11111111-1111-4111-8111-111111111111", "做事"),
        "subtasks_off": _native("做事"),
        "invalid_arguments": ("start_subtask", {"goal": "做事", "executor": {}}, "delegate"),
        "observe": _external(agent, "盯着", relationship="observe", session=session),
    }[why]
    requests = await chat.say("处理一下", _batch(call), "")
    result = _result(requests)
    roots = await chat.roots()
    records = {row["work_id"] for row in await chat.rows(children)}
    facts = RESULTS.setdefault("R7_R8", {})[why] = {
        "error": result.get("error"),
        "status": result.get("status"),
        # An observation is its own record, never a task of this conversation.
        "tasks": len({row["id"] for row in roots} - records),
    }
    assert (
        facts
        == {
            "unknown_agent": {"error": "external_agent_not_found", "status": None, "tasks": 0},
            "subtasks_off": {"error": "subagent_admission_disabled", "status": None, "tasks": 0},
            "invalid_arguments": {
                "error": "tool_input_validation_failed",
                "status": None,
                "tasks": 0,
            },
            "observe": {"error": None, "status": "observing", "tasks": 0},
        }[why]
    )


async def test_a_later_start_in_the_same_response_names_the_same_work(bridge, computer):
    """R10."""
    chat = Chat(bridge)
    await chat.say(
        "看下日志再写个总结",
        _batch(
            _native("看日志"), ("manage_task", {"action": "start", "goal": "日志总结"}, "start")
        ),
        "",
    )
    roots = await chat.roots()
    facts = RESULTS["R10"] = {
        "roots": len(roots),
        "goal": roots[0]["goal"],
        "subtasks": len(await chat.subtasks(roots[0]["id"])),
    }
    assert facts == {"roots": 1, "goal": "日志总结", "subtasks": 1}


async def test_a_death_after_registering_delegates_once(database, monkeypatch, tmp_path):
    """R11."""
    batch = _batch(("send", {"text": "这就看。"}, "reply"), _native("看日志"))
    probe = await case(database, tmp_path, [batch, "完成"])
    probe.control.current = None
    probe.control.source_key = "first-delegation-death"
    probe.control.source = probe.control.source.model_copy(update={"trigger_event_id": 1})
    probe.control.deployment = WorkDeployment(subagents_enabled=True)
    original = probe.runner._execute_control_call
    armed = True

    async def die(*args):
        nonlocal armed
        if armed:
            armed = False
            raise scene.HardExit()
        return await original(*args)

    monkeypatch.setattr(probe.runner, "_execute_control_call", die)
    prompt = (ChatMessage("user", "看下日志"),)
    with pytest.raises(scene.HardExit):
        await probe.runner.run(prompt, probe.runtime, probe.backend)

    async def rows(table, *where):
        return await scene._rows(database, table, *where)

    [root] = await rows(work, work.c.source_key == "first-delegation-death")
    died = {
        "subtasks": len(await rows(work, work.c.parent_work_id == root["id"])),
        "requests": len(probe.provider.requests),
        "sent": probe.observed.count("send"),
    }
    recovered = WorkControl(
        probe.repository,
        probe.control.lease,
        probe.control.source_key,
        probe.control.source,
        probe.control.validate,
        current=await probe.repository.get(root["id"]),
        deployment=probe.control.deployment,
    )
    result = await probe.runner.run(
        prompt, replace(probe.runtime, work_control=recovered), probe.backend
    )
    owned = await rows(effects, effects.c.work_id == root["id"])
    facts = RESULTS["R11"] = {
        "died": died,
        "subtasks": len(await rows(work, work.c.parent_work_id == root["id"])),
        "sent": probe.observed.count("send"),
        "calls": sorted(json.loads(row["receipt_json"])["outcome"]["tool"] for row in owned),
        "requests": len(probe.provider.requests),
        "text": result.text,
    }
    assert facts == {
        "died": {"subtasks": 0, "requests": 1, "sent": 1},
        "subtasks": 1,
        "sent": 1,
        "calls": ["send", "start_subtask"],
        "requests": 2,
        "text": "完成",
    }
