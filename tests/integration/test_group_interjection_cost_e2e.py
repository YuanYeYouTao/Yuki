"""A group report, an aside and a real completion routed from a fake Manager.

Failure cases specified before the replay:
* A group read or command creates an independent goal, or an aside steals the
  original operation. The report or the explicit answer vanishes or repeats.
* An answered aside plus a subsequent normal final queues a paid follow-up.
  A command notification racing the final wakes the completed root again.
* A shortcut skips the final, hides an active run, loses its receipt or counts
  fewer requests than the provider received.

Run pytest -q tests/integration/test_group_interjection_cost_e2e.py.
Artifacts: test-results/group-interjection-cost/{read,final}.json.
"""

import asyncio
import json
from pathlib import Path

import pytest
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_foreground_exec_handover_e2e import Device, Lab, _open_events, complete

from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work


def _write(case, report):
    path = Path("test-results/group-interjection-cost") / f"{case}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("case", ["read", "final"])
async def test_group_interjection_cost(database, tmp_path, monkeypatch, case):
    command = "fixture-report"
    device = Device(monkeypatch, {command: ["running"]})
    last = "归档完成。" if case == "read" else "正在归档。"
    lines = ["两份清单，先发第一份。", "第二份也发好了。", "周五。", last]

    def respond(request):
        call = scene._call
        match len(provider.entered):
            case 1:
                return call("run_command", {"command": command}, "archive")
            case 2 | 3 as n:
                return call("send", {"text": lines[n - 2]}, f"part-{n - 1}")
            case 4:
                return call("read_chat", {"limit": 2}, "lookup")
            case 5:
                (aside,) = _open_events(request)
                return call("send", {"reply_to": aside, "text": lines[2]}, "answer")
            case 6:
                return call("read_command", {"id": run["run_id"]}, "check")
            case 7:
                assert ("written #1" in scene._plain(request)) == (case == "read")
                return call("send", {"text": lines[3]}, "report")
            case _:
                return "done"

    pause = 6 if case == "read" else 8
    provider = scene.ScriptedProvider(respond, pauses={4, pause})
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)
    lab = Lab("report", database, env, harness, chat, settings, provider, device)
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(lab.send("main", "先启动归档，再发一下两份清单。", scene._group))
        await provider.wait(4)
        (run,) = device.by_command(command)
        aside = await lab.send("aside", "顺便问下周几交？", scene._group)
        assert aside.reason == "work_input_queued"
        provider.release[4].set()
        await provider.wait(pause)
        await complete(database, device, run["run_id"])
        provider.release[pause].set()

    paid = len(provider.entered)
    (before,) = await scene._rows(database, work)
    await WorkRepository(database).route_child_completion(run["request_id"])
    await lab.drain()
    (after,) = await scene._rows(database, work)
    (mail,) = await scene._rows(database, inputs, inputs.c.event_id == lab.events["aside"])
    (notice,) = await scene._rows(database, inputs, inputs.c.kind == "completion")
    facts = await lab.facts()
    report = {
        "before": before["state"],
        "after": after["state"],
        "paid": paid,
        "extra_requests": len(provider.entered) - paid,
        "metered": after["model_requests"],
        "aside": mail["disposition"],
        "completion": notice["state"],
        "deliveries": [r["text"] for r in facts["replies"]],
        "dispatches": [d["tool"] for d in facts["dispatches"]],
        "writes": facts["writes"],
    }
    _write(case, report)
    assert not after["goal"] and before["id"] == after["id"] == mail["work_id"] == notice["work_id"]
    assert notice["source_key"] == f"completion:{run['request_id']}"
    assert mail["disposition"] == "answered" and report["deliveries"] == lines
    assert facts["execs"] == facts["writes"] == {command: 1}
    assert len(facts["dispatches"]) == 7
    assert all(d["state"] == "accepted" and d["outcome"]["ok"] for d in facts["dispatches"])
    assert mail["effect_key"] in {
        d["effect_key"] for d in facts["dispatches"] if d["tool"] == "send"
    }
    assert before["state"] == after["state"] == "completed", report
    assert paid == len(provider.entered) == after["model_requests"] == 8, report
