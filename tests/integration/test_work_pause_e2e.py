"""Pause failures to reproduce before changing Work lifecycle code.

P1  Pausing the current Work falls through to finish. A leased Yuki child
    can still dispatch and a resumed parent loses its original trace or budget.
P2  A targeted pause cancels, detaches or silently restarts an external process.
    A permission arriving during the pause must remain answerable on resume.
P3  A late completion while the parent is paused either loses the original
    active wait, revives the parent, or is delivered twice after resume.
P4  One Yuki child pauses, receives new input and starts running by itself.
    Other children must keep their leases. An explicit resume unblocks the
    paused child's queued input, not an archived or cancelled child.
P5  Pausing a parent implicitly resumes a child the user paused separately.
P6  Pausing an observation must not cancel/own the user's actual native session.

Use the real Work tools, SQLite and a TLS protocol-5 peer. A paused Yuki
execution keeps native actions already in flight. No native pause is claimed.
"""

from dataclasses import replace

from sqlalchemy import select
from tests.integration.test_delegation_ownership_e2e import commands, wait_on
from tests.integration.test_delegation_ownership_e2e import evidence as evidence
from tests.integration.test_delegation_ownership_e2e import peer as peer
from tests.integration.test_external_agent_bridge import accepted_work, directory, receipt, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs, _row, _start

from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits


async def manage(control, action, identity=None, key=None):
    args = {"action": action, **({"id": identity} if identity else {})}
    result = await control.tool_outcome("manage_task", args, key or action)
    assert result.ok, result
    return result.data


async def child_of(control, key):
    control.deployment = replace(control.deployment, subagents_enabled=True)
    result = await _start(control, key)
    assert result.ok, result
    return result.data["id"]


async def test_self_pause_stops_yuki_subtree_until_resume(bridge, evidence):
    async with accepted_work(bridge) as control:
        root = control.current["id"]
        repo = SubagentRepository(control.repository)
        active = await child_of(control, "active")
        separate = await child_of(control, "other")
        leased = await repo.acquire(active)
        assert leased is not None
        await manage(control, "pause", separate, "separate-pause")
        await manage(control, "pause")
        await control.settle(pending_inputs=False)
        row = await _row(bridge, root)
        evidence.update(root=row["state"], active_lease=await control.repository.valid(leased))
        assert evidence == {"root": "suspended", "active_lease": False}
        assert await repo.acquire(active) is None
    async with accepted_work(bridge) as manager:
        await manage(manager, "resume", root)
        resumed = await _row(bridge, root)
        assert resumed["state"] == "queued"
        assert row["source_json"] == resumed["source_json"]
        assert row["model_requests"] == resumed["model_requests"]
        assert await repo.acquire(active)
        assert await repo.acquire(separate) is None
        evidence.update(resumed=resumed["state"], separate=(await _row(bridge, separate))["state"])


async def test_manager_pauses_only_one_yuki_child(bridge, evidence):
    async with accepted_work(bridge) as control:
        repo = SubagentRepository(control.repository)
        left, right = await child_of(control, "left"), await child_of(control, "right")
        keep = await repo.acquire(right)
        assert keep is not None
        assert (await manage(control, "pause", left))["state"] == "suspended"
        message = await control.tool_outcome(
            "message_task", {"id": left, "text": "One more detail"}, "later"
        )
        assert message.ok, message
        evidence.update(
            sibling=await control.repository.valid(keep),
            paused=(await _row(bridge, left))["state"],
            inbox=[item["state"] for item in await _inputs(bridge, left)],
        )
        assert evidence == {"sibling": True, "paused": "suspended", "inbox": ["pending"]}
        assert await repo.acquire(left) is None
        await manage(control, "resume", left)
        assert await repo.acquire(left)
        assert await control.repository.valid(keep)


async def test_paused_parent_gets_original_wait_once_without_revival(bridge, peer, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        child, first = await _delegate(bridge, control, instance, session)
        root = control.current["id"]
        await wait_on(control, child)
    async with accepted_work(bridge) as manager:
        await manage(manager, "pause", root)
        await peer.event(first.id, "completed", {"status": "completed"})
        await settled(bridge)
        repository = WorkWaitRepository(manager.repository)
        evidence.update(
            deliveries=[await repository.deliver_due(), await repository.deliver_due()],
            parent=(await _row(bridge, root))["state"],
            child=(await _row(bridge, child))["state"],
            cancels=len(commands(peer, "cancel")),
        )
        assert evidence == {
            "deliveries": [1, 0],
            "parent": "suspended",
            "child": "completed",
            "cancels": 0,
        }
        await manage(manager, "resume", root)
        async with bridge.database.read_session() as reader:
            evidence["wait"] = await reader.scalar(
                select(waits.c.status).where(waits.c.work_id == root)
            )
        assert evidence["wait"] == "delivered"
        assert (await _row(bridge, root))["state"] == "queued"


async def test_external_pause_keeps_original_run_and_question(bridge, peer, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        child, first = await _delegate(bridge, control, instance, session)
        paused = await manage(control, "pause", child)
        assert paused["state"] == "suspended"
        assert paused["native_pending"] is True
        await peer.event(first.id, "permission", {"native_request_id": 3, "tool": "Read"})
        await settled(bridge)
        assert (await _row(bridge, child))["state"] == "suspended"
        assert (await receipt(bridge, first.id))["pending"]
        resumed = await manage(control, "resume", child)
        [waiting] = resumed["remaining"]
        assert waiting["tool"] == "Read"
        answer = await control.tool_outcome(
            "message_task",
            {"id": child, "reply_to": waiting["permission_id"], "answer": "deny"},
            "respond",
        )
        assert answer.ok, answer
        await settled(bridge)
        await peer.event(first.id, "completed", {"status": "completed"})
        evidence.update(
            paused=paused["state"],
            resumed=resumed["state"],
            final=(await _row(bridge, child))["state"],
            writes=[item["action"] for item in peer.commands if item["action"] != "list"],
        )
        assert evidence["writes"] == ["prompt", "respond"]
        assert evidence["final"] == "completed"


async def test_pause_observation_preserves_watch(bridge, peer, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        result = await _start(
            control, executor={"agent": instance}, session=session, relationship="observe"
        )
        assert result.ok, result
        await settled(bridge)
        record = result.data["id"]
        suspended = await manage(control, "pause", record)
        resumed = await manage(control, "resume", record)
        await settled(bridge)
        evidence.update(
            suspended=suspended["state"],
            resumed=resumed["state"],
            writes=[item["action"] for item in peer.commands if item["action"] != "list"],
        )
        assert evidence == {
            "suspended": "suspended",
            "resumed": "waiting_external",
            "writes": ["watch"],
        }
