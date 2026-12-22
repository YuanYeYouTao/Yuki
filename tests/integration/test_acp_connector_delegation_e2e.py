"""Real Bot + real Connector + ACP driver + a scripted stdio ACP agent: one delegation.

The agent (``packages/yuki-agent-connector/tests/fakes/acp_scope_agent.py``)
advertises ``_session/steering`` like codex-acp 2.9 / claude-agent-acp 0.109 and, like
Gemini CLI, only ``loadSession`` (no session/list, no session/close). Failure cases
written first:

- a ``message_task(mode=steer)`` of the running delegation is refused (the instance
  declares no ``steer``) or does not reach ``_session/steering``; the steer's receipt is
  not admitted, or the steered text does not join the delegation's turn;
- after ``release`` (no session/close: the agent process restarts) a ``resume`` of the
  same session fails with ``cwd_unknown``, or loads it in another cwd than the one the
  delegation created it in.

Observability (#843), written before the implementation:

- O4: updates after ``end_turn`` (tool call, text) stay on the original operation but
  the card only says "completed", and the first ``get_tasks(id, view="timeline")`` page shows the
  oldest events, so reading the newest fact takes several paid parent round trips;
- O5: ACP publishes no background-task facts, yet the card shows an empty list (which
  would claim none are open) instead of ``unknown``;
- O15/O16: the first page lacks the newest event, or ``next_cursor`` paging skips or
  repeats one;
- O17: ``get_tasks(id)`` returns no ``result`` for the delegation;
- O18: an update after the result becomes a parent input or wake. The artifact
  records agent RPCs (``FAKE_ACP_TRACE``), parent inputs and reasons, and the reads
  needed to reach the newest fact.

No model, no paid call. Artifacts: ``test-results/acp-connector-delegation/run.json``,
``test-results/external-agent-observability/acp-after-result.json``.
"""

import asyncio
import json
import sys
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import func, select
from tests.integration.test_external_agent_bridge import accepted_work
from tests.integration.test_external_agent_bridge import bridge as bridge
from websockets.asyncio.client import connect
from yuki_agent_connector import PROTOCOL_VERSION
from yuki_agent_connector import connector as connector_module
from yuki_agent_connector.config import Config, Instance
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.drivers.acp import ACPDriver
from yuki_agent_connector.journal import Journal

from yuki.external_agents import service as service_module
from yuki.external_agents.db_models import AgentEventModel, AgentOperationModel
from yuki.external_agents.repository import execution_key
from yuki.runtime.work_schema_v1 import inputs, work

ROOT = Path(__file__).resolve().parents[2]
AGENT = ROOT / "packages" / "yuki-agent-connector" / "tests" / "fakes" / "acp_scope_agent.py"
ARTIFACT = ROOT / "test-results" / "acp-connector-delegation"
OBSERVABILITY = ROOT / "test-results" / "external-agent-observability"

pytestmark = pytest.mark.skipif(
    not service_module.MIN_CONNECTOR_PROTOCOL
    <= PROTOCOL_VERSION
    <= service_module.CONNECTOR_PROTOCOL,
    reason="connector protocol outside the Bot's range",
)


async def until(predicate):
    async with asyncio.timeout(10):
        while not (value := await predicate()):  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    return value


def traced(trace: Path, method: str) -> list[dict]:
    rows = [json.loads(line) for line in trace.read_text().splitlines()] if trace.exists() else []
    return [row for row in rows if row["method"] == method]


