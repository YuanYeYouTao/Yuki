"""E2E: a task given to a shared agent can be ended, on the owner's computer too.

Production 2026-12-26: three delegations a grantee ran on the owner's shared agent were
cancelled. The maintenance that tells the agent to stop acted for the grantee without naming
the grant, so it was refused on every pass, never reached the computer, and delayed the
sandbox results received in the same loop by up to 28 seconds.

Failure cases, written before the implementation:

G1  Cancelling a grantee's delegation never reaches the agent, or reaches it twice or for
    another turn.
G2  The same once the owner has revoked the grant while the task still ran.
G3  The maintenance pass raises, so the sandbox results behind it wait.
G4  With the computer offline, the grantee cannot release the delegation.
G5  After a release, a request the native session raises by itself is never denied, so the
    agent waits for ever; also once the grant was revoked.
G6  Someone the grant was not made to can end the task through it.

The artifact ``test-results/shared-agent-retire/result.json`` is byte-identical for
identical input.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_bridge import settled, until
from tests.integration.test_external_agent_review_fixes import _unowned
from tests.integration.test_shared_local_agent_e2e import (
    Peer,
    _conversation,
    _operations,
    _person,
    _prompt,
    _record,
    _start,
    _work,
)

from yuki.external_agents.sharing import AgentShares, GrantUse
from yuki.runtime.work_management import manage_work

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "shared-agent-retire"
CASES: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    CASES.clear()
    yield
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "result.json").write_text(
        json.dumps(CASES, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


@pytest.fixture
async def shared(bridge):
    """The owner's computer, and a grantee working from their own group message."""
    grantee = await _person(bridge, "10002", "20001")
    box = await Peer(bridge, bridge.device["token"], [{"id": "a-codex"}]).start()
    shares = AgentShares(bridge.service)
    [instance] = (await shares.overview(bridge.env.person))["instances"]
    grant = await shares.publish(
        bridge.env.person,
        str(uuid4()),
        instance_id=instance["instance_id"],
        grantee=grantee,
        label="Reviewer",
    )
    try:
        yield bridge, box, grantee, grant["id"], await _conversation(bridge, "inbound-10002-20001")
    finally:
        await box.close()


async def _pass(bridge) -> str | None:
    """Two maintenance passes: the second reports what the first one's work came to."""
    try:
        for _ in range(2):
            await bridge.service.reconcile()
            await asyncio.gather(*bridge.service._retiring.values(), return_exceptions=True)
        await settled(bridge)
    except ValueError as error:
        return str(error)
    return None


@pytest.mark.parametrize("grant_state", ["active", "revoked"])
async def test_cancelling_reaches_the_agent_once(shared, grant_state):
    bridge, box, grantee, grant, entry = shared
    async with _work(bridge, grantee, entry) as control:
        started = await _start(control, "long", grant)
        operation = await _prompt(bridge, started.data["id"])
        if grant_state == "revoked":
            await AgentShares(bridge.service).revoke(
                bridge.env.person, grant, str(uuid4()), stop=False
            )
        record = await _record(bridge, started.data["id"])
        async with bridge.database.immediate_session() as writer:
            await manage_work(writer, record["id"], record["revision"], "cancel")
    raised = [await _pass(bridge) for _ in range(2)]
    cancels = [item for item in box.commands if item["action"] == "cancel"]
    observed = {
        "maintenance_error": raised,
        "cancels": len(cancels),
        "same_turn": [
            item["arguments"]["operation_id"] == operation.id
            and item["execution_id"] == operation.native_execution_id
            for item in cancels
        ],
    }
    CASES[f"cancel_{grant_state}"] = observed
    assert observed == {"maintenance_error": [None, None], "cancels": 1, "same_turn": [True]}


async def test_an_offline_computer_does_not_hold_the_grantee(shared):
    bridge, box, grantee, grant, entry = shared
    async with _work(bridge, grantee, entry) as control:
        started = await _start(control, "long", grant)
        operation = await _prompt(bridge, started.data["id"])
        await box.close()

        async def offline():
            return not bridge.service.connections.online(bridge.device["device_id"])

        await until(offline)
        released = await control.tool_outcome(
            "manage_task", {"action": "release", "id": started.data["id"]}, "release"
        )
    row = next(
        item for item in await _operations(bridge, started.data["id"]) if item.id == operation.id
    )
    observed = {
        "released": released.ok,
        "error": released.error_code,
        "state": (await _record(bridge, started.data["id"]))["state"],
        "detached": row.detached_at is not None,
    }
    CASES["release_offline"] = observed
    assert observed == {"released": True, "error": None, "state": "cancelled", "detached": True}


@pytest.mark.parametrize("grant_state", ["active", "revoked"])
async def test_a_released_session_is_not_left_waiting(shared, grant_state):
    bridge, box, grantee, grant, entry = shared
    async with _work(bridge, grantee, entry) as control:
        started = await _start(control, "long", grant)
        await _prompt(bridge, started.data["id"])
        released = await control.tool_outcome(
            "manage_task", {"action": "release", "id": started.data["id"]}, "release"
        )
        assert released.ok, released
        await settled(bridge)
    if grant_state == "revoked":
        await AgentShares(bridge.service).revoke(bridge.env.person, grant, str(uuid4()), stop=False)
    await _unowned(box, "late")
    await settled(bridge)
    await bridge.service.drain()
    answers = [
        [item["arguments"]["native_request_id"], item["arguments"]["option_id"]]
        for item in box.commands
        if item["action"] == "respond"
    ]
    CASES[f"released_{grant_state}"] = {"answers": answers}
    assert answers == [["late", "deny"]]


async def test_the_grant_only_serves_the_person_it_was_made_to(shared):
    bridge, _box, grantee, grant, entry = shared
    other = await _person(bridge, "10003", "20001")
    async with _work(bridge, grantee, entry) as control:
        started = await _start(control, "long", grant)
        operation = await _prompt(bridge, started.data["id"])
    with pytest.raises(ValueError, match="external_agent_not_found"):
        await bridge.service.repository.prepare(
            identity="by-someone-else",
            instance_id=operation.instance_id,
            actor=other,
            action="cancel",
            arguments={"action": "cancel", "operation_id": operation.id},
            command={"arguments": {"operation_id": operation.id}},
            source={},
            session_id=operation.session_id,
            native_execution_id=None,
            lease=None,
            use=GrantUse(grant, operation.work_id),
        )
    CASES["someone_else"] = "external_agent_not_found"
