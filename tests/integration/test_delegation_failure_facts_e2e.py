"""#1027. Check what the first parent request can see without reading native history.

Failure matrix and replay boundaries are in docs/history/2026-12/phase1-delegation.md.
The socket double supplies protocol-5 facts. The parent decisions are scripted.
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from tests.integration import test_delegation_result_review_e2e, test_unread_subtask_result_e2e
from tests.integration.test_delegation_next_result_e2e import Device
from tests.integration.test_delegation_result_review_e2e import notices, tasks, write
from tests.integration.test_execution_continuity_e2e import _plain
from tests.integration.test_external_agent_bridge import accepted_work, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs
from tests.integration.test_shared_agent_retire_e2e import shared as shared
from tests.integration.test_shared_local_agent_e2e import _prompt, _start, _work
from tests.integration.test_unread_subtask_result_e2e import _quiet, finish
from tests.integration.test_unread_subtask_result_e2e import stage as stage

from yuki.external_agents.sharing import AgentShares

PRIVATE = "Private hint about an account, back on Jan 5 5:49 PM"
LIMIT = {"codexErrorInfo": "usageLimitExceeded"}


@pytest.fixture(autouse=True)
def failure_artifacts(monkeypatch):
    """Keep this suite separate from the counted artifacts of the original fixtures."""
    output = test_delegation_result_review_e2e.OUT / "failures"
    monkeypatch.setattr(test_delegation_result_review_e2e, "OUT", output)
    monkeypatch.setattr(test_unread_subtask_result_e2e, "ARTIFACT", output)


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        ({"error": {**LIMIT, "message": PRIVATE}}, LIMIT),
        (
            {"error": {"codexErrorInfo": {"httpConnectionFailed": {"details": PRIVATE}}}},
            {"codexErrorInfo": "httpConnectionFailed"},
        ),
        ({"error": {"code": -32600, "message": PRIVATE}}, {"code": -32600}),
        (
            {"subtype": "error_during_execution", "errors": [PRIVATE]},
            {"subtype": "error_during_execution"},
        ),
        ({"error": {"message": PRIVATE}}, None),
        ({}, None),
    ],
    ids=["limit", "tagged", "numeric", "subtype", "hint", "status"],
)
async def test_failed_delegation_first_request(stage, facts, expected):
    s = stage

    async def park():
        return "wait", {"for": [{"run": s.provider.results["A"]["id"]}]}, "park"

    await s.open("A", end=park)
    event = await s.peer.fact(s.ops["A"], "completed", {"status": "failed", "text": "", **facts})
    s.assemble()  # Fresh application and scheduler over the committed result.
    await s.peer.replay(event)
    assert await s.tick("result") == 1
    before = len(s.provider.entered)
    child = s.labels["A"]
    s.provider.steps = [
        [
            ("get_tasks", {"id": child}, "one"),
            ("get_tasks", {"parent": s.labels["P"], "status": "all"}, "listed"),
        ],
        ("get_tasks", {"id": child, "view": "timeline"}, "history"),
        finish("end"),
    ]
    await s.drain("inspect")
    (notice,) = await s.cards("A")
    card = json.loads(json.loads(notice)["text"])
    first = _plain(s.provider.entered[before])
    one = s.provider.results["one"]
    (listed,) = s.provider.results["listed"]["tasks"]
    (native,) = [e for e in s.provider.results["history"]["timeline"]["events"] if e.get("result")]
    summary = json.loads(one["result"]["text"])
    seen = s.check(
        "error",
        {
            "notification": card.get("native_error"),
            "single": summary.get("native_error"),
            "directory": listed.get("native_error"),
        },
    )
    assert s.check("first_request_has_notice", notice in first)
    assert s.check("same_operation", card["operation_id"] == native["operation_id"] == s.ops["A"])
    assert s.check("original_payload", native["payload"] == event["payload"])
    assert (
        s.check("revision", listed["result_ref"]["revision"])
        == (await notices(s.bridge, s.labels["P"], child))[0]
    )
    assert s.check("prompts", sum(c["action"] == "prompt" for c in s.peer.commands)) == 1
    assert PRIVATE not in first and PRIVATE not in json.dumps([one, listed])
    assert one["reason"] == listed["reason"] == "native_failed"
    await _quiet(s)
    assert seen == dict.fromkeys(seen, expected)


async def test_new_failed_run_and_late_original_keep_their_own_error(bridge):
    peer = await Device(bridge, followup=False).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            root = control.current["id"]
            child, first = await _delegate(bridge, control, instance, cwd="/work")

            async def current(key):
                page = await tasks(control, {"parent": root, "status": "all"}, key)
                (entry,) = page["tasks"]
                return entry.get("native_error")

            await peer.fact(first.id, "completed", {"status": "failed", "error": LIMIT})
            prior = await current("before")
            resumed = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": child, "text": "继续"}, "again"
            )
            assert resumed.ok
            await settled(bridge)
            running = await current("resumed")
            prompts = [c["id"] for c in peer.commands if c["action"] == "prompt"]
            second = prompts[-1]
            await peer.fact(second, "completed", {"status": "failed", "error": {"code": 77}})
            await peer.fact(first.id, "completed", {"status": "failed", "error": {"code": 88}})
            after = await current("after")
            single = await tasks(control, {"id": child}, "one")
            card = json.loads(single["result"]["text"])
            published = await notices(bridge, root, child)
            write(
                "failure-revision",
                {
                    "before": prior,
                    "during": running,
                    "after": after,
                    "published": published,
                    "prompts": len(prompts),
                    "new_operation": second != first.id,
                    "current_card": card["operation_id"] == second,
                },
                {},
            )
            assert len(published) == len(prompts) == 2 and first.id != second
            assert card["operation_id"] == second
            assert prior == LIMIT and running is None
            assert after == card["native_error"] == {"code": 77}
    finally:
        await peer.close()


async def test_revoked_share_withholds_the_late_failure(shared):
    bridge, box, grantee, grant, entry = shared
    async with _work(bridge, grantee, entry) as control:
        started = await _start(control, "shared", grant)
        child = started.data["id"]
        operation = await _prompt(bridge, child)
        await AgentShares(bridge.service).revoke(bridge.env.person, grant, str(uuid4()), stop=False)
        await box.event(
            operation.id, "completed", {"status": "failed", "error": {**LIMIT, "message": PRIVATE}}
        )
        parent = control.current["id"]
        messages = [i["payload_json"] for i in await _inputs(bridge, parent)]
        one = await tasks(control, {"id": child}, "one")
        listing = await tasks(control, {"parent": parent, "status": "all"}, "all")
        history = await tasks(control, {"id": child, "view": "timeline"}, "history")
        visible = json.dumps([messages, one, listing, history])
        check = {
            "withheld": json.loads(one["result"]["text"]).get("withheld"),
            "type_visible": LIMIT["codexErrorInfo"] in visible,
            "text_visible": PRIVATE in visible,
        }
        write("failure-revoked", check, {})
        assert check == {"withheld": "share_revoked", "type_visible": False, "text_visible": False}


async def test_immediate_refusal_is_an_error_of_the_owners_operation(bridge):
    from tests.integration.test_work_reply_ownership_e2e import _control, _event, _scope

    from yuki.runtime.work_repository import WorkRepository

    peer = await Device(bridge).start()
    try:
        instance, _ = await directory(bridge)
        peer.fail["prompt"] = {"code": "native_error", "message": PRIVATE}
        async with accepted_work(bridge) as control:
            root = control.current["id"]
            record, op = await _delegate(bridge, control, instance, cwd="/project")
            single = await tasks(control, {"id": record}, "one")
            owner_view = await tasks(control, {"parent": root, "status": "all"}, "all")
            (item,) = owner_view["tasks"]
            card = json.loads(single["result"]["text"])
            assert card["operation_id"] == op.id
            assert PRIVATE not in json.dumps([card, item])
        repository = WorkRepository(bridge.database)
        event = await _event(bridge.database, await _scope(bridge.database, "telegram"), "other")
        outsider = await _control(repository, event, "other", start=False)
        try:
            directory_only = await tasks(outsider, {"parent": root, "status": "all"}, "inspect")
            (other,) = directory_only["tasks"]
            assert other["id"] == record
        finally:
            await repository.release(outsider.lease)
        observed = {
            "issued": len([c for c in peer.commands if c["action"] == "prompt"]),
            "authorized": [card.get("native_error"), item.get("native_error")],
            "directory_only": other.get("native_error"),
        }
        write("failure-refusal", observed, {})
        assert observed == {
            "issued": 1,
            "authorized": [{"code": "native_error"}] * 2,
            "directory_only": None,
        }
    finally:
        await peer.close()
