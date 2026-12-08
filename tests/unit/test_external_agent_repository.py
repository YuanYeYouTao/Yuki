"""Internal resource identity, original operations, and durable important facts."""

import asyncio
import json
from datetime import UTC, datetime
from itertools import count
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from tests.support.agent_executions import remember_execution
from tests.support.client_identity import client_identity_service
from tests.unit.test_external_agent_work import case as work_case

from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.external_agents.db_models import AgentEventModel, AgentOperationModel
from yuki.external_agents.identity import ConnectorIdentityService
from yuki.external_agents.repository import (
    AgentRepository,
    execution_key,
    instance_key,
    session_key,
)
from yuki.external_agents.service import ExternalAgentService
from yuki.external_agents.transport import DeviceConnection, DeviceOffline
from yuki.identity.canonical_repository import find_identity_binding
from yuki.identity.db_models import CanonicalPersonModel
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.sandbox.db_models import SandboxTaskContinuationModel, SandboxTaskRunModel
from yuki.sandbox.task_repository import SandboxTaskRepository

case = work_case
sequences = count(1)


# What the real connector declares for a Codex instance.
CODEX_CAPABILITIES = [
    "list",
    "get",
    "watch",
    "prompt",
    "steer",
    "queue",
    "respond",
    "cancel",
    "detach",
]


async def register_device(database, person_id, *, label="computer"):
    identity = client_identity_service(database)
    code = await identity.issue_for_operator(
        person_id, str(uuid4()), str(uuid4()), purpose="connector"
    )
    connector = ConnectorIdentityService(database)
    device = await connector.pair(code["code"], label)
    repository = AgentRepository(database)
    await repository.register(
        device["device_id"],
        [
            {
                "id": "profile",
                "label": "same name",
                "driver": "codex",
                "capabilities": CODEX_CAPABILITIES,
            }
        ],
    )
    return SimpleNamespace(
        device=device,
        actor=person_id,
        repository=repository,
        instance=instance_key(device["device_id"], "profile"),
    )


@pytest_asyncio.fixture
async def native(database):
    async with database.read_session() as session:
        owner = await find_identity_binding(session, "1001")
        other = await find_identity_binding(session, "1002")
    env = await register_device(database, owner.person_id)
    env.other_actor = other.person_id
    mapping = await env.repository.remember_sessions(env.instance, env.actor, ["native-thread"])
    env.session = mapping["native-thread"]
    env.source = {"actor_person_id": env.actor}
    env.service = ExternalAgentService(database, SandboxTaskRepository(database))
    yield env
    # Device work the service owns ends with it, as on a real shutdown.
    await env.service.close()


async def prepare(env, identity="original-operation", **changes):
    parameters = {
        "identity": identity,
        "instance_id": env.instance,
        "actor": env.actor,
        "action": "steer",
        "arguments": {"action": "steer", "text": "keep working"},
        "command": {"id": identity, "action": "steer"},
        "source": env.source,
        "session_id": env.session,
        "native_execution_id": "native-turn",
        "lease": None,
    }
    parameters.update(changes)
    if "command" not in changes:
        parameters["command"] = {"id": identity, "action": parameters["action"]}
    return await env.repository.prepare(**parameters)


async def connect(env, connection, *, profiles=("profile",)):
    await env.service.connect(
        env.device["device_id"],
        connection,
        {
            "protocol_version": 5,
            "instances": [
                {"id": local_id, "driver": "codex", "capabilities": CODEX_CAPABILITIES}
                for local_id in profiles
            ],
        },
    )


def receipt(command, result=None, *, error=None):
    """Device protocol 5: a mutating command is answered by a retransmittable receipt event."""
    return {
        "type": "event",
        "event_id": str(uuid4()),
        "instance_id": command["instance_id"],
        "kind": "receipt",
        "operation_id": command["id"],
        "payload": {
            "result": result
            if error is None
            else {"error": error, "executed": False, "pending": False}
        },
    }


def event(identity="event-one", *, operation="original-operation", **changes):
    result = {
        "event_id": identity,
        "instance_id": "profile",
        "operation_id": operation,
        "session_id": "native-thread",
        "execution_id": "native-turn",
        "kind": "progress",
        "payload": {"message": "tests started"},
    }
    result.update(changes)
    sequence = result.setdefault("sequence", next(sequences))
    result.setdefault(
        "operation_state",
        {
            "status": "running",
            "admitted": True,
            **(result["payload"] if isinstance(result["payload"], dict) else {}),
            "session_id": result.get("session_id"),
            "execution_id": result.get("execution_id"),
            "pending": result["kind"] != "completed",
            "state_sequence": sequence,
        },
    )
    return result


