"""#1024. See docs/history/2026-12/phase3-wait.md for the failure matrix.

The first scene restarts the chat processor and lets another administrator use the
original command. The remaining scenes vary the order at real SQLite commit boundaries.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_foreground_e2e import _drain, _reopen
from tests.integration.test_work_receipt_wait_e2e import quoted
from tests.integration.test_work_reply_ownership_e2e import (
    _control,
    _event,
    _match,
    _question,
    _scope,
)
from tests.integration.test_work_wake_facts_e2e import _signals
from tests.support.canonical_identity import ensure_space
from tests.support.manage_scene import ManageScene

from yuki.client_api.responses import WorkWait
from yuki.client_api.work_projection import wait_view
from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel
from yuki.persistence.people_repository import GroupSettingsRepository
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits


@pytest.fixture
def evidence(request):
    output = Path(__file__).resolve().parents[2] / "test-results" / "space-wait"
    output.mkdir(parents=True, exist_ok=True)
    facts = {}
    yield facts
    (output / f"{request.node.name}.json").write_text(
        json.dumps(facts, sort_keys=True, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


async def targets(database, person, *, privileged=True):
    async with database.immediate_session() as writer:
        actor = await writer.get(CanonicalPersonModel, person)
        actor.is_superuser = privileged
        return [
            await ensure_space(writer, number, name="同名群", enabled=False)
            for number in ["20031", "20032"]
        ]


def condition(target):
    return {"space": {"id": target, "enabled": True}}


@pytest.mark.parametrize("concurrent_reply", [False, True])
async def test_enable_elsewhere_after_restart(database, tmp_path, evidence, concurrent_reply):
    goal = "等指定群恢复，若别人已启用便不用再开"
    calls = []

    def respond(request):
        if not calls:
            calls.append("accept")
            return scene._call("manage_task", {"action": "start", "goal": goal}, "start")
        if calls == ["accept"]:
            calls.append("ask")
            return scene._call("send", {"text": "打开后回复这里也行"}, "ask")
        if calls[-1] == "ask":
            calls.append("wait")
            question = scene._tool_results(request)["ask"]["event_id"]
            args = {"for": [condition(target), {"question_event_id": question}]}
            return scene._call("wait", args, "wait")
        if provider.ownership[-1] is None:
            calls.append("answer")
            return ""
        calls.append("review")
        return scene._call("manage_task", {"action": "finish", "result": "已启用"}, "done")

    provider = scene.ScriptedProvider(respond)
    env, harness, _, settings = await scene._private_scene(database, tmp_path, provider)
    target, other = await targets(database, env.person)
    request = replace(
        scene._private(env, goal, "source"), segments=({"type": "text", "data": {"text": goal}},)
    )
    await harness.processor.handle(request, MemorySender())
    [root] = await scene._rows(database, work)
    evidence.update(source="private administrator", calls=calls, initial=root["state"])
    assert root["state"] == "waiting_external", scene._tool_results(provider.entered[-1])
    async with database.read_session() as reader:
        summary = WorkWait.model_validate(await wait_view(reader, root["id"])).model_dump()
        assert target not in str(summary)
        assert [c["kind"] for c in summary["conditions"]] == ["space", "question"]
        evidence["client"] = summary["conditions"]
    (tmp_path / "other").mkdir()
    async with ManageScene(database, tmp_path / "other") as operator:
        assert operator.owner != env.person
        for identity in (other, target):
            await operator.admin(f"group {identity} enable")
            async with database.read_session() as reader:
                space = await reader.get(CanonicalSpaceModel, identity)
                assert space.enabled
                revision = space.revision
            state = (await WorkRepository(database).get(root["id"]))["state"]
            evidence.setdefault("events", []).append(
                {"target": identity == target, "enabled": True, "revision": revision, "work": state}
            )
            assert state == ("queued" if identity == target else "waiting_external")
    new, router = _reopen(database, settings, provider, env)
    if concurrent_reply:
        answer = "其他人已经打开了"
        event = scene._private(env, answer, "late-answer")
        sent = scene._tool_results(provider.entered[2])["ask"]["event_id"]
        await new.processor.handle(await quoted(database, event, sent), MemorySender())
    await _drain(database, new, router)
    await _drain(database, new, router)
    [finished] = await scene._rows(database, work)
    [binding] = await scene._rows(database, waits)
    review = calls.index("review")
    [signal] = _signals(provider.entered[review])
    if concurrent_reply:
        assert answer in scene._plain(provider.entered[review])
        evidence["reply_visible"] = True
    [match] = [entry for entry in signal["conditions"] if entry["matched"]]
    assert target == match["space_id"] and match["matched"]["revision"] == revision
    signals = [
        row for row in await scene._rows(database, inputs) if row["source_key"].startswith("wait:")
    ]
    evidence.update(
        same_work=finished["id"] == root["id"] == binding["work_id"] == provider.ownership[review],
        signal=match["matched"],
        consumed=[row["state"] for row in signals],
        wait=binding["status"],
        final=finished["state"],
    )
    assert evidence["same_work"] and evidence["consumed"] == ["consumed"]
    assert [call for call in calls if call != "answer"] == ["accept", "ask", "wait", "review"]
    assert binding["status"] == "delivered" and finished["state"] == "completed"
    assert finished["model_requests"] > root["model_requests"]
    async with database.read_session() as reader:
        assert (await reader.get(CanonicalSpaceModel, target)).revision == revision


async def test_original_group_recovery(database, tmp_path, evidence):
    async with ManageScene(database, tmp_path) as operator:
        await operator.deliver(operator.event("/ai off", group=True))
        scope = await _scope(database, "qq")
        event = await _event(database, scope, "request")
        async with database.immediate_session() as writer:
            assert not (await writer.get(CanonicalSpaceModel, operator.space)).enabled
            (await writer.get(CanonicalPersonModel, event.author_person_id)).is_superuser = True
        repo = WorkRepository(database)
        control = await _control(repo, event, "restore")
        owner = control.current["id"]
        try:
            result = await control.tool_outcome(
                "wait", {"for": [condition(operator.space)]}, "register"
            )
            assert result.ok, result
            await control.settle(pending_inputs=False)
        finally:
            await repo.release(control.lease)
        assert (await repo.get(owner))["state"] == "waiting_external"
        await operator.deliver(operator.event("/ai on", group=True))
        async with database.read_session() as reader:
            group = await reader.get(CanonicalSpaceModel, operator.space)
            assert group.enabled
        wait = await WorkWaitRepository(repo).describe(owner)
        evidence.update(
            receipts=[
                r.status
                for r in await operator.receipts()
                if r.result_resource_id == operator.space
            ],
            revision=group.revision,
            state=(await repo.get(owner))["state"],
            wait=wait["status"],
            signal=wait["conditions"][0]["matched"],
        )
        assert evidence["receipts"] == ["succeeded", "succeeded"]
        assert evidence["wait"] == "delivered" and evidence["state"] == "queued"
        assert evidence["signal"] == {"kind": "space", "revision": group.revision}
        assert (
            len(
                [
                    r
                    for r in await scene._rows(database, inputs)
                    if r["source_key"].startswith("wait:")
                ]
            )
            == 1
        )


@pytest.mark.parametrize(
    "case",
    [
        "prior",
        "arming",
        "no-target",
        "unknown",
        "member",
        "revoked",
        "paused",
        "cancelled",
        "reply-first",
        "both",
        "rollback",
    ],
)
async def test_space_and_question(database, case, evidence):
    scope = await _scope(database, "qq")
    event = await _event(database, scope, "request")
    target, other = await targets(database, event.author_person_id, privileged=case != "member")
    repo = WorkRepository(database)
    control = await _control(repo, event, "restore")
    owner = control.current["id"]
    question = await _question(control, scope, "restore")
    conditions = [{"question_event_id": question}]
    if case != "no-target":
        conditions.append(condition("同名群" if case == "unknown" else target))
    settings = GroupSettingsRepository(database)
    timeline = evidence["timeline"] = []

    async def record(step):
        wait = await WorkWaitRepository(repo).describe(owner)
        timeline.append(
            {
                "step": step,
                "state": (await repo.get(owner))["state"],
                "wait": wait["status"] if wait else None,
                "matched": [c["kind"] for c in wait["conditions"] if c["matched"]] if wait else [],
            }
        )

    try:
        if case == "prior":
            await settings.set_enabled(target, True)
        result = await control.tool_outcome(
            "wait", {"for": conditions, "all": case == "both"}, "register"
        )
        evidence["error"] = result.error_code
        await record("registered")
        if case in {"member", "unknown"}:
            assert result.error_code == "wait_space_unavailable" and not timeline[-1]["wait"]
            return
        assert result.ok, result
        if case == "arming":
            await settings.set_enabled(target, True)
        await control.settle(pending_inputs=False)
    finally:
        await repo.release(control.lease)
    await record("settled")
    if case in {"paused", "cancelled"}:
        revision = (await repo.get(owner))["revision"]
        async with database.immediate_session() as writer:
            await manage_work(writer, owner, revision, "pause" if case == "paused" else "cancel")
    if case == "revoked":
        async with database.immediate_session() as writer:
            (await writer.get(CanonicalPersonModel, event.author_person_id)).is_superuser = False
    if case == "reply-first":
        assert await _match(repo, await _event(database, scope, "answer", quote=question))
        await record("answer")
    await settings.set_enabled(other, True)
    await settings.set_autonomous_enabled(target, False)
    if case == "rollback":
        with pytest.raises(RuntimeError):
            async with database.immediate_session() as writer:
                await settings.set_enabled(target, True, session=writer)
                raise RuntimeError("abort")
    await record("unrelated")
    assert timeline[-1]["matched"] == (
        ["space"] if case in {"prior", "arming"} else ["question"] if case == "reply-first" else []
    )
    await settings.set_enabled(target, True)
    await settings.set_enabled(target, True)
    await record("open twice")
    if case in {"no-target", "revoked", "both"}:
        assert timeline[-1]["wait"] == "active"
        assert await _match(repo, await _event(database, scope, "answer", quote=question))
        await record("answer")
    current = timeline[-1]
    if case == "cancelled":
        assert current["state"] == "cancelled" and not current["matched"]
        return
    assert current["wait"] == "delivered"
    if case in {"reply-first", "no-target", "revoked"}:
        assert current["matched"] == ["question"]
    elif case == "both":
        assert current["matched"] == ["question", "space"]
    else:
        assert current["matched"] == ["space"]
    assert current["state"] == ("suspended" if case == "paused" else "queued")
    async with database.read_session() as reader:
        payloads = await reader.scalars(
            select(inputs.c.payload_json).where(inputs.c.work_id == owner)
        )
        entries = [json.loads(payload) for payload in payloads]
        evidence["deliveries"] = [
            "signal" if item.get("signal") else "answer"
            for item in entries
            if item.get("signal") or item.get("question_event_id") == question
        ]
        # An explicit answer has its own input. A mixed wait also carries the condition match.
        assert evidence["deliveries"].count("answer") == int("question" in current["matched"])
        assert evidence["deliveries"].count("signal") == int(case != "no-target")
