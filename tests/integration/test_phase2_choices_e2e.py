"""Retain the selected cross-conversation and pairing behavior on isolated services.

Losses to detect: a valid request becomes same-chat only, the wrong native
message is recalled, replay repeats a delivery, SELF inherits a requester, or
a new chat device inherits the manager's identity instead of the chosen Person.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from tests.integration.test_indexed_mention_delivery import append_message
from tests.integration.test_person_authority_http import authority_http as authority_fixture
from tests.integration.test_person_authority_http import pair
from tests.integration.test_relay_provenance_e2e import event_row
from tests.support.social_identity_cases import social_env

from yuki.capabilities.invocation import ToolInvocationContext, current_invocation
from yuki.services.agent_tools import ToolRuntime
from yuki.social.agent_adapter import invoke_social

authority_http = authority_fixture
RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "phase2-choices"


def report(name, **facts):
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{name}.json").write_text(json.dumps(facts, indent=2) + "\n")


async def test_main_can_recall_own_group_message_on_another_private_request(database, tmp_path):
    env = await social_env(database, tmp_path)
    sent = await env.service.execute("send", {"text": "Meeting moved"}, env.context)
    original = await event_row(env, sent["event_id"])
    request = await append_message(
        env, "10002", "Visitor", at=datetime.now(UTC), message_id="new", group_id=None
    )
    assert original.canonical_conversation_id != request.conversation_id
    assert original.caused_by_event_id is None
    runtime = ToolRuntime(inbound=request)
    token = current_invocation.set(ToolInvocationContext(runtime=runtime, invocation_key="recall"))
    try:

        async def recall():
            return await invoke_social(
                env.service, "recall_message", {"event_id": original.id}, runtime
            )

        result = await recall()
        assert result["status"] == "succeeded"
        assert await recall() == result
    finally:
        current_invocation.reset(token)
    actions = [args for action, args in env.bot.calls if action == "delete_msg"]
    assert actions == [{"message_id": original.native_message_id}]
    report(
        "social",
        event=original.id,
        request=request.source_event_id,
        status=result["status"],
        native_actions=len(actions),
    )


async def test_admin_issued_chat_device_uses_selected_person(authority_http):
    client, state, _ = authority_http
    admin, manager = await pair(client, state["owner_pairing_code"])
    target = state["nonowner_person_id"]
    endpoint = f"admin/v1/persons/{target}/client-pair"
    body = {"purpose": "chat", "request_id": str(uuid4())}
    issued = await client.post(endpoint, headers=admin, json=body)
    assert issued.status_code == 200
    original = issued.json()["data"]
    replay = await client.post(endpoint, headers=admin, json=body)
    assert replay.status_code == 200
    assert replay.json()["data"]["code_id"] == original["code_id"]
    assert replay.json()["data"]["code"] is None
    headers, device = await pair(client, original["code"])
    me = (await client.get("client/v1/me", headers=headers)).json()["data"]
    assert me["person_id"] == target != state["owner_person_id"]
    assert device != manager
    assert not me["is_superuser"]
    report(
        "pair",
        purpose=body["purpose"],
        distinct_devices=device != manager,
        selected_person=True,
        superuser=me["is_superuser"],
        code_replayed=False,
    )