async def test_device_profile_and_native_ids_never_merge_across_resources(database, native):
    same_person = await register_device(database, native.actor, label="second computer")
    foreign = await register_device(database, native.other_actor)
    second = await same_person.repository.remember_sessions(
        same_person.instance, native.actor, ["native-thread"]
    )
    third = await foreign.repository.remember_sessions(
        foreign.instance, foreign.actor, ["native-thread"]
    )
    ids = {native.session, second["native-thread"], third["native-thread"]}
    assert len(ids) == 3
    assert native.instance != same_person.instance != foreign.instance
    own = await native.service.execute({"action": "list"}, "read-directory", native.actor)
    assert {row["id"] for row in own["instances"]} == {native.instance, same_person.instance}
    with pytest.raises(ValueError, match="external_agent_not_found"):
        await native.repository.native_session(third["native-thread"], native.actor)
    async with database.read_session() as session:
        assert await session.scalar(select(func.count()).select_from(work)) == 0
        assert await session.scalar(select(func.count()).select_from(SandboxTaskRunModel)) == 0


async def test_original_operation_key_preserves_unknown_and_rejects_changed_intent(native):
    original, created = await prepare(native)
    assert created and original.result_json is None and original.run_id is None
    same, created = await prepare(native)
    assert same.id == original.id and not created
    with pytest.raises(ValueError, match="external_agent_request_conflict"):
        await prepare(native, arguments={"action": "steer", "text": "different instruction"})
    view = await native.service.execute(
        {"action": "get", "operation_id": original.id}, "read-original", native.actor
    )
    assert view["status"] == "unknown" and view["uncertain"] and view["pending"]
    assert view["admitted"] is False
    assert not view["device_online"]


@pytest.mark.parametrize("action", ["steer", "respond", "cancel", "detach"])
async def test_work_control_receipt_survives_person_disable_and_device_revoke(
    database, native, case, action
):
    owner = case.control.current["id"]
    original, _ = await prepare(
        native,
        action=action,
        arguments={"action": action},
        source={**native.source, "work_id": owner},
        lease=case.control.lease,
    )
    result = {"admitted": True, "pending": True, "status": "running"}
    await native.repository.response(original.id, result)
    async with database.immediate_session() as writer:
        (await writer.get(CanonicalPersonModel, native.actor)).enabled = False
        (await writer.get(ClientDeviceModel, native.device["device_id"])).revoked_at = datetime.now(
            UTC
        )
    repository = AgentRepository(database)
    async with database.read_session() as reader:
        recovered = await repository.work_operation(
            original.id,
            work_id=owner,
            action=action,
            actor_person_id=native.actor,
            session=reader,
        )
        assert await reader.get(SandboxTaskRunModel, original.id) is None
    assert recovered["operation_id"] == recovered["request_id"] == original.id
    assert recovered["action"] == action and recovered["run_id"] is None
    assert recovered["admitted"] and recovered["pending"]
    assert recovered["status"] == "running" and not recovered["uncertain"]
    assert recovered["session_id"] == native.session
    # Reading an original effect does not grant current public/native access.
    with pytest.raises(ClientError, match="unauthenticated"):
        await repository.operation(original.id, native.actor)


@pytest.mark.parametrize(
    "result",
    [
        None,
        {"status": "unknown", "pending": True},
        {"status": "failed", "pending": False, "error": {"code": "native_rejected"}},
    ],
)
async def test_work_control_recovery_preserves_unconfirmed_and_failed_results(native, case, result):
    owner = case.control.current["id"]
    original, _ = await prepare(
        native, source={**native.source, "work_id": owner}, lease=case.control.lease
    )
    if result is not None:
        await native.repository.response(original.id, result)
    async with native.repository.database.read_session() as reader:
        recovered = await native.repository.work_operation(
            original.id,
            work_id=owner,
            action="steer",
            actor_person_id=native.actor,
            session=reader,
        )
    assert recovered["operation_id"] == original.id and recovered["action"] == "steer"
    assert recovered["status"] == (result or {}).get("status", "unknown")
    assert recovered["pending"] is (result or {}).get("pending", True)
    assert recovered["uncertain"] is (not result or result["status"] == "unknown")
    assert recovered["admitted"] is False
    if result and result.get("error"):
        assert recovered["error"] == "native_rejected"


