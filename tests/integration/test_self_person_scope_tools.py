"""SELF has no Person: person-scoped tools answer that fact as the call's own failure.

2026-11-25..12-01 every 00:00 SELF wake that called ``get_tasks(agents=…)`` failed its
whole Work: SELF's ``actor_person_id`` is ``""``, the external-agent helpers accepted any
string, ``require_person("")`` raised ``ClientError("unauthenticated")`` and the Work
control re-raised it into a Work failure (an owner message merged into one such Work
was lost with it). Real TLS device WebSocket, real SQLite Work rows and the real Work
control tools; no model is called.

Failure cases written before the implementation:

P1  SELF ``get_tasks(agents={})`` raises (fails the Work) instead of returning a failed
    result naming the missing Person source;
P2  SELF ``get_tasks(agents={"agent"|"session"})`` reaches the device or raises;
P3  SELF ``start_subtask(executor=…)`` raises, registers a record or sends a command;
P4  a Person-scoped business tool on the owner's device (``LocalDeviceService.actor``)
    accepts ``""`` and later reports the misleading ``unauthenticated`` ("the connector
    credential expired") instead of the missing Person source;
P5  a real user-originated call whose Person is disabled now sees the devices
    (privilege widening) or still fails the whole Work instead of a failed result;
P6  another Person still cannot see or use the owner's agent (unchanged refusal);
P7  the owner's own calls change (catalog, delegation).
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.support.canonical_identity import ensure_person

from yuki.external_agents.local_device import LocalDeviceService
from yuki.identity.db_models import CanonicalPersonModel
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_source import SelfWorkSource

SELF_MISSING = "external_agent_person_source_required"


async def _self_control(bridge):
    repository = WorkRepository(bridge.database)
    lease = await repository.acquire(bridge.env.context.conversation_id, 1)
    source = SelfWorkSource(
        # As a SELF wake stores it: no Person behind the activation.
        actor_person_id="",
        actor_user_id="",
        principal_kind="self",
        origin="self_initiative",
        initiative_run_id=str(uuid4()),
        conversation_id=bridge.env.context.conversation_id,
        generation=1,
        instruction="SELF wake",
        bot_user_id=bridge.env.bot.self_id,
        presence_id=bridge.env.presence,
    )

    async def valid():
        assert await repository.valid(lease)

    # No current Work: the directory and observation calls need none.
    return WorkControl(
        repository,
        lease,
        "self-wake",
        source,
        valid,
        deployment=WorkDeployment(external_agents=bridge.service),
    )


async def _records(bridge) -> int:
    async with bridge.database.read_session() as reader:
        return len(list(await reader.scalars(select(children.c.work_id))))


async def test_self_person_scoped_controls_fail_as_results(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance, session_id = await directory(bridge)
        commands_before = len(computer.commands)
        control = await _self_control(bridge)
        token = current_work_control.set(control)
        try:
            outcomes = {
                "P1_catalog": await control.tool_outcome("get_tasks", {"agents": {}}, "p1"),
                "P2_agent": await control.tool_outcome(
                    "get_tasks", {"agents": {"agent": instance}}, "p2a"
                ),
                "P2_session": await control.tool_outcome(
                    "get_tasks", {"agents": {"session": session_id}}, "p2s"
                ),
                "P3_delegate": await control.tool_outcome(
                    "start_subtask",
                    {
                        "goal": "Watch the fixture",
                        "relationship": "observe",
                        "session": session_id,
                        "executor": {"agent": instance},
                    },
                    "p3",
                ),
            }
        finally:
            current_work_control.reset(token)
        await settled(bridge)
        for name, outcome in outcomes.items():
            assert (outcome.ok, outcome.error_code) == (False, SELF_MISSING), name
            assert "SELF" in (outcome.public_message or ""), name
        # Nothing reached the device and no record was registered.
        assert len(computer.commands) == commands_before
        assert await _records(bridge) == 0
    finally:
        await computer.close()


def test_self_has_no_local_device_scope():
    with pytest.raises(ValueError, match="local_device_person_source_required"):
        LocalDeviceService.actor({"actor_person_id": "", "principal_kind": "self"})
    with pytest.raises(ValueError, match="local_device_person_source_required"):
        LocalDeviceService.actor({})
    assert LocalDeviceService.actor({"actor_person_id": "person-1"}) == "person-1"


async def test_owner_unchanged_disabled_person_and_other_person_refused(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance, _session_id = await directory(bridge)
        async with accepted_work(bridge) as control:
            # P7: the owner's catalog and delegation are unchanged.
            catalog = await control.tool_outcome("get_tasks", {"agents": {}}, "owner-catalog")
            assert catalog.ok, catalog
            assert [device["id"] for device in catalog.data["devices"]] == [
                bridge.device["device_id"]
            ]
            started = await control.tool_outcome(
                "start_subtask",
                {"goal": "Fix the fixture", "executor": {"agent": instance}},
                "owner-start",
            )
            assert started.ok, started
            await settled(bridge)
            # P6: another Person never reaches the owner's agent.
            async with bridge.database.immediate_session() as writer:
                other = await ensure_person(writer, "10002")
            stranger = WorkControl(
                control.repository,
                control.lease,
                "stranger",
                control.source.model_copy(update={"actor_person_id": other}),
                control.validate,
                deployment=WorkDeployment(external_agents=bridge.service),
            )
            stranger.current = control.current
            token = current_work_control.set(stranger)
            try:
                refused = await stranger.tool_outcome(
                    "get_tasks", {"agents": {"agent": instance}}, "stranger-agent"
                )
            finally:
                current_work_control.reset(token)
            assert (refused.ok, refused.error_code) == (False, "external_agent_not_found")
            # P5: a disabled Person sees nothing; the refusal is this call's result.
            async with bridge.database.immediate_session() as writer:
                await writer.execute(
                    update(CanonicalPersonModel)
                    .where(CanonicalPersonModel.id == bridge.env.person)
                    .values(enabled=False)
                )
            denied = await control.tool_outcome("get_tasks", {"agents": {}}, "disabled-catalog")
            assert (denied.ok, denied.error_code) == (False, "unauthenticated")
            assert "devices" not in json.dumps(denied.model_payload())
            assert (await control.repository.get(control.current["id"]))["state"] == "running"
    finally:
        await computer.close()
