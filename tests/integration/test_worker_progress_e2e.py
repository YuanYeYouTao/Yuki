"""Yuki workers report to a parent through the real Main runner, controls and SQLite.

Failure cases before implementation:
* A parent instruction, final result, sibling message or nested report is mistaken
  for the worker's own progress. An ask loses its ID, or consumption hides progress.
* The overview leaks previous messages, unrelated tool output or another person's
  worker activity. Global and plain root lookups acquire a worker's reports.
* Message paging drops or repeats deliveries, uses a step cursor or omits a question.
  Reading changes the inbox. A silent worker loses its latest tool activity.
* Existing steps, completion results or result references disappear.

Run pytest -q tests/integration/test_worker_progress_e2e.py. Synthetic decisions,
redacted evidence in test-results/worker-progress/worker.json.
"""

import json
from pathlib import Path

from tests.integration.test_subagent_common_capabilities import _message_child
from tests.integration.test_work_note_runtime_access_e2e import scripted, tool
from tests.support.canonical_identity import ensure_person
from tests.support.runtime_execution import make_child_executor

from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_source import parse_work_source

OUT = Path(__file__).resolve().parents[2] / "test-results" / "worker-progress"


async def read(control, **arguments):
    result = json.loads(await control.execute("get_tasks", arguments, "read"))
    assert result.get("ok", True), result
    return result


def texts(view):
    return [m["text"] for m in view["recent_messages"]]


async def test_worker_progress_through_main_and_control(database, tmp_path):
    case, repository, root, first = await _message_child(database, tmp_path)
    lease = await repository.acquire(root["conversation_id"], root["generation"])

    async def validate():
        assert await repository.valid(lease)

    parent = WorkControl(
        repository,
        lease,
        root["source_key"],
        parse_work_source(root["source_json"]),
        validate,
        deployment=WorkDeployment(subagents_enabled=True),
        current=root,
    )
    second = json.loads(await parent.execute("start_subtask", {"goal": "silent check"}, "silent"))[
        "id"
    ]
    await parent.execute("message_task", {"id": first, "text": "parent-only"}, "command")
    phase = {"name": "first"}
    scripts = {
        "first": [
            tool("message_task", {"text": "report-1"}, "one"),
            tool("message_task", {"text": "report-2"}, "two"),
            tool("message_task", {"text": "report-3"}, "three"),
            tool("message_task", {"text": "confirm?", "ask": True}, "ask"),
        ],
        "second": [
            tool("set_short_note", {"slot": 1, "text": "internal-only"}, "note"),
            tool("manage_task", {"action": "finish", "result": "done-only"}, "finish"),
        ],
    }
    scripted(case.provider, scripts, phase)
    worker = make_child_executor(
        repository,
        chat=case.chat,
        config=case.chat._runtime_config,
        runner=case.chat.runtime.runner,
        load_tools=case.chat.runtime.runner.main_contract.definitions,
        router=case.env.router,
    )
    assert await worker.run(first) is None
    phase["name"] = "second"
    assert await worker.run(second) is None
    assert not any(scripts.values())
    mail = await repository.pending(lease, work_id=root["id"])
    question = next(
        json.loads(json.loads(row["payload_json"])["text"])
        for row in mail
        if "subagent_question" in row["payload_json"]
    )
    await repository.stage(lease, [m["id"] for m in mail], "read-all")
    await repository.consume(lease, "read-all")

    detail = await read(parent, id=first)
    assert texts(detail) == ["confirm?", "report-3", "report-2"]
    assert detail["status"] == "waiting_parent" and detail["steps"]
    latest = detail["recent_messages"][0]
    assert latest["message_id"] == question["message_id"]
    assert latest["kind"] == "subagent_question"
    assert latest["at"] and latest["cursor"]
    head = await read(parent, id=first, view="messages", limit=2)
    tail = await read(parent, id=first, view="messages", limit=2, cursor=head["next_cursor"])
    assert texts(head) + texts(tail) == ["confirm?", "report-3", "report-2", "report-1"]
    assert not tail.get("next_cursor")

    listing = await read(parent, parent=root["id"], status="all")
    items = {item["id"]: item for item in listing["tasks"]}
    assert texts(items[first]) == ["confirm?"]
    assert texts(items[second]) == []
    assert items[first]["latest_activity"] == detail["latest_activity"]
    silent = await read(parent, id=second)
    assert silent["result"]["text"] == "done-only"
    assert silent["latest_activity"] == items[second]["latest_activity"]
    assert silent["latest_activity"]["at"] and silent["latest_activity"]["kind"]
    assert items[second]["result_ref"]["get_tasks"]["id"] == second
    assert all(tag not in str(listing) for tag in ("parent-only", "internal-only", "done-only"))
    assert "recent_messages" not in await read(parent, id=root["id"])
    assert "confirm?" not in str(await read(parent, status="all"))
    assert await repository.pending(lease, work_id=root["id"]) == []

    async with database.immediate_session() as writer:
        other = await ensure_person(writer, "30002")
    parent.source = parent.source.model_copy(update={"actor_person_id": other})
    denied = await read(parent, id=first)
    assert denied["progress_available"] is False
    others = await read(parent, parent=root["id"], status="all")
    for item in [denied, *others["tasks"]]:
        assert "recent_messages" not in item and "latest_activity" not in item
    await repository.release(lease)

    OUT.mkdir(parents=True, exist_ok=True)
    facts = {
        "default": texts(detail),
        "pages": [texts(head), texts(tail)],
        "children": [texts(items[first]), texts(items[second])],
        "silent_activity": silent["latest_activity"]["kind"],
        "other_person_progress": denied["progress_available"],
    }
    (OUT / "worker.json").write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n")