async def test_work_receipt_lookup_requires_exact_operation_and_original_owner(native, case):
    owner = case.control.current["id"]
    original, _ = await prepare(
        native, source={**native.source, "work_id": owner}, lease=case.control.lease
    )
    query = {"work_id": owner, "action": "steer", "actor_person_id": native.actor}
    async with native.repository.database.read_session() as reader:
        for changed in (
            {"work_id": str(uuid4())},
            {"action": "cancel"},
            {"actor_person_id": native.other_actor},
        ):
            assert (
                await native.repository.work_operation(
                    original.id, **{**query, **changed}, session=reader
                )
                is None
            )
        assert (
            await native.repository.work_operation("missing-operation", **query, session=reader)
            is None
        )
    prompt, _ = await prepare(
        native,
        identity="prompt-operation",
        action="prompt",
        source={
            **native.source,
            "work_id": owner,
            "conversation_id": case.control.lease.conversation_id,
        },
        lease=case.control.lease,
    )
    async with native.repository.database.read_session() as reader:
        assert prompt.run_id is not None
        assert (
            await native.repository.work_operation(
                prompt.run_id, **{**query, "action": "prompt"}, session=reader
            )
            is None
        )
    async with native.repository.database.immediate_session() as writer:
        await writer.delete(await writer.get(AgentOperationModel, original.id))
    async with native.repository.database.read_session() as reader:
        assert await native.repository.work_operation(original.id, **query, session=reader) is None


async def test_work_control_admission_survives_later_unknown_native_observation(native, case):
    from yuki.capabilities.results import ToolExecutionResult
    from yuki.runtime.effect_outcomes import execution_evidence, execution_finished

    owner = case.control.current["id"]
    operation, _ = await prepare(
        native,
        action="cancel",
        arguments={"action": "cancel"},
        command={"id": "original-operation", "action": "cancel"},
        source={**native.source, "work_id": owner},
        lease=case.control.lease,
    )
    # The connector retains original admission when a later observation is unknown.
    admitted = {"status": "running", "pending": True, "admitted": True, "state_sequence": 1}
    await native.repository.response(operation.id, admitted)
    await native.repository.response(
        operation.id, {**admitted, "status": "unknown", "state_sequence": 2}
    )
    await native.repository.database.engine.dispose()
    async with native.repository.database.read_session() as reader:
        recovered = await native.repository.work_operation(
            operation.id,
            work_id=owner,
            action="cancel",
            actor_person_id=native.actor,
            session=reader,
        )
    assert recovered["admitted"] and recovered["uncertain"] and recovered["pending"]
    assert recovered["status"] == "unknown" and recovered["state_sequence"] == 2
    evidence = execution_evidence(
        ToolExecutionResult(ok=True, data=recovered),
        tool="external_agent",
        side_effecting=True,
        arguments='{"action":"cancel"}',
    )
    assert evidence["ok"] and evidence["mutation_committed"]
    assert not evidence["uncertain"] and not evidence["pending"]
    assert evidence["status"] == "admitted" and not execution_finished(evidence)


@pytest.mark.parametrize("missing", [True, False])
async def test_original_journal_query_distinguishes_missing_from_confirmed_failure(native, missing):
    original, _ = await prepare(native)

    class Socket:
        async def send_json(self, command):
            connection.respond(
                {
                    "id": command["id"],
                    "result": {"status": "not_found"}
                    if missing
                    else {
                        "status": "failed",
                        "pending": False,
                        "admitted": False,
                        "error": {"code": "native_rejected"},
                    },
                }
            )

        async def close(self, code=1000, reason=None):
            pass

    connection = DeviceConnection(native.device["device_id"], Socket())
    await connect(native, connection)
    await native.service.execute(
        {"action": "get", "operation_id": original.id}, "reconcile-original", native.actor
    )
    await native.service.drain()
    result = await native.service.execute(
        {"action": "get", "operation_id": original.id}, "reconcile-again", native.actor
    )
    assert result["status"] == ("unknown" if missing else "failed")
    assert result["pending"] is missing and result["uncertain"] is missing
    if missing:
        assert (await native.repository.operation(original.id, native.actor)).result_json is None
        assert result["reconciliation_status"] == "not_found"
    else:
        assert result["error"] == "native_rejected" and not result["admitted"]