async def test_acp_delegation_steers_its_turn_and_resumes_in_its_own_cwd(
    bridge, tmp_path, monkeypatch
):
    project = tmp_path / "project"
    project.mkdir()
    trace = tmp_path / "agent-trace.jsonl"
    monkeypatch.setattr(
        connector_module,
        "connect",
        lambda url, **kw: connect(url, ssl=bridge.ssl, proxy=None, **kw),
    )
    connector = Connector(
        Config(
            bridge.websocket_url,
            bridge.device["device_id"],
            bridge.device["token"],
            instances=[
                Instance(
                    "acp-one",
                    "acp",
                    "ACP",
                    sys.executable,
                    args=[str(AGENT)],
                    # The configured default is not the delegation's cwd.
                    cwd=str(tmp_path),
                    env={
                        "FAKE_ACP_TRACE": str(trace),
                        "FAKE_ACP_STEERING": "1",
                        "FAKE_ACP_NO_LIST": "1",
                        "FAKE_ACP_NO_CLOSE": "1",
                    },
                )
            ],
        ),
        Journal(tmp_path / "journal.sqlite3", namespace=bridge.device["device_id"]),
    )
    running = asyncio.create_task(connector.run())
    try:

        async def online():
            catalog = await bridge.service.catalog(bridge.env.person)
            return next((item for item in catalog["instances"] if item["online"]), None)

        instance = await until(online)

        async def operations(record):
            async with bridge.database.read_session() as reader:
                return list(
                    await reader.scalars(
                        select(AgentOperationModel)
                        .where(AgentOperationModel.work_id == record)
                        .order_by(AgentOperationModel.created_at)
                    )
                )

        def state_is(record, expected):
            async def check():
                async with bridge.database.read_session() as reader:
                    state = await reader.scalar(select(work.c.state).where(work.c.id == record))
                return state == expected

            return check

        async with accepted_work(bridge) as control:
            script = {"during": [{"say": "working "}, {"steer": "injected"}, {"say": " done"}]}
            started = await control.tool_outcome(
                "start_subtask",
                {
                    "goal": json.dumps(script),
                    "executor": {"agent": instance["id"]},
                    "cwd": str(project),
                },
                "acp-start",
            )
            assert started.ok, started
            record = started.data["id"]

            async def session_known():
                [start] = await operations(record)
                return start.session_id is not None

            await until(session_known)
            steered = await control.tool_outcome(
                "message_task", {"id": record, "text": "also lint", "mode": "steer"}, "acp-steer"
            )
            assert steered.ok, steered

            async def steer_receipt():
                rows = [row for row in await operations(record) if row.action == "steer"]
                return json.loads(rows[0].result_json or "null") if rows else None

            steer_result = await until(steer_receipt)
            assert steer_result["admitted"] is True and "error" not in steer_result
            await until(state_is(record, "completed"))
            start_result = json.loads((await operations(record))[0].result_json)
            assert start_result["text"] == "working steered:also lint done"
            assert start_result["cwd"] == str(project)
            assert [row["text"] for row in traced(trace, "_session/steering")] == ["also lint"]

            released = await control.tool_outcome(
                "manage_task", {"action": "release", "id": record}, "acp-release"
            )
            assert released.ok, released

            async def restarted():
                return len(traced(trace, "started")) == 2

            await until(restarted)
            resumed = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "{}"}, "acp-resume"
            )
            assert resumed.ok, resumed
            await until(state_is(record, "completed"))
            loads = traced(trace, "session/load")
            [created] = traced(trace, "session/new")
            assert loads == [
                {"method": "session/load", "cwd": str(project), "session": created["session"]}
            ]
            final = await operations(record)
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / "run.json").write_text(
            json.dumps(
                {
                    "connector_protocol": PROTOCOL_VERSION,
                    "declared": instance.get("capabilities"),
                    "operations": [
                        {
                            "action": row.action,
                            "receipt": {
                                key: value
                                for key, value in json.loads(row.result_json or "{}").items()
                                if key in {"status", "admitted", "pending", "text", "cwd", "error"}
                            },
                        }
                        for row in final
                    ],
                    "agent_trace": [
                        json.loads(line)
                        for line in trace.read_text().splitlines()
                        if json.loads(line)["method"] != "started"
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        )
    finally:
        running.cancel()
        if connector.stream is not None:
            await connector.stream.close()
        await asyncio.gather(running, return_exceptions=True)
        await asyncio.gather(
            *(driver.stop() for driver in connector.drivers.values()), return_exceptions=True
        )
        connector.journal.close()


async def test_acp_background_continuation_stays_idle_and_resumes(bridge, tmp_path, monkeypatch):
    """Real Bot + real Connector + ACP driver (Antigravity-like: no steering, list/resume/close).

    Failure cases verified end-to-end:
    - F1/F2: out-of-turn background updates and scope-auto-approved permissions after
      a completed prompt revive the delegation into a permanent ``running`` state
      (``waiting_external`` / ``native_followup``) with a dangling pending followup;
    - F3: out-of-turn tool progress is dropped from the delegation timeline;
    - F4: ``manage_task(action="resume")`` cannot continue cleanly on the same session;
    - F5/F6/F7: an out-of-turn permission outside scope is not delivered to the parent
      or leaves the delegation stuck in ``running`` after the parent answers it;
    - F8: the parent's answer is never registered as exactly one ``respond`` operation,
      or that operation's device receipt never arrives, or it arrives still pending or
      without ``response_submitted``. The card stops listing the request while the
      answer is in flight (no receipt yet), so a settled card alone does not show that
      any receipt was stored: the check waits for the answer's own receipt, then still
      requires every operation of the record to be no longer pending.

    Artifact: ``test-results/acp-connector-delegation/followup-idle.json``.
    """
    from yuki.external_agents.delegation import Delegations

    project = tmp_path / "project"
    project.mkdir()
    trace = tmp_path / "agent-trace.jsonl"
    monkeypatch.setattr(
        connector_module,
        "connect",
        lambda url, **kw: connect(url, ssl=bridge.ssl, proxy=None, **kw),
    )
    connector = Connector(
        Config(
            bridge.websocket_url,
            bridge.device["device_id"],
            bridge.device["token"],
            instances=[
                Instance(
                    "acp-agy-like",
                    "acp",
                    "ACP",
                    sys.executable,
                    args=[str(AGENT)],
                    cwd=str(tmp_path),
                    env={
                        "FAKE_ACP_TRACE": str(trace),
                        "FAKE_ACP_MODES": "default,auto",
                    },
                )
            ],
        ),
        Journal(tmp_path / "journal-followup.sqlite3", namespace=bridge.device["device_id"]),
    )
    running = asyncio.create_task(connector.run())
    try:

        async def online():
            catalog = await bridge.service.catalog(bridge.env.person)
            return next((item for item in catalog["instances"] if item["online"]), None)

        instance = await until(online)
        assert "steer" not in instance.get("capabilities", [])
        assert "queue" not in instance.get("capabilities", [])

        delegations = Delegations(bridge.database)

        async def operations(record):
            async with bridge.database.read_session() as reader:
                return list(
                    await reader.scalars(
                        select(AgentOperationModel)
                        .where(AgentOperationModel.work_id == record)
                        .order_by(AgentOperationModel.created_at, AgentOperationModel.id)
                    )
                )

        async def card_of(record):
            async with bridge.database.read_session() as reader:
                return await delegations.card(reader, record)

        async def timeline_of(record):
            async with bridge.database.read_session() as reader:
                return await delegations.timeline(reader, record, None, 100)

        async def work_row(record):
            async with bridge.database.read_session() as reader:
                return (
                    (await reader.execute(select(work).where(work.c.id == record))).mappings().one()
                )

        async with accepted_work(bridge) as control:
            # Scenario 1: full-scope background continuation with updates + auto-approved permission
            bg_script = {
                "during": [{"say": "initial complete"}],
                "after": [
                    {"tool": {"toolCallId": "bg-cmd", "title": "bg", "kind": "execute"}},
                    {
                        "permission": {
                            "toolCall": {
                                "toolCallId": "bg-perm",
                                "title": "echo",
                                "kind": "execute",
                                "rawInput": {"command": "echo ok"},
                            },
                            "options": [
                                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                                {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
                            ],
                        }
                    },
                    {
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "bg-cmd",
                            "status": "completed",
                        }
                    },
                    {"say": "background finished"},
                    {"update": {"sessionUpdate": "usage_update", "used": 42, "size": 1000}},
                ],
            }
            started = await control.tool_outcome(
                "start_subtask",
                {
                    "goal": json.dumps(bg_script),
                    "executor": {"agent": instance["id"]},
                    "cwd": str(project),
                    "scope": {"write_paths": ["/"], "network": True, "commands": ["*"]},
                },
                "bg-start",
            )
            assert started.ok, started
            record_bg = started.data["id"]

            async def bg_done():
                tl = await timeline_of(record_bg)
                return any(
                    isinstance(ev.get("payload"), dict)
                    and ev["payload"].get("native", {}).get("sessionUpdate") == "usage_update"
                    for ev in tl["events"]
                )

            await until(bg_done)
            bg_row = await work_row(record_bg)
            bg_card = await card_of(record_bg)
            bg_ops = await operations(record_bg)
            assert bg_row["state"] == "completed", bg_row
            assert bg_card["state"] == "completed", bg_card
            assert [op.action for op in bg_ops] == ["prompt"]
            assert all(json.loads(op.result_json or "{}").get("pending") is False for op in bg_ops)

            bg_timeline = await timeline_of(record_bg)
            finished = json.loads(json.loads(bg_row["checkpoint_json"])["sync_result"])
            assert finished["summary"] == "initial complete"
            assert finished.get("reason") == "end_turn"
            background = [
                item
                for item in bg_timeline["events"]
                if item["payload"].get("native", {}).get("sessionUpdate") == "agent_message_chunk"
            ]
            assert [
                (e["kind"], e["operation_id"], e["payload"]["native"]["content"]["text"])
                for e in background
            ] == [("progress", bg_ops[0].id, "background finished")]

            # Resuming after background continuation uses the same ACP session cleanly.
            resumed = await control.tool_outcome(
                "manage_task",
                {
                    "action": "resume",
                    "id": record_bg,
                    "text": json.dumps({"during": [{"say": "second turn"}]}),
                },
                "bg-resume",
            )
            assert resumed.ok, resumed

            async def bg_resumed_done():
                ops = await operations(record_bg)
                return (
                    len(ops) == 2
                    and json.loads(ops[1].result_json or "{}").get("status") == "completed"
                )

            await until(bg_resumed_done)
            assert (await card_of(record_bg))["state"] == "completed"
            assert len(traced(trace, "session/new")) == 1

            # Scenario 2: narrowed-scope out-of-turn permission outside scope waits
            # for parent, then settles idle after the parent answers.
            perm_script = {
                "during": [{"say": "first done"}],
                "after": [
                    {
                        "permission": {
                            "toolCall": {
                                "toolCallId": "bg-need-user",
                                "title": "make",
                                "kind": "execute",
                                "rawInput": {"command": "make deploy"},
                            },
                            "options": [
                                {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                                {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
                            ],
                        }
                    },
                    {"say": "after allow"},
                ],
            }
            started2 = await control.tool_outcome(
                "start_subtask",
                {
                    "goal": json.dumps(perm_script),
                    "executor": {"agent": instance["id"]},
                    "cwd": str(project),
                    "scope": {
                        "write_paths": [str(project)],
                        "network": False,
                        "commands": ["git status"],
                    },
                },
                "perm-start",
            )
            assert started2.ok, started2
            record_perm = started2.data["id"]

            async def perm_waiting():
                card = await card_of(record_perm)
                return card["pending"][0] if card and card["pending"] else None

            pending_req = await until(perm_waiting)
            assert (await card_of(record_perm))["state"] == "waiting"
            assert pending_req["answer_at"] == "yuki_or_user"

            answered = await control.tool_outcome(
                "message_task",
                {
                    "id": record_perm,
                    "reply_to": pending_req["permission_id"],
                    "answer": "allow",
                    "text": "approved",
                },
                "perm-allow",
            )
            assert answered.ok, answered

            async def perm_settled():
                card = await card_of(record_perm)
                return card is not None and card["state"] == "completed" and not card["pending"]

            await until(perm_settled)

            async def answer_receipt():
                # F8: the card no longer lists a request whose answer is in flight; wait
                # for that answer's own device receipt, never for its mere absence.
                responds = [op for op in await operations(record_perm) if op.action == "respond"]
                assert len(responds) == 1, [op.action for op in responds]
                return responds[0].result_json is not None and responds[0]

            answer = await until(answer_receipt)
            assert json.loads(answer.result_json).get("response_submitted") is True
            perm_ops = await operations(record_perm)
            assert all(
                json.loads(op.result_json or "{}").get("pending") is False for op in perm_ops
            )

            # Subsequent resume on the same session succeeds.
            resumed2 = await control.tool_outcome(
                "manage_task",
                {
                    "action": "resume",
                    "id": record_perm,
                    "text": json.dumps({"during": [{"say": "post-permission resume"}]}),
                },
                "perm-resume",
            )
            assert resumed2.ok, resumed2

            async def perm_resumed_done():
                ops = await operations(record_perm)
                prompts = [op for op in ops if op.action == "prompt"]
                return (
                    len(prompts) == 2
                    and json.loads(prompts[1].result_json or "{}").get("status") == "completed"
                )

            await until(perm_resumed_done)
            final_bg = await operations(record_bg)
            final_perm = await operations(record_perm)
            final_bg_card = await card_of(record_bg)
            final_perm_card = await card_of(record_perm)

        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / "followup-idle.json").write_text(
            json.dumps(
                {
                    "connector_protocol": PROTOCOL_VERSION,
                    "declared": instance.get("capabilities"),
                    "scenario_background_updates": {
                        "card_state": final_bg_card["state"],
                        "reason": finished["reason"],
                        "background_updates": len(background),
                        "operations": [
                            {
                                "action": row.action,
                                "status": json.loads(row.result_json or "{}").get("status"),
                                "pending": json.loads(row.result_json or "{}").get("pending"),
                            }
                            for row in final_bg
                        ],
                    },
                    "scenario_background_permission": {
                        "card_state": final_perm_card["state"],
                        # F8: the answer's receipt as stored when the check ran.
                        "answer_receipt": json.loads(answer.result_json),
                        "operations": [
                            {
                                "action": row.action,
                                "status": json.loads(row.result_json or "{}").get("status"),
                                "pending": json.loads(row.result_json or "{}").get("pending"),
                            }
                            for row in final_perm
                        ],
                    },
                    "agent_trace": [
                        json.loads(line)
                        for line in trace.read_text().splitlines()
                        if json.loads(line)["method"] != "started"
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        )
    finally:
        running.cancel()
        if connector.stream is not None:
            await connector.stream.close()
        await asyncio.gather(running, return_exceptions=True)
        await asyncio.gather(
            *(driver.stop() for driver in connector.drivers.values()), return_exceptions=True
        )
        connector.journal.close()


@asynccontextmanager
async def connected_acp(bridge, tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    trace = tmp_path / "agent-trace.jsonl"
    monkeypatch.setattr(
        connector_module,
        "connect",
        lambda url, **kw: connect(url, ssl=bridge.ssl, proxy=None, **kw),
    )
    connector = Connector(
        Config(
            bridge.websocket_url,
            bridge.device["device_id"],
            bridge.device["token"],
            instances=[
                Instance(
                    "acp-after",
                    "acp",
                    "ACP",
                    sys.executable,
                    args=[str(AGENT)],
                    cwd=str(tmp_path),
                    env={"FAKE_ACP_TRACE": str(trace), "FAKE_ACP_MODES": "default,auto"},
                )
            ],
        ),
        Journal(tmp_path / "journal-after.sqlite3", namespace=bridge.device["device_id"]),
    )
    running = asyncio.create_task(connector.run())
    try:

        async def online():
            catalog = await bridge.service.catalog(bridge.env.person)
            return next((item for item in catalog["instances"] if item["online"]), None)

        instance = await until(online)
        yield instance, project, trace
    finally:
        running.cancel()
        if connector.stream is not None:
            await connector.stream.close()
        await asyncio.gather(running, return_exceptions=True)
        await asyncio.gather(
            *(driver.stop() for driver in connector.drivers.values()), return_exceptions=True
        )
        connector.journal.close()


async def test_acp_activity_after_end_turn_is_on_the_card_and_the_first_page(
    bridge, tmp_path, monkeypatch
):
    """O4, O5, O15, O16, O17, O18 with the real connector and ACP driver."""
    async with connected_acp(bridge, tmp_path, monkeypatch) as (instance, project, trace):
        after = [
            {"tool": {"toolCallId": "bg-build", "title": "build", "kind": "execute"}},
            *({"say": f"step {index}"} for index in range(10)),
            {
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "bg-build",
                    "status": "completed",
                }
            },
            {"say": "background finished"},
        ]

        async def events(record):
            async with bridge.database.read_session() as reader:
                return list(
                    (
                        await reader.execute(
                            select(AgentEventModel.id, AgentEventModel.kind)
                            .join(
                                AgentOperationModel,
                                AgentOperationModel.id == AgentEventModel.operation_id,
                            )
                            .where(AgentOperationModel.work_id == record)
                            .order_by(AgentEventModel.id)
                        )
                    ).all()
                )

        async def parent_inputs(parent):
            async with bridge.database.read_session() as reader:
                return [
                    key.split(":")[0]
                    for key in await reader.scalars(
                        select(inputs.c.source_key)
                        .where(inputs.c.work_id == parent)
                        .order_by(inputs.c.id)
                    )
                ]

        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            started = await control.tool_outcome(
                "start_subtask",
                {
                    "goal": json.dumps({"during": [{"say": "turn done"}], "after": after}),
                    "executor": {"agent": instance["id"]},
                    "cwd": str(project),
                },
                "after-start",
            )
            assert started.ok, started
            record = started.data["id"]

            async def finished():
                async with bridge.database.read_session() as reader:
                    payloads = await reader.scalars(
                        select(AgentEventModel.payload_json)
                        .join(
                            AgentOperationModel,
                            AgentOperationModel.id == AgentEventModel.operation_id,
                        )
                        .where(AgentOperationModel.work_id == record)
                    )
                    return any("background finished" in item for item in payloads)

            await until(finished)
            rows = await events(record)
            anchor = max(identity for identity, kind in rows if kind == "completed")
            later = [identity for identity, _ in rows if identity > anchor]
            view = await control.tool_outcome(
                "get_tasks", {"view": "timeline", "id": record}, "after-read"
            )
            assert view.ok, view
            pages, seen, cursor, to_newest = 0, [], None, None
            while True:
                page = await control.tool_outcome(
                    "get_tasks",
                    {"view": "timeline", "id": record, **({"cursor": cursor} if cursor else {})},
                    f"after-page-{pages}",
                )
                assert page.ok, page
                pages += 1
                seen.extend(item["cursor"] for item in page.data["timeline"]["events"])
                if to_newest is None and rows[-1][0] in seen:
                    to_newest = pages
                cursor = page.data["timeline"]["next_cursor"]
                if cursor is None:
                    break
            woken = await parent_inputs(parent)
        card, timeline = view.data["card"], view.data["timeline"]
        OBSERVABILITY.mkdir(parents=True, exist_ok=True)
        (OBSERVABILITY / "acp-after-result.json").write_text(
            json.dumps(
                {
                    "events": len(rows),
                    "events_after_result": len(later),
                    "card": {
                        "state": card["state"],
                        "status_line": card["status_line"],
                        "after_result_events": (card.get("after_result") or {}).get("events"),
                        "background": card.get("background"),
                    },
                    "order": timeline.get("order"),
                    "first_page_newest": bool(timeline["events"])
                    and timeline["events"][0]["cursor"] == rows[-1][0],
                    "result_present": "result" in view.data,
                    "get_tasks_reads_to_newest": to_newest,
                    "get_tasks_reads_to_end": pages,
                    "parent_inputs": woken,
                    "agent_rpc": dict(
                        sorted(
                            Counter(
                                json.loads(line)["method"]
                                for line in trace.read_text().splitlines()
                            ).items()
                        )
                    ),
                },
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
            + "\n"
        )
        # O4: the activity after the result, on the card and on the first page.
        assert len(later) >= len(after) > 8
        assert card["state"] == "completed"
        assert card["after_result"] == {"events": len(later)}
        assert card["status_line"].endswith(
            f"本轮已完成，之后收到 {len(later)} 条进展；它不会自己交回下一份结果，"
            'wait(for=[{"run": id}]) 按现有终态满足'
        )
        # O5: ACP publishes no background-task facts: unknown, never an empty list.
        assert card["background"] == "unknown"
        assert timeline["order"] == "newest_first"
        assert [item["cursor"] for item in timeline["events"]] == sorted(later, reverse=True)[:8]
        # O15, O16
        assert to_newest == 1
        assert sorted(seen) == [identity for identity, _ in rows] and len(set(seen)) == len(seen)
        # O17
        assert view.data["result"]["state"] == "completed"
        assert "turn done" in view.data["result"]["text"]
        # O18: one result card; nothing after it reached the parent.
        assert woken == ["worker-result"]


@pytest.mark.parametrize(
    ("method", "phase"),
    [
        ("session/request_permission", "before"),
        ("fs/write_text_file", "before"),
        ("terminal/create", "before"),
        ("session/request_permission", "dispatch"),
        ("session/request_permission", "detach"),
    ],
)
async def test_acp_late_callbacks_keep_the_arriving_operation(tmp_path, method, phase):
    """A finishes. A's text and a request arrive, then B resumes with wider authority.

    Fail if delayed callbacks consumed in reverse order admit B, approve or run A's
    side effect with B's scope, start a permission wait for B, send A's text to B
    or a later watch, lose the original execution, revive detached A, or corrupt B's
    completion. Frames arriving while B is scheduled but not written must also stay
    with A. Use real SDK dispatch and stdio, delaying only callback entry and B's write.
    """
    trace = tmp_path / "trace.jsonl"
    background, finish = tmp_path / "background", tmp_path / "finish"
    request_arrived, text_arrived = asyncio.Event(), asyncio.Event()
    release_text, delivered = asyncio.Event(), asyncio.Event()
    resume = asyncio.Event()
    events = []

    async def emit(kind, event):
        events.append({"kind": kind, **event})

    async def answered():
        return traced(trace, method)

    class DelayedDriver(ACPDriver):
        async def session_update(self, session_id, update, **kwargs):
            late = getattr(getattr(update, "content", None), "text", None) == "late A"
            if late:
                text_arrived.set()
                await release_text.wait()
            await super().session_update(session_id, update, **kwargs)
            if late:
                delivered.set()

        async def request_permission(self, session_id, tool_call, options, **kwargs):
            request_arrived.set()
            await resume.wait()
            return await super().request_permission(session_id, tool_call, options, **kwargs)

        async def write_text_file(self, **kwargs):
            request_arrived.set()
            await resume.wait()
            return await super().write_text_file(**kwargs)

        async def create_terminal(self, **kwargs):
            request_arrived.set()
            await resume.wait()
            return await super().create_terminal(**kwargs)

        async def _prompt(self, session, prompt, operation_id):
            if operation_id == "B":
                # The scripted agent reads its callback response before its next prompt.
                resume.set()
                await until(answered)
            await super()._prompt(session, prompt, operation_id)

    driver = DelayedDriver(
        Instance(
            "acp-race",
            "acp",
            "ACP",
            sys.executable,
            args=[str(AGENT)],
            cwd=str(tmp_path),
            env={"FAKE_ACP_TRACE": str(trace), "FAKE_ACP_MODES": "default"},
        ),
        emit,
    )
    first = {
        "during": [{"say": "A"}],
        "after": [
            {"wait": str(background)},
            {"say": "late A"},
            {
                "permission": {
                    "toolCall": {
                        "toolCallId": "late",
                        "title": "Build",
                        "kind": "execute",
                        "rawInput": {"command": "make"},
                    },
                    "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}],
                }
            },
        ],
    }
    target = tmp_path / "outside-a"
    if method == "fs/write_text_file":
        first["after"][-1] = {"write": str(target)}
    if method == "terminal/create":
        first["after"][-1] = {"terminal": sys.executable, "args": ["-c", "pass"]}
    second = {"during": [{"wait": str(finish)}, {"say": "B"}]}
    try:
        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            await driver.start()
            result = await driver.execute(
                {
                    "id": "A",
                    "action": "prompt",
                    "arguments": {
                        "scope": {"write_paths": [str(tmp_path / "a")]},
                        "prompt": json.dumps(first),
                    },
                }
            )
            sid = result["session_id"]
            session = driver.sessions[sid]
            await session.task
            if phase != "dispatch":
                background.touch()
                await text_arrived.wait()
                await request_arrived.wait()
            if phase == "detach":
                await driver.execute(
                    {"action": "detach", "session_id": sid, "arguments": {"operation_id": "A"}}
                )
            group.create_task(
                driver.execute(
                    {
                        "id": "B",
                        "action": "prompt",
                        "session_id": sid,
                        "arguments": {
                            "scope": {"commands": ["make", sys.executable]},
                            "prompt": json.dumps(second),
                        },
                    }
                )
            )
            await resume.wait()
            if phase == "dispatch":
                background.touch()
                await text_arrived.wait()
                await request_arrived.wait()
            await session.dispatched.wait()
            await driver.execute(
                {
                    "id": "new-watch",
                    "action": "watch",
                    "session_id": sid,
                    "observation_scope": "session",
                }
            )
            release_text.set()
            await delivered.wait()
            admitted_early = session.admitted.done()
            finish.touch()
            await session.task
    finally:
        resume.set()
        release_text.set()
        finish.touch()
        await driver.stop()

    [answer] = await answered()
    late = [
        (row["operation_id"], row["execution_id"])
        for row in events
        if row.get("payload", {}).get("native", {}).get("content", {}).get("text") == "late A"
    ]
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"arrival-{phase}-{method.split('/')[-1]}.json").write_text(
        json.dumps({"events": events, "admitted_early": admitted_early, "answer": answer}, indent=2)
        + "\n"
    )
    assert late == ([] if phase == "detach" else [("A", result["execution_id"])])
    assert not admitted_early
    if method == "session/request_permission":
        assert answer["outcome"] == {"outcome": "cancelled"}
    else:
        assert answer["error"] and not target.exists()
    assert not any(row["kind"] == "permission" for row in events)
    assert [row["payload"]["text"] for row in events if row["kind"] == "completed"] == ["A", "B"]


async def test_acp_public_reports_and_inflight_previews(bridge, tmp_path, monkeypatch):
    """Failures: token writes, hidden text, partials in pages, tool floods hiding a
    preview, stale previews after completion/resume, paid prompts or wakeups on read.
    A real ACP process waits at two file gates while Bot reads the same delegation.
    """
    from tests.integration.test_delegation_progress_e2e import tasks
    from tests.integration.test_external_agent_delegation import _inputs, _operations

    def chunk(message_id, text, kind="agent_message_chunk", **annotations):
        return {
            "update": {
                "sessionUpdate": kind,
                "messageId": message_id,
                "content": {"type": "text", "text": text, "annotations": annotations},
            }
        }

    def tool(label):
        return {"tool": {"toolCallId": label, "kind": "execute", "title": "private tool"}}

    first, second = tmp_path / "first", tmp_path / "second"
    fragment = "没有消息标识的文字"
    script = [
        chunk("one", "already "),
        tool("interleaved-1"),
        chunk("one", "checked", audience=["user"]),
        tool("interleaved-2"),
        chunk("two", "next"),
        chunk("two", "hidden thought", "agent_thought_chunk"),
        chunk("two", "hidden audience", audience=["assistant"]),
        chunk("two", "hidden user input", "user_message_chunk"),
        chunk("three", "not "),
        chunk("three", "finished"),
        tool("before"),
        *(
            {"update": {"sessionUpdate": "tool_call_update", "toolCallId": f"burst-{n}"}}
            for n in range(12)
        ),
        {"wait": str(first)},
        *({"say": part} for part in fragment),
        tool("after"),
        {"wait": str(second)},
        {"say": "final"},
    ]
    async with (
        connected_acp(bridge, tmp_path, monkeypatch) as (instance, project, trace),
        accepted_work(bridge) as control,
    ):
        parent = control.current["id"]
        started = await control.tool_outcome(
            "start_subtask",
            {
                "goal": json.dumps({"during": script}),
                "executor": {"agent": instance["id"]},
                "cwd": str(project),
            },
            "public-reports",
        )
        assert started.ok, started
        child = started.data["id"]

        async def seen(label):
            async with bridge.database.read_session() as reader:
                return await reader.scalar(
                    select(AgentEventModel.id)
                    .join(
                        AgentOperationModel, AgentOperationModel.id == AgentEventModel.operation_id
                    )
                    .where(
                        AgentOperationModel.work_id == child,
                        func.json_extract(AgentEventModel.payload_json, "$.payload").contains(
                            label
                        ),
                    )
                )

        await until(lambda: seen("burst-11"))
        view = await tasks(control, id=child)
        [listed] = (await tasks(control, parent=parent))["tasks"]
        [prompt] = await _operations(bridge, child)
        reports = view["recent_messages"]
        assert [m["text"] for m in reports] == ["next", "already checked"]
        assert [m["message_id"] for m in reports] == ["two", "one"]
        assert listed["recent_messages"] == reports[:1]
        assert listed["latest_activity"]["kind"] == "tool_call_update"
        preview = view["latest_preview"]
        assert preview == listed["latest_preview"]
        assert preview["text"] == "not finished" and preview["message_id"] == "three"
        for message in [*reports, preview]:
            assert message["operation_id"] == prompt.id
            assert message["execution_id"] == execution_key(
                prompt.session_id, prompt.native_execution_id
            )
        assert "private tool" not in json.dumps([reports, preview, listed["latest_activity"]])
        page = await tasks(control, id=child, view="messages", limit=1)
        tail = await tasks(control, id=child, view="messages", cursor=page["next_cursor"])
        assert page["recent_messages"] + tail["recent_messages"] == reports

        first.touch()
        await until(lambda: seen("after"))
        partial = await tasks(control, id=child)
        assert partial["latest_preview"]["text"] == fragment
        assert "message_id" not in partial["latest_preview"]
        assert partial["recent_messages"] == reports
        assert partial["latest_activity"]["kind"] == "tool_call"
        events = (await tasks(control, id=child, view="timeline", limit=50))["timeline"]["events"]
        assert "hidden" not in json.dumps(events)
        segments = [
            event["payload"][key]["text"]
            for event in reversed(events)
            for key in ("acp_message", "acp_preview")
            if key in event["payload"]
        ]
        # The two previews carry only new text. Once a new ID proves that the
        # interrupted message ended, it appears exactly once in the report page.
        assert segments == [
            "already ",
            "checked",
            "already checked",
            "next",
            "not finished",
            fragment,
        ]
        assert not await _inputs(bridge, parent)
        assert len(traced(trace, "session/prompt")) == 1

        second.touch()
        await until(lambda: seen("final"))
        final = await tasks(control, id=child)
        assert "latest_preview" not in final
        assert final["recent_messages"] == reports
        assert "hidden" not in final["result"]["text"]
        assert "".join(segments[2:]) + "final" in final["result"]["text"]
        assert len(await _inputs(bridge, parent)) == 1

        resumed = await control.tool_outcome(
            "manage_task",
            {
                "action": "resume",
                "id": child,
                "text": json.dumps({"during": [chunk("one", "new"), chunk("two", "done")]}),
            },
            "resume-reports",
        )
        assert resumed.ok
        await until(lambda: seen("newdone"))
        latest = await tasks(control, id=child)
        assert "latest_preview" not in latest
        current = latest["recent_messages"][0]
        assert current["text"] == "new" and current["operation_id"] != prompt.id
        assert current["execution_id"] != preview["execution_id"]
        assert latest["recent_messages"][1:] == reports
        assert len(traced(trace, "session/prompt")) == 2
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / "public-progress.json").write_text(
            json.dumps(
                {
                    "segments": segments,
                    "activity": view["latest_activity"]["kind"],
                    "anonymous_chunks": len(fragment),
                    "new_turn_report": current["text"],
                    "events_before_completion": len(events),
                    "prompts": len(traced(trace, "session/prompt")),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
