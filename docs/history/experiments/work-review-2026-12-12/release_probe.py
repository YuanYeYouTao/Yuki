"""#645 release order and session reuse, isolated SQLite and a protocol-5 peer.

Failure cases to check first:

* After both D1 detachments and then takeover by D2, a new unowned request
  must reach the new holder as deny-only. D1 must not answer automatically.
* D2 takes over the same session while D1 is completed but not yet released.
  D1 releases only its own operations. Does that release retake the session?
* Interrupt D1's release between its two detach registrations, let D2 take
  over, then continue the same release key. A later detach of the first
  delegation must not reinstate that delegation's authority over the session.
* Compare an ordinary request bound to D2 with a separate session-level
  unowned event. Check actual outbound commands, original target identities,
  recorded reply ownership, and duplicate delivery of the session-level event.
* Distinguish an interrupted controller call from real restart recovery, and
  simulated unowned metadata from a live driver's decision to send such data.

The bridge uses actual WorkControl, the server and loopback TLS WebSockets.
No SQL rows are manually inserted or backdated. No real device or model runs.
"""

import json
import os
from pathlib import Path

import pytest
from tests.integration.test_delegation_resume_parent_e2e import _accept_complete, _prompt
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs
from tests.integration.test_external_agent_release_settlement import _attempts, _responds
from tests.integration.test_external_agent_review_fixes import _texts, _unowned

from yuki.external_agents.delegation import Delegations, last_holder, release_in_effect

OUTPUT = Path(__file__).with_name("release.json")
CASES = ("after_both", "between_detaches", "before_both")


@pytest.fixture(scope="module")
def evidence():
    cases = {}
    yield cases
    if cases.keys() == set(CASES):
        data = json.dumps(cases, indent=2, sort_keys=True) + "\n"
        if os.environ.get("RECORD_RELEASE_PROBE") == "1":
            OUTPUT.write_text(data, encoding="utf-8")
        assert OUTPUT.read_text(encoding="utf-8") == data


@pytest.fixture
async def device(bridge):
    peer = await NativeComputer(bridge).start()
    try:
        yield peer
    finally:
        await peer.close()


async def finished_pair(bridge, peer, instance, session):
    """Two completed prompts under D1, one native session, no pending work."""
    async with accepted_work(bridge) as parent:
        old, first = await _delegate(bridge, parent, instance, session)
        await peer.event(first.id, "completed", {"status": "completed"})
        peer.native_execution = "d1-second-turn"
        result = await parent.tool_outcome(
            "manage_task", {"action": "resume", "id": old, "text": "Continue"}, "resume-old"
        )
        assert result.ok, result
        await settled(bridge)
        second = await _prompt(bridge, old, skip=[first.id])
        assert first.session_id == second.session_id == session
        await peer.event(second.id, "completed", {"status": "completed"})
        assert (await _accept_complete(parent))["state"] == "completed"
        return old, {first.id, second.id}


async def release(bridge, control, old):
    result = await control.tool_outcome(
        "manage_task", {"action": "release", "id": old}, "give-back"
    )
    assert result.ok, result
    await settled(bridge)


async def interrupt_second(bridge, control, old, monkeypatch):
    """Simulate an exception before registering detach 2. No automatic replay is implied."""
    execute = bridge.service.execute
    count = 0

    async def stop(args, *rest, **kwargs):
        nonlocal count
        if args["action"] == "detach":
            count += 1
            if count == 2:
                raise InterruptedError("before second detach")
        return await execute(args, *rest, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(bridge.service, "execute", stop)
        with pytest.raises(InterruptedError, match="before second detach"):
            await release(bridge, control, old)
    await settled(bridge)


async def ownership(bridge, session, old, live):
    names = {old: "D1", live: "D2", None: None}
    async with bridge.database.read_session() as reader:
        released = await release_in_effect(reader, session)
        return {
            "active_owner": names[await Delegations.session_owner(reader, session)],
            "last_holder": names[await last_holder(reader, session)],
            "release_in_effect": names[released.work_id] if released else None,
        }


async def requests(bridge, peer, p2, old, current):
    """The first request is bound to D2. Only the second carries unowned metadata."""
    await peer.event(
        current.id,
        "permission",
        {"native_request_id": "owned", "tool": "Write", "options": ["allow", "deny"]},
    )
    await settled(bridge)
    bound = _texts(await _inputs(bridge, p2))
    assert not _responds(peer)
    event = await _unowned(peer, "unowned")
    await settled(bridge)
    sent = len(_responds(peer))
    await _unowned(peer, "unowned", event)
    await settled(bridge)
    for item in _responds(peer):
        assert item["arguments"]["option_id"] == "deny"
        assert item["arguments"]["native_request_id"] == "unowned"
        assert "operation_id" not in item["arguments"]
    attempts = await _attempts(bridge, old)
    assert all(json.loads(row.source_json)["answered_via"] == "release" for row in attempts)
    return {
        "d2_bound_permission_cards": sum(current.id in text for text in bound),
        "d2_bound_auto_responses": 0,
        "new_unowned_deny_only_cards_to_p2": sum(
            "deny_only" in text for text in _texts(await _inputs(bridge, p2))
        ),
        "unowned_deny_commands": sent,
        "extra_commands_after_retransmission": len(_responds(peer)) - sent,
        "d1_release_submitted_receipts": sum(
            json.loads(row.result_json)["response_submitted"] for row in attempts
        ),
    }


@pytest.mark.parametrize("when", CASES)
async def test_release_order(bridge, device, monkeypatch, evidence, when):
    instance, session = await directory(bridge)
    old, targets = await finished_pair(bridge, device, instance, session)
    async with accepted_work(bridge) as manager:
        if when == "after_both":
            await release(bridge, manager, old)
        if when == "between_detaches":
            await interrupt_second(bridge, manager, old, monkeypatch)
        device.native_execution = "d2-live-turn"
        live, current = await _delegate(bridge, manager, instance, session, key="take-over")
        assert current.session_id == session and live != old
        takeover = await ownership(bridge, session, old, live)
        if when != "after_both":
            # In the interrupted case this is an explicit same-key re-entry into
            # WorkControl. We do not exercise a journal restart or a new process.
            await release(bridge, manager, old)
        commands = [c for c in device.commands if c["action"] in {"prompt", "detach"}]
        detached = [c["arguments"]["operation_id"] for c in commands if c["action"] == "detach"]
        assert len(detached) == 2 and set(detached) == targets
        evidence[when] = {
            "order_after_d1_completed": [
                "D2 prompt" if c["id"] == current.id else "D1 detach" for c in commands[2:]
            ],
            "after_takeover": takeover,
            "after_all_commands": await ownership(bridge, session, old, live),
            "requests": await requests(bridge, device, manager.current["id"], old, current),
        }