@pytest.mark.parametrize("action", ["list", "get", "steer"])
async def test_conflicting_device_reference_never_redirects_a_native_resource(native, action):
    args = {
        "action": action,
        "device_id": str(uuid4()),
        "instance_id": native.instance,
    }
    if action == "get":
        args["session_id"] = native.session
    elif action == "steer":
        args["execution_id"] = await remember_execution(
            native.repository, native.session, "native-turn"
        )
    with pytest.raises(ValueError, match="external_agent_target_mismatch"):
        await native.service.execute(args, "conflicting-device", native.actor)


async def test_connector_cannot_mix_another_credential_with_its_original_device_namespace(native):
    connection = DeviceConnection(native.device["device_id"], SimpleNamespace())
    with pytest.raises(ValueError, match="external_agent_device_mismatch"):
        await native.service.connect(
            native.device["device_id"],
            connection,
            {"protocol_version": 5, "device_id": str(uuid4()), "instances": []},
        )
    assert not native.service.connections.online(native.device["device_id"])


async def test_revoke_blocks_native_access_but_preserves_original_receipts(database, native):
    operation, _ = await prepare(native)
    await native.repository.response(
        operation.id,
        {
            "status": "completed",
            "pending": False,
            "session_id": "native-thread",
            "execution_id": "native-turn",
        },
    )
    async with database.immediate_session() as session:
        (
            await session.get(ClientDeviceModel, native.device["device_id"])
        ).revoked_at = datetime.now(UTC)
    assert (await native.repository.operation(operation.id, native.actor)).id == operation.id
    view = await native.service.execute(
        {"action": "get", "operation_id": operation.id}, "read-old-receipt", native.actor
    )
    assert view["status"] == "completed" and not view["pending"]
    with pytest.raises(ClientError, match="unauthenticated"):
        await native.service.execute(
            {"action": "get", "session_id": native.session}, "new-native-read", native.actor
        )
    assert (await native.service.catalog(native.actor))["devices"] == []


async def test_event_replay_deduplicates_and_changed_payload_or_wrong_owner_is_rejected(
    database, native
):
    await prepare(native)
    progress = event()
    await native.repository.receive_events(native.device["device_id"], [progress, progress])
    assert len(await native.repository.event_page("original-operation", 0)) == 1
    with pytest.raises(ValueError, match="external_agent_event_conflict"):
        await native.repository.receive_events(
            native.device["device_id"], [{**progress, "payload": {"message": "different fact"}}]
        )
    foreign = await register_device(database, native.other_actor)
    with pytest.raises(ValueError, match="external_agent_event_mismatch"):
        await native.repository.receive_events(foreign.device["device_id"], [event("cross-owner")])
    await native.repository.receive_events(
        native.device["device_id"], [event("token-delta", kind="delta")]
    )
    async with database.read_session() as session:
        assert await session.scalar(select(func.count()).select_from(AgentEventModel)) == 1


async def test_explicit_unknown_operation_is_not_acknowledged_or_orphaned(database, native):
    with pytest.raises(ValueError, match=r"external_agent.*"):
        await native.repository.receive_events(
            native.device["device_id"], [event(operation="missing-original-operation")]
        )
    async with database.read_session() as session:
        assert await session.scalar(select(func.count()).select_from(AgentEventModel)) == 0


@pytest.mark.parametrize(
    "result",
    [
        {"session_id": "another-thread", "execution_id": "native-turn"},
        {"session_id": "native-thread", "execution_id": "another-turn"},
    ],
)
async def test_response_cannot_rebind_an_original_operation_to_another_native_resource(
    native, result
):
    operation, _ = await prepare(native)
    with pytest.raises(ValueError, match=r"external_agent.*"):
        await native.repository.response(
            operation.id, {**result, "pending": True, "status": "running"}
        )
    original = await native.repository.operation(operation.id, native.actor)
    assert original.session_id == native.session and original.native_execution_id == "native-turn"


