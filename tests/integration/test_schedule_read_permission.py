"""#885: a refused schedule read says what was refused, and never calls it a change.

Failure cases written before the change:

1. A non-creator reading ``get_schedules(id=…)`` or its history is told it "cannot
   modify" the task although it requested no write (the observed defect).
2. The read refusal does not tell the caller which part is still readable (the summary
   directory) and the caller retries the same read or assumes the task is gone.
3. The fix widens reads: a non-creator receives the goal, trigger detail or run results.
4. The refusal text leaks the hidden goal or run results.
5. A refused read or write leaves a side effect: status, version, run count or
   run history changes.
6. Writes by a non-creator stop being refused, or their refusal no longer says that
   nothing was changed.
7. Creator and superuser lose list, detail, history or lifecycle access.

Real AutomationService, repository and the Main tool entry (``AutomationToolService``)
on one SQLite database. Evidence: test-results/tool-result-delivery/<nodeid hash>/.
"""

import json
from dataclasses import replace

from tests.support.automation_unified_delivery_helpers import setup_run
from tests.support.canonical_identity import ensure_person

from yuki.identity.db_models import CanonicalPersonModel
from yuki.services.agent_tools import ToolRuntime

_WRITES = (
    {"action": "pause"},
    {"action": "resume"},
    {"action": "cancel"},
    {"action": "run_now"},
    {
        "action": "update",
        "goal": "OUTSIDER_GOAL",
        "trigger": {"type": "after", "seconds": 600},
    },
)


async def test_schedule_reads_and_writes_by_creator_member_and_superuser(
    database, tmp_path, tool_delivery_evidence
):
    _, evidence = tool_delivery_evidence
    case = await setup_run(
        database,
        tmp_path,
        mode="silent",
        goal="PRIVATE_SCHEDULE_GOAL",
        trigger={"type": "interval", "seconds": 60},
    )
    case.clock.advance(61)
    assert await case.dispatch() is not None
    tools = case.chat._automation_tools
    async with database.immediate_session() as session:
        member = await ensure_person(session, "member-reader")
        admin = await ensure_person(session, "admin-reader")
        (await session.get(CanonicalPersonModel, admin)).is_superuser = True

    def runtime(person, user_id, label):
        actor = replace(
            case.actor, person_id=person, user_id=user_id, event_id=None, execution_id=label
        )
        return ToolRuntime(
            inbound=None,
            actor_context=actor,
            execution_id=label,
            conversation_id=case.actor.conversation_id,
            conversation_key=case.actor.conversation_id,
        )

    principals = {
        "creator": runtime(case.actor.person_id, case.actor.user_id, "creator"),
        "member": runtime(member, "member-reader", "member"),
        "superuser": runtime(admin, "admin-reader", "superuser"),
    }
    replies: dict[str, dict] = {}
    evidence["replies"] = replies
    identifier = case.row.id

    async def state():
        row = await case.repository.get(identifier)
        runs = await case.repository.run_history(identifier)
        return (row.status, row.version_id, row.run_count, [run.id for run in runs])

    async def call(who, tool, label, **arguments):
        result = await tools.execute(tool, json.dumps(arguments), principals[who])
        replies[f"{who}:{label}"] = result.model_payload()
        return result

    original = await state()
    evidence["original_state"] = str(original)
    # 2/3: every principal sees the same summary directory, without the goal.
    for who in principals:
        listed = await call(who, "get_schedules", "list")
        assert listed.ok and [row["id"] for row in listed.data["schedules"]] == [identifier]
        assert "PRIVATE_SCHEDULE_GOAL" not in json.dumps(listed.model_payload())

    # 1/2/3/4: the member's detail and history reads are refused as reads.
    for label, arguments in (
        ("get", {"id": identifier}),
        ("history", {"id": identifier, "history": True}),
    ):
        refused = await call("member", "get_schedules", label, **arguments)
        payload = json.dumps(refused.model_payload(), ensure_ascii=False)
        assert not refused.ok and refused.error_code == "permission_denied"
        assert "修改" not in payload, payload
        assert "摘要" in payload and "创建者" in payload, payload
        assert "PRIVATE_SCHEDULE_GOAL" not in payload
        assert refused.data is None
    assert await state() == original

    # 5/6: the member's writes are refused, said to change nothing, and change nothing.
    for arguments in _WRITES:
        refused = await call(
            "member", "manage_schedule", arguments["action"], id=identifier, **arguments
        )
        payload = json.dumps(refused.model_payload(), ensure_ascii=False)
        assert not refused.ok and refused.error_code == "permission_denied", payload
        assert "未改动" in payload, payload
        assert "PRIVATE_SCHEDULE_GOAL" not in payload
        assert await state() == original

    # 7: creator and superuser keep detail, history and lifecycle access.
    for who in ("creator", "superuser"):
        detail = await call(who, "get_schedules", "get", id=identifier)
        assert detail.ok and detail.data["goal"] == "PRIVATE_SCHEDULE_GOAL"
        history = await call(who, "get_schedules", "history", id=identifier, history=True)
        assert history.ok and len(history.data["runs"]) == 1
        paused = await call(who, "manage_schedule", "pause", action="pause", id=identifier)
        assert paused.ok, paused.model_payload()
        resumed = await call(who, "manage_schedule", "resume", action="resume", id=identifier)
        assert resumed.ok, resumed.model_payload()
    assert not any(action.startswith("send_") for action, _ in case.env.bot.calls[1:])