async def test_permission_uses_internal_event_id_and_resolves_exact_native_question(native):
    operation, _ = await prepare(native)
    await native.repository.receive_events(
        native.device["device_id"],
        [
            event(
                kind="permission",
                payload={"native_request_id": "native-question", "options": ["allow", "deny"]},
            )
        ],
    )
    page = await native.repository.event_page(operation.id, 0)
    permission_id = page[0]["permission_id"]
    assert permission_id != "native-question" and permission_id == str(page[0]["cursor"])
    commands = []

    class Socket:
        async def send_json(self, command):
            commands.append(command)

        async def close(self, code=1000, reason=None):
            pass

    connection = DeviceConnection(native.device["device_id"], Socket())
    await connect(native, connection)
    with pytest.raises(ValueError, match="permission_id_required"):
        await native.service.execute(
            {
                "action": "respond",
                "operation_id": operation.id,
                "permission_id": "native-question",
                "decision": "allow",
            },
            "bad-native-id",
            native.actor,
        )
    assert commands == []
    result = await native.service.execute(
        {
            "action": "respond",
            "operation_id": operation.id,
            "permission_id": permission_id,
            "decision": "allow",
        },
        "answer-original-question",
        native.actor,
    )
    await native.service.drain()
    assert commands[0]["arguments"]["permission_id"] == "native-question"
    assert commands[0]["arguments"]["native_request_id"] == "native-question"
    assert result["run_id"] is None
    await native.service.receive_events(
        native.device["device_id"],
        [receipt(commands[0], {"pending": False, "status": "responded"})],
    )
    answered = await native.service.execute(
        {"action": "get", "operation_id": result["operation_id"]}, "read-answer", native.actor
    )
    assert answered["status"] == "responded" and answered["pending"] is False
    replay = await native.service.execute(
        {
            "action": "respond",
            "operation_id": operation.id,
            "permission_id": permission_id,
            "decision": "allow",
        },
        "answer-original-question",
        native.actor,
    )
    assert replay["operation_id"] == result["operation_id"] and len(commands) == 1
    other, _ = await prepare(native, identity="another-original-operation")
    with pytest.raises(ValueError, match="external_agent_question_not_found"):
        await native.service.execute(
            {
                "action": "respond",
                "operation_id": other.id,
                "permission_id": permission_id,
                "decision": "allow",
            },
            "cross-operation-question",
            native.actor,
        )
    assert len(commands) == 1


async def test_work_feedback_and_native_execution_keep_distinct_original_ids(database, case):
    env = await register_device(database, case.source.actor_person_id)
    env.source = {
        **case.source.as_json(),
        "work_id": case.control.current["id"],
        "conversation_id": case.control.lease.conversation_id,
    }
    env.session = (
        await env.repository.remember_sessions(env.instance, env.actor, ["native-thread"])
    )["native-thread"]
    env.service = ExternalAgentService(database, case.tasks)
    operation, _ = await prepare(
        env,
        action="prompt",
        arguments={"action": "prompt", "prompt": "run tests"},
        command={"id": "original-operation", "action": "prompt"},
        lease=case.control.lease,
    )
    progress = event()
    permission = event(
        "permission-event", kind="permission", payload={"native_request_id": "native-question"}
    )
    await env.repository.receive_events(env.device["device_id"], [progress, permission, progress])
    async with database.read_session() as session:
        messages = list(
            await session.scalars(
                select(inputs.c.payload_json).where(inputs.c.work_id == operation.work_id)
            )
        )
    # The repeated progress is timeline only; the permission is the one Work input.
    assert len(messages) == 1
    payloads = [json.loads(json.loads(item)["text"]) for item in messages]
    question = next(item for item in payloads if item["event"] == "permission")
    internal_question = next(
        row
        for row in await env.repository.event_page(operation.id, 0)
        if row["kind"] == "permission"
    )
    assert question["permission_id"] == internal_question["permission_id"]
    terminal = event(
        "terminal-event", kind="completed", payload={"status": "completed", "text": "tests passed"}
    )
    await env.repository.receive_events(env.device["device_id"], [terminal, terminal])
    view = await env.service.execute(
        {"action": "get", "operation_id": operation.id},
        "read-final",
        env.actor,
        provenance=env.source,
    )
    assert view["run_id"] == operation.run_id
    assert view["execution_id"] == execution_key(env.session, "native-turn")
    assert view["execution_id"] != view["run_id"]
    assert view["session_id"] == session_key(env.instance, "native-thread")
    assert view["native_reference"]["execution_id"] == "native-turn"
    async with database.read_session() as session:
        task = await session.get(SandboxTaskRunModel, operation.id)
        continuation = await session.get(SandboxTaskContinuationModel, operation.id)
        assert task.status == "completed" and continuation.state == "ready"
        assert json.loads(task.completion_json)["run_id"] == operation.run_id


async def test_dispatch_disconnect_keeps_original_operation_unknown_without_new_effect(
    database, native
):
    commands = []

    class Socket:
        async def send_json(self, command):
            commands.append(command)
            # The socket drops during the write: delivery is unknown, never resent.
            raise ConnectionResetError("device_disconnected")

        async def close(self, code=1000, reason=None):
            pass

    connection = DeviceConnection(native.device["device_id"], Socket())
    await connect(native, connection)
    arguments = {
        "action": "steer",
        "instance_id": native.instance,
        "execution_id": await remember_execution(native.repository, native.session, "native-turn"),
        "prompt": "keep going",
    }
    result = await native.service.execute(arguments, "uncertain-original", native.actor)
    await native.service.drain()
    assert result["pending"] and result["uncertain"] and result["status"] == "unknown"
    assert result["admitted"] is False
    replay = await native.service.execute(arguments, "uncertain-original", native.actor)
    assert replay["operation_id"] == result["operation_id"]
    assert len(commands) == 1
    async with database.read_session() as session:
        assert await session.scalar(select(func.count()).select_from(AgentOperationModel)) == 1
        assert await session.scalar(select(func.count()).select_from(work)) == 0


async def test_removed_profile_is_unavailable_while_its_original_receipt_remains_readable(native):
    class Socket:
        async def send_json(self, _command):
            raise AssertionError("removed native instance must not receive a new command")

        async def close(self, code=1000, reason=None):
            pass

    original_connection = DeviceConnection(native.device["device_id"], Socket())
    await connect(native, original_connection, profiles=("profile", "removed"))
    removed_instance = instance_key(native.device["device_id"], "removed")
    removed_session = (
        await native.repository.remember_sessions(removed_instance, native.actor, ["native-thread"])
    )["native-thread"]
    operation, _ = await prepare(
        native,
        instance_id=removed_instance,
        session_id=removed_session,
        identity="removed-profile-operation",
    )
    await native.repository.response(
        operation.id,
        {
            "status": "completed",
            "pending": False,
            "session_id": "native-thread",
            "execution_id": "native-turn",
        },
    )
    replacement = DeviceConnection(native.device["device_id"], Socket())
    await connect(native, replacement)
    directory = await native.service.catalog(native.actor)
    instances = {row["id"]: row for row in directory["instances"]}
    assert instances[native.instance]["online"]
    assert removed_instance not in instances or not instances[removed_instance]["online"]
    with pytest.raises(DeviceOffline, match="instance_unavailable"):
        await native.service.execute(
            {"action": "get", "session_id": removed_session}, "new-removed-read", native.actor
        )
    original = await native.service.execute(
        {"action": "get", "operation_id": operation.id}, "read-removed-receipt", native.actor
    )
    assert original["status"] == "completed" and not original["pending"]


@pytest.mark.parametrize("detach_succeeds", [True, False])
async def test_detach_settles_only_supervision_and_does_not_cancel_native(
    database, case, detach_succeeds
):
    env = await register_device(database, case.source.actor_person_id)
    env.service = ExternalAgentService(database, case.tasks)
    env.session = (
        await env.repository.remember_sessions(env.instance, env.actor, ["native-thread"])
    )["native-thread"]
    commands = []

    class Socket:
        async def send_json(self, command):
            commands.append(command)
            if command["action"] == "watch":
                result = {
                    "status": "running",
                    "pending": True,
                    "admitted": True,
                    "executed": True,
                    "session_id": "native-thread",
                    "execution_id": "native-turn",
                }
            else:
                assert command["action"] == "detach"
                result = (
                    {"status": "detached", "pending": False, "admitted": True, "executed": True}
                    if detach_succeeds
                    else {
                        "status": "failed",
                        "pending": False,
                        "executed": False,
                        "error": {"code": "request_not_found"},
                    }
                )
            receipts.append(receipt(command, result))

        async def close(self, code=1000, reason=None):
            pass

    receipts = []
    connection = DeviceConnection(env.device["device_id"], Socket())
    await connect(env, connection)
    watching = await env.service.execute(
        {"action": "watch", "session_id": env.session}, "observe-existing", env.actor
    )
    assert watching["ownership"] == "observe" and watching["pending"]
    await env.service.drain()
    await env.service.receive_events(env.device["device_id"], receipts)
    receipts.clear()
    await env.service.execute(
        {"action": "detach", "operation_id": watching["operation_id"]}, "end-supervision", env.actor
    )
    await env.service.drain()
    await env.service.receive_events(env.device["device_id"], receipts)
    original = await env.repository.operation(watching["operation_id"], env.actor)
    assert (original.detached_at is not None) is detach_succeeds
    async with database.read_session() as session:
        task = await session.get(SandboxTaskRunModel, original.id)
        assert (task.status == "completed") is detach_succeeds
        if detach_succeeds:
            assert json.loads(task.completion_json)["native_status"] == "running"
            assert json.loads(task.completion_json)["operation_status"] == "detached"
    assert [command["action"] for command in commands] == ["watch", "detach"]
    assert original.native_execution_id is None
    assert json.loads(original.command_json)["observation_scope"] == "session"


async def test_late_admission_and_terminal_replay_cannot_undo_original_completion(database, case):
    env = await register_device(database, case.source.actor_person_id)
    env.source = {
        **case.source.as_json(),
        "work_id": case.control.current["id"],
        "conversation_id": case.control.lease.conversation_id,
    }
    env.session = (
        await env.repository.remember_sessions(env.instance, env.actor, ["native-thread"])
    )["native-thread"]
    env.service = ExternalAgentService(database, case.tasks)
    operation, _ = await prepare(
        env,
        action="prompt",
        arguments={"action": "prompt", "prompt": "test"},
        lease=case.control.lease,
    )
    terminal = event(
        "original-terminal", kind="completed", payload={"status": "completed", "text": "done"}
    )
    await env.repository.receive_events(env.device["device_id"], [terminal])
    await env.repository.response(
        operation.id,
        {
            "status": "running",
            "pending": True,
            "session_id": "native-thread",
            "execution_id": "native-turn",
        },
    )
    await case.control.repository.cancel(case.control.lease.conversation_id)
    await env.repository.receive_events(
        env.device["device_id"],
        [
            terminal,
            event("late-progress"),
            event("late-question", kind="question", payload={"native_request_id": "expired"}),
        ],
    )
    current = await env.repository.operation(operation.id, env.actor)
    assert json.loads(current.result_json)["status"] == "completed"
    async with database.read_session() as session:
        assert (
            await session.scalar(select(work.c.state).where(work.c.id == operation.work_id))
            == "cancelled"
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(SandboxTaskContinuationModel)
                .where(SandboxTaskContinuationModel.request_id == operation.id)
            )
            == 1
        )
        assert (
            await session.scalar(
                select(func.count())
                .select_from(inputs)
                .where(inputs.c.work_id == operation.work_id)
            )
            == 0
        )
    assert len(await env.repository.event_page(operation.id, 0)) == 3


async def test_revocation_during_intent_preparation_cannot_dispatch_on_an_old_connection(
    database, native, monkeypatch
):
    commands = []

    class Socket:
        async def send_json(self, command):
            commands.append(command)

        async def close(self, code=1000, reason=None):
            pass

    connection = DeviceConnection(native.device["device_id"], Socket())
    await connect(native, connection)
    preparing, proceed = asyncio.Event(), asyncio.Event()
    prepare_operation = native.service.repository.prepare

    async def blocked_prepare(**arguments):
        preparing.set()
        await proceed.wait()
        return await prepare_operation(**arguments)

    monkeypatch.setattr(native.service.repository, "prepare", blocked_prepare)
    execution_id = await remember_execution(native.repository, native.session, "native-turn")
    execution = asyncio.create_task(
        native.service.execute(
            {"action": "steer", "execution_id": execution_id, "prompt": "continue"},
            "revoked-before-dispatch",
            native.actor,
        )
    )
    await preparing.wait()
    async with database.immediate_session() as session:
        device = await session.get(ClientDeviceModel, native.device["device_id"])
        device.revoked_at = datetime.now(UTC)
    proceed.set()
    outcome = (await asyncio.gather(execution, return_exceptions=True))[0]
    assert commands == []
    assert isinstance(outcome, ClientError) or (
        isinstance(outcome, dict) and outcome.get("admitted") is not True
    )
