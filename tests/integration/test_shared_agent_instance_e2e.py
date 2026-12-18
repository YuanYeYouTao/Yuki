"""#864 #865 #866: one owner's dedicated instance used by one Person in one group.

Real TLS device WebSockets (two separately paired connectors, one per Person), the
real Client API over ASGI for both Desktops, real SQLite Work rows and the real Work
control tools. The native peers are explicit protocol doubles; no model is called.
A (``10001``) owns the shared instance, B (``10002``) is the grantee, C (``10003``) is
another member of group G (``20001``); B is also in group G2 (``20002``).

Failure cases, written before the implementation:

S1  Catalog: B in G does not see the share, or C in G / B in G2 / A sees it; the shared
    entry carries the owner's device ID, local instance ID or device capabilities.
S2  Publishing: an instance on the owner's own computer (isolation ``none``) or one the
    owner did not mark dedicated can be published; a non-member can be granted.
S3  Scope: B's shared delegation runs with B's own full-access default instead of the
    published scope; a wider scope, a named session, a fork, observation, a model or a
    working directory is accepted on the share.
S4  Who: C (in G) or B from G2 can start on the share by its reference.
S5  Material: the prompt reaching A's computer carries more than the delegation brief.
S6  Approval: a resource approval on B's shared delegation wakes B's parent, makes B's
    wait refuse (run_waiting_for_you), can be answered by B (tool or Desktop), or is not
    listed for A's Desktop; A's answer is written twice.
S7  Question: a business question on the shared delegation goes to A instead of B.
S8  Reach: B can list or read sessions on the shared instance or address A's own runs.
S9  Same Work: B's own instance and the share cannot both serve B's Work; A's own use of
    the instance stops working or routes A's approvals to the Desktop-only path.
S10 Revocation: an input registered before revocation but not yet written is written;
    new input is accepted; a pending approval is left pending and the parent waits
    blind; the late result text reaches the parent; revocation claims the run stopped;
    a new grant revives the old delegation.
S11 Environment: a replaced environment (fingerprint) keeps the grant active; a rename or
    a short disconnect ends it.
S12 Attribution: the operation's actor is not B, or the grant is not recorded on it.

Added after cross review, again before the fix:

S13 Several approvals: revoking with two pending approvals sends both denies under one
    request ID (409 conflict), leaves the second pending, or skips the stop after it.
S14 Late request: a question that arrives after revocation reaches B's parent with its
    text, moves the record to ``waiting_user``, or is listed as answerable (the parent
    or its wait expects an answer that every respond refuses as ``share_revoked``); a
    question already pending at revocation keeps the record in ``waiting_user``.
S16 Card after revocation (A×C): with the native process still holding the run's owner
    and declaring follow-ups, the card of a revoked share still promises that wait(run)
    gets a next result the share no longer forwards.
S15 Cost: the grant's operations or live records (owner view, stop, owner approvals,
    revocation notice) are found by a JSON scan instead of an index, or the records
    are searched inside the revocation's write transaction.

The artifact ``test-results/shared-agent-instance-e2e.json`` is written before the
assertions; it holds labels, states and booleans, never IDs or native text.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from tests.integration.test_external_agent_bridge import NativeComputer, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.support.account_observations import apply_observations, profile_message
from tests.support.canonical_identity import ensure_person, ensure_space
from tests.support.event_seed import seed_scoped_event
from tests.support.work_sources import message_source
from websockets.asyncio.client import connect

from yuki.client_api.http import ClientApi, attach_client_api
from yuki.client_api.http_errors import install_identity_errors
from yuki.client_api.works import ClientWorks
from yuki.conversation.scope import ConversationScope
from yuki.external_agents.db_models import AgentOperationModel
from yuki.persistence.models import ChatEventModel
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work

ARTIFACT = Path("test-results/shared-agent-instance-e2e.json")
PUBLISHED = {"write_paths": ["/srv/project"], "network": False, "commands": ["git", "pytest"]}
ISOLATED = {
    "isolation": "container",
    "evidence": ["/.dockerenv"],
    "dedicated": True,
    "fingerprint": "environment-one",
}


def _write(evidence: dict[str, Any]) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True))


class Peer(NativeComputer):
    """A connector paired by its own Person, declaring its own instances."""

    def __init__(self, bridge, token: str, instances: list[dict[str, Any]]):
        super().__init__(bridge)
        self.token = token
        self.entries = instances
        self.local_id = instances[0]["id"]

    def catalog(self) -> list[dict[str, Any]]:
        return [
            {"label": "Codex", "driver": "codex", "capabilities": self.capabilities, **entry}
            for entry in self.entries
        ]

    async def start(self):
        self.socket = await connect(
            self.bridge.websocket_url,
            ssl=self.bridge.ssl,
            proxy=None,
            additional_headers={"Authorization": f"Bearer {self.token}"},
        )
        await self.socket.send(
            json.dumps({"type": "hello", "protocol_version": 5, "instances": self.catalog()})
        )
        self.reader = asyncio.create_task(self.read())
        self.ready.clear()
        await self.socket.send(json.dumps({"type": "ping"}))
        await asyncio.wait_for(self.ready.wait(), 5)
        return self

    async def publish_catalog(self, instances: list[dict[str, Any]]) -> None:
        self.entries = instances
        self.catalog_ready.clear()
        await self.socket.send(
            json.dumps({"type": "catalog", "instances": self.catalog(), "device_capabilities": {}})
        )
        await asyncio.wait_for(self.catalog_ready.wait(), 5)


class Desktop:
    """A Desktop request never runs inside a Work activation, even when the test does."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
        token = current_work_control.set(None)
        try:
            return await self.http.get(*args, **kwargs)
        finally:
            current_work_control.reset(token)

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        token = current_work_control.set(None)
        try:
            return await self.http.post(*args, **kwargs)
        finally:
            current_work_control.reset(token)


async def _person(bridge, user_id: str, group: str, extra_group: str | None = None) -> str:
    async with bridge.database.immediate_session() as session:
        person = await ensure_person(session, user_id, display_name=f"user-{user_id}")
        if extra_group is not None:
            await ensure_space(session, extra_group)
    writer = ScopedEventLedgerUnitOfWork(bridge.database)
    for group_id in (group, *((extra_group,) if extra_group else ())):
        await apply_observations(
            bridge.database,
            profile_message(user_id=user_id, nickname=f"user-{user_id}", group_id=group_id),
        )
        await seed_scoped_event(
            writer,
            scope=ConversationScope.group(bridge.env.bot.self_id, group_id),
            origin_key=f"inbound-{user_id}-{group_id}",
            sender_user_id=user_id,
            direction="inbound",
            content=f"message from {user_id}",
        )
    return person


async def _conversation(bridge, user_id: str, group_id: str) -> tuple[str, int]:
    async with bridge.database.read_session() as reader:
        event = await reader.scalar(
            select(ChatEventModel).where(
                ChatEventModel.origin_key == f"inbound-{user_id}-{group_id}"
            )
        )
        assert event is not None
        return event.canonical_conversation_id, event.id


async def _pair_connector(bridge, person: str) -> str:
    grant = await bridge.chat.issue_for_operator(
        person, str(uuid4()), str(uuid4()), purpose="connector"
    )
    paired = await bridge.http.post(
        "/agents/v1/pair", json={"code": grant["code"], "device_label": f"box-{person[:4]}"}
    )
    assert paired.status_code == 200, paired.text
    return str(paired.json()["token"])


async def _pair_desktop(bridge, person: str) -> str:
    code = await bridge.chat.issue_for_operator(person, str(uuid4()), str(uuid4()))
    return str((await bridge.chat.pair(code["code"], f"desk-{person[:4]}"))["token"])


@asynccontextmanager
async def _work(bridge, person: str, conversation: str, event_id: int):
    repository = WorkRepository(bridge.database)
    lease = await repository.acquire(conversation, 1)
    source = message_source(
        actor_person_id=person,
        principal_kind="person",
        generation=1,
        trigger_event_id=event_id,
        bot_user_id=bridge.env.bot.self_id,
        presence_id=bridge.env.presence,
    )

    async def valid():
        assert await repository.valid(lease)

    control = WorkControl(
        repository,
        lease,
        f"shared-{person[:6]}",
        source,
        valid,
        deployment=WorkDeployment(external_agents=bridge.service),
    )
    control.current = await repository.accept(
        lease, source_key=f"shared:{uuid4()}", source=source, goal="Group goal"
    )
    token = current_work_control.set(control)
    try:
        yield control
    finally:
        current_work_control.reset(token)
        await repository.release(lease)


async def _rows(bridge, table, *conditions):
    async with bridge.database.read_session() as reader:
        return [
            dict(row) for row in (await reader.execute(select(table).where(*conditions))).mappings()
        ]


async def _record(bridge, identity):
    [row] = await _rows(bridge, work, work.c.id == identity)
    return row


async def _operations(bridge, identity):
    async with bridge.database.read_session() as reader:
        return list(
            await reader.scalars(
                select(AgentOperationModel)
                .where(AgentOperationModel.work_id == identity)
                .order_by(AgentOperationModel.created_at)
            )
        )


async def _prompt(bridge, identity) -> AgentOperationModel:
    await settled(bridge)
    [operation] = [item for item in await _operations(bridge, identity) if item.action == "prompt"]
    return operation


async def _start(control, key: str, agent: str, **extra):
    return await control.tool_outcome(
        "start_subtask",
        {"goal": f"Goal {key}", "executor": {"agent": agent, **extra.pop("executor", {})}, **extra},
        key,
    )


def _shared_view(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "keys": sorted(entry),
        "state": entry.get("state"),
        "online": entry.get("online"),
        "allowed": entry.get("allowed"),
    }


async def test_shared_instance_story(bridge, tmp_path):
    evidence: dict[str, Any] = {"cases": {}}
    cases = evidence["cases"]
    a = bridge.env.person
    b = await _person(bridge, "10002", "20001", "20002")
    c = await _person(bridge, "10003", "20001")
    a_conv, a_event = await _conversation_of_seed(bridge)
    g_b, g_b_event = await _conversation(bridge, "10002", "20001")
    g2_b, g2_b_event = await _conversation(bridge, "10002", "20002")
    g_c, g_c_event = await _conversation(bridge, "10003", "20001")
    assert g_b == g_c == a_conv and g2_b != g_b

    a_box = Peer(
        bridge,
        bridge.device["token"],
        [
            {"id": "shared-codex", "environment": ISOLATED},
            {
                "id": "host-codex",
                "environment": {**ISOLATED, "isolation": "none", "fingerprint": "host"},
            },
        ],
    )
    b_box = Peer(bridge, await _pair_connector(bridge, b), [{"id": "b-codex"}])
    await a_box.start()
    await b_box.start()
    client = ClientWorks(bridge.chat, {}, external_agents=bridge.service)
    app = FastAPI()
    install_identity_errors(app)
    attach_client_api(app, lambda: ClientApi(identity=bridge.chat, works=client))
    desks = {
        "A": {"Authorization": f"Bearer {bridge.chat_device['token']}"},
        "B": {"Authorization": f"Bearer {await _pair_desktop(bridge, b)}"},
        "C": {"Authorization": f"Bearer {await _pair_desktop(bridge, c)}"},
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://desktop"
    ) as http:
        desk = Desktop(http)
        try:
            await _story(
                bridge,
                desk,
                desks,
                a_box,
                b_box,
                cases,
                a,
                b,
                c,
                (g_b, g_b_event),
                (g2_b, g2_b_event),
                (g_c, g_c_event),
                a_event,
            )
        finally:
            _write(evidence)
            await a_box.close()
            await b_box.close()


async def _conversation_of_seed(bridge) -> tuple[str, int]:
    async with bridge.database.read_session() as reader:
        event = await reader.scalar(select(ChatEventModel).order_by(ChatEventModel.id).limit(1))
        return event.canonical_conversation_id, event.id


async def _story(bridge, desk, desks, a_box, b_box, cases, a, b, c, g_b, g2_b, g_c, a_event):
    # ---- S2 publication ----------------------------------------------------------------
    overview = (await desk.get("/client/v1/agent-shares", headers=desks["A"])).json()["data"]
    shareable = {item["label"] and item["instance_id"]: item for item in overview["instances"]}
    by_local = {
        item["environment"]["fingerprint"] if item["environment"] else None: item
        for item in overview["instances"]
    }
    shared_instance = by_local["environment-one"]["instance_id"]
    host_instance = by_local["host"]["instance_id"]
    [group] = [item for item in overview["groups"] if item["external_id"] == "20001"]
    members = {item["person_id"] for item in group["members"]}
    cases["S2"] = {
        "shareable": {
            "dedicated_container": by_local["environment-one"]["shareable"],
            "host": by_local["host"]["shareable"],
        },
        "group_members_listed": sorted(
            label for label, person in (("A", a), ("B", b), ("C", c)) if person in members
        ),
    }
    del shareable

    def body(instance: str, grantee: str, request: str | None = None) -> dict[str, Any]:
        return {
            "request_id": request or str(uuid4()),
            "instance_id": instance,
            "space_binding_id": group["space_binding_id"],
            "grantee_person_id": grantee,
            "label": "Project reviewer",
            "scope": PUBLISHED,
        }

    host = await desk.post(
        "/client/v1/agent-shares", json=body(host_instance, b), headers=desks["A"]
    )
    cases["S2"]["host_publish"] = host.json()["problem"]["code"]
    by_b = await desk.post(
        "/client/v1/agent-shares", json=body(shared_instance, c), headers=desks["B"]
    )
    cases["S2"]["non_owner_publish"] = by_b.json()["problem"]["code"]
    request = str(uuid4())
    published = await desk.post(
        "/client/v1/agent-shares", json=body(shared_instance, b, request), headers=desks["A"]
    )
    assert published.status_code == 200, published.text
    grant = published.json()["data"]
    replay = await desk.post(
        "/client/v1/agent-shares", json=body(shared_instance, b, request), headers=desks["A"]
    )
    cases["S2"]["replay_same_grant"] = replay.json()["data"]["id"] == grant["id"]
    received = (await desk.get("/client/v1/agent-shares", headers=desks["B"])).json()["data"]
    cases["S2"]["grantee_sees_received"] = [item["state"] for item in received["received"]]
    cases["S2"]["grantee_sees_owner_instances"] = [
        item for item in received["instances"] if item["instance_id"] == shared_instance
    ]

    # ---- S1 catalogs from each person and entry ---------------------------------------
    catalogs: dict[str, Any] = {}
    for label, person, (conversation, event) in (
        ("B_in_G", b, g_b),
        ("B_in_G2", b, g2_b),
        ("C_in_G", c, g_c),
        ("A_in_G", a, (g_b[0], a_event)),
    ):
        async with _work(bridge, person, conversation, event) as control:
            view = await control.tool_outcome("get_tasks", {"agents": {}}, f"agents-{label}")
            assert view.ok, view
            catalogs[label] = {
                "shared": [_shared_view(item) for item in view.data.get("shared", [])],
                "own_instances": len(view.data["instances"]),
            }
    cases["S1"] = catalogs

    # ---- S3 S4 S5 S9 B delegates to the share and to B's own instance ----------------
    own_b = (await bridge.http.get("/agents/v1/devices", headers=desks["B"])).json()["instances"][
        0
    ]["id"]
    async with _work(bridge, b, *g_b) as control:
        refusals = {}
        for name, extra in (
            ("wider_scope", {"scope": {"write_paths": ["/"]}}),
            ("session", {"session": "thread-from-native-store"}),
            ("fork", {"fork": True}),
            ("model", {"executor": {"model": "gpt-big"}}),
            ("cwd", {"cwd": "/home/owner"}),
            ("observe", {"relationship": "observe", "session": "x"}),
        ):
            outcome = await _start(control, f"refuse-{name}", grant["id"], **extra)
            refusals[name] = outcome.error_code
        narrowed = await _start(
            control, "narrow", grant["id"], scope={"write_paths": ["/srv/project/docs"]}
        )
        shared = await _start(control, "share", grant["id"])
        mine = await _start(control, "mine", own_b)
        assert shared.ok and mine.ok and narrowed.ok, (shared, mine, narrowed)
        shared_id, mine_id = shared.data["id"], mine.data["id"]
        narrowed_id = narrowed.data["id"]
        shared_op = await _prompt(bridge, shared_id)
        await _prompt(bridge, mine_id)
        [a_prompt] = [item for item in a_box.commands if item["id"] == shared_op.id]
        [b_prompt] = [item for item in b_box.commands if item["action"] == "prompt"]
        narrow_op = await _prompt(bridge, narrowed.data["id"])
        [narrow_prompt] = [item for item in a_box.commands if item["id"] == narrow_op.id]
        cases["S3"] = {
            "refusals": refusals,
            "shared_scope_is_published": a_prompt["arguments"]["scope"] == PUBLISHED,
            "narrowed_scope": narrow_prompt["arguments"]["scope"]["write_paths"],
            "own_instance_scope_full_access": b_prompt["arguments"]["scope"]["commands"] == ["*"],
        }
        cases["S5"] = {
            "prompt_keys": sorted(a_prompt["arguments"]),
            "prompt_is_brief_only": a_prompt["arguments"]["prompt"] == "Goal share",
        }
        parent_id = control.current["id"]
        records = await _rows(bridge, work, work.c.parent_work_id == parent_id)
        cases["S9"] = {"children_of_one_work": len(records)}
        cases["S12"] = {
            "actor_is_grantee": shared_op.actor_person_id == b,
            "grant_recorded": json.loads(shared_op.source_json).get("grant_id") == grant["id"],
        }

        # ---- S8 reach ---------------------------------------------------------------
        listing = await control.tool_outcome(
            "get_tasks", {"agents": {"agent": grant["id"]}}, "list-share"
        )
        by_instance = await control.tool_outcome(
            "get_tasks", {"agents": {"agent": shared_instance}}, "list-instance"
        )
        cases["S8"] = {
            "list_by_share_reference": listing.error_code,
            "list_by_instance": by_instance.error_code,
        }

        # ---- S6 resource approval goes to A only ------------------------------------
        await a_box.event(
            shared_op.id,
            "permission",
            {
                "native_request_id": "approve-1",
                "tool": "Bash",
                "native_request": {"command": "pytest -q"},
                "options": ["allow", "deny"],
            },
        )
        parent_inputs = await _rows(bridge, inputs, inputs.c.work_id == parent_id)
        record = await _record(bridge, shared_id)
        waited = await control.tool_outcome("wait", {"for": [{"run": shared_id}]}, "wait-share")
        read_share = (await control.tool_outcome("get_tasks", {"id": shared_id}, "read-share")).data
        events = read_share["timeline"]["events"]
        [permission] = [item for item in events if item["kind"] == "permission"]
        by_tool = await control.tool_outcome(
            "message_task",
            {"id": shared_id, "reply_to": permission["permission_id"], "answer": "allow"},
            "b-answers",
        )
        by_b_desk = await desk.post(
            f"/client/v1/works/{shared_id}/native-requests/{permission['permission_id']}/answer",
            json={"request_id": str(uuid4()), "option_id": "allow"},
            headers=desks["B"],
        )
        a_list = (await desk.get("/client/v1/agent-shares/requests", headers=desks["A"])).json()
        c_list = (await desk.get("/client/v1/agent-shares/requests", headers=desks["C"])).json()
        c_answer = await desk.post(
            f"/client/v1/agent-shares/requests/{permission['permission_id']}/answer",
            json={"request_id": str(uuid4()), "option_id": "allow"},
            headers=desks["C"],
        )
        answer = await desk.post(
            f"/client/v1/agent-shares/requests/{permission['permission_id']}/answer",
            json={"request_id": str(uuid4()), "option_id": "allow"},
            headers=desks["A"],
        )
        await settled(bridge)
        again = await desk.post(
            f"/client/v1/agent-shares/requests/{permission['permission_id']}/answer",
            json={"request_id": str(uuid4()), "option_id": "deny"},
            headers=desks["A"],
        )
        await settled(bridge)
        responds = [item for item in a_box.commands if item["action"] == "respond"]
        cases["S6"] = {
            "parent_inputs_after_approval_request": len(parent_inputs),
            "record_state": record["state"],
            "record_reason": record["reason"],
            "grantee_wait_ok": waited.ok,
            # B's Yuki can tell the owner in the group; the Desktop is not pushed.
            "grantee_card_names_owner_approval": "在等机主审批"
            in read_share["card"]["status_line"],
            "grantee_tool_answer": by_tool.error_code,
            "grantee_desktop_answer": by_b_desk.json().get("problem", {}).get("code"),
            "owner_list": [
                {"tool": item["tool"], "request": item["request"], "grantee": item["grantee"]}
                for item in a_list["data"]["requests"]
            ],
            "other_member_list": c_list["data"]["requests"],
            "other_member_answer": c_answer.json().get("problem", {}).get("code"),
            "owner_answer_status": answer.status_code,
            "owner_second_answer": again.json().get("problem", {}).get("code"),
            "responds_written": len(responds),
            "record_after_answer": (await _record(bridge, shared_id))["state"],
        }

        # ---- S7 business question goes to B's Work ----------------------------------
        await _set(bridge, parent_id, "waiting_external")
        await a_box.event(
            shared_op.id,
            "question",
            {
                "native_request_id": "ask-1",
                "question": "Which module first?",
                "options": ["a", "b"],
            },
        )
        woken = await _record(bridge, parent_id)
        question_inputs = await _rows(bridge, inputs, inputs.c.work_id == parent_id)
        card = json.loads(json.loads(question_inputs[-1]["payload_json"])["text"])
        a_after_question = (
            await desk.get("/client/v1/agent-shares/requests", headers=desks["A"])
        ).json()["data"]["requests"]
        await _set(bridge, parent_id, "running")
        replied = await control.tool_outcome(
            "message_task",
            {"id": shared_id, "reply_to": card["permission_id"], "answer": "a"},
            "b-replies",
        )
        await settled(bridge)
        cases["S7"] = {
            "parent_woken_state": woken["state"],
            "card_pending_type": card["pending"]["type"],
            "owner_requests_after_question": len(a_after_question),
            "grantee_answer_ok": replied.ok,
            "responds_written": len([i for i in a_box.commands if i["action"] == "respond"]),
        }

        # ---- result returns to B's Work ------------------------------------------------
        await a_box.event(
            shared_op.id, "completed", {"status": "completed", "text": "Review: two findings"}
        )
        done = await _record(bridge, shared_id)
        results = await _rows(bridge, children, children.c.work_id == shared_id)
        cases["result"] = {
            "record_state": done["state"],
            "parent_result_has_text": "two findings" in (results[0]["result_json"] or ""),
        }

    # ---- S9 A's own use of the same instance is unchanged ------------------------------
    async with _work(bridge, a, g_b[0], a_event) as control:
        own = await _start(control, "owner-own", shared_instance)
        assert own.ok, own
        own_op = await _prompt(bridge, own.data["id"])
        await a_box.event(own_op.id, "permission", {"native_request_id": "own-1", "tool": "Write"})
        owner_view = await control.tool_outcome("get_tasks", {"id": own.data["id"]}, "owner-read")
        cases["S9"]["owner_own_pending_answer_at"] = [
            item.get("answer_at") for item in owner_view.data["card"]["pending"]
        ] or [item.get("answer_at") for item in (await _pending(bridge, own.data["id"]))]
        own_prompt = next(item for item in a_box.commands if item["id"] == own_op.id)
        cases["S9"]["owner_own_scope_full_access"] = own_prompt["arguments"]["scope"][
            "commands"
        ] == ["*"]

    # ---- S4 other members and other groups -----------------------------------------------
    async with _work(bridge, c, *g_c) as control:
        by_c = await _start(control, "c-tries", grant["id"])
    async with _work(bridge, b, *g2_b) as control:
        from_g2 = await _start(control, "g2-tries", grant["id"])
    cases["S4"] = {"other_member": by_c.error_code, "other_group": from_g2.error_code}

    # ---- S10 revocation ------------------------------------------------------------------
    gate = asyncio.Event()
    original = bridge.service._dispatch

    async def held(identity, connection, command):
        if command["action"] == "prompt" and command["arguments"].get("prompt") == "Goal unsent":
            await gate.wait()
        await original(identity, connection, command)

    bridge.service._dispatch = held
    try:
        async with _work(bridge, b, *g_b) as control:
            running = await _start(control, "running", grant["id"])
            running_op = await _prompt(bridge, running.data["id"])
            await a_box.event(
                running_op.id,
                "permission",
                {"native_request_id": "approve-2", "tool": "Bash", "options": ["allow", "deny"]},
            )
            # S13: a second approval pending at the same time.
            await a_box.event(
                running_op.id,
                "permission",
                {"native_request_id": "approve-3", "tool": "Write", "options": ["allow", "deny"]},
            )
            # S14: a business question already pending at revocation.
            narrowed_op = await _prompt(bridge, narrowed_id)
            await a_box.event(
                narrowed_op.id,
                "question",
                {"native_request_id": "ask-pre", "question": "Which file?", "options": ["x"]},
            )
            pre_question_state = (await _record(bridge, narrowed_id))["state"]
            unsent = await _start(control, "unsent", grant["id"])
            assert unsent.ok, unsent
            parent_id = control.current["id"]
            await _set(bridge, parent_id, "waiting_external")
            revoked = await desk.post(
                f"/client/v1/agent-shares/{grant['id']}/revoke",
                json={"request_id": str(uuid4()), "stop": True},
                headers=desks["A"],
            )
            assert revoked.status_code == 200, revoked.text
            gate.set()
            await settled(bridge)
            revocation = revoked.json()["data"]
            unsent_ops = await _operations(bridge, unsent.data["id"])
            told = [
                json.loads(json.loads(item["payload_json"])["text"])
                for item in await _rows(bridge, inputs, inputs.c.work_id == parent_id)
            ]
            # S14: a question that arrives after revocation.
            before_late = len(await _rows(bridge, inputs, inputs.c.work_id == parent_id))
            await a_box.event(
                running_op.id,
                "question",
                {
                    "native_request_id": "ask-late",
                    "question": "late-secret-question",
                    "options": ["y"],
                },
            )
            late_cards = [
                json.loads(json.loads(item["payload_json"])["text"])
                for item in (await _rows(bridge, inputs, inputs.c.work_id == parent_id))[
                    before_late:
                ]
            ]
            late_question = {
                "record_state": (await _record(bridge, running.data["id"]))["state"],
                "cards_told": len(late_cards),
                "card_withheld": [item.get("withheld") for item in late_cards],
                "text_forwarded": "late-secret-question" in json.dumps(late_cards),
                "answerable_after": [
                    item["answer_at"] for item in await _pending(bridge, running.data["id"])
                ],
                "pending_question_record_state": (await _record(bridge, narrowed_id))["state"],
                "pending_question_answerable": [
                    item["answer_at"] for item in await _pending(bridge, narrowed_id)
                ],
            }
            await _set(bridge, parent_id, "running")
            late_wait = await control.tool_outcome(
                "wait", {"for": [{"run": running.data["id"]}]}, "late-wait"
            )
            late_question["grantee_wait_ok"] = late_wait.ok
            after_new = await _start(control, "after", grant["id"])
            after_input = await control.tool_outcome(
                "message_task", {"id": running.data["id"], "text": "one more"}, "after-input"
            )
            await settled(bridge)
            await a_box.event(
                running_op.id,
                "completed",
                {"status": "completed", "text": "late-secret-result"},
            )
            late = await _rows(bridge, children, children.c.work_id == running.data["id"])
            late_read = (
                await control.tool_outcome("get_tasks", {"id": running.data["id"]}, "late-read")
            ).data
            timeline = late_read["timeline"]
            cancels = [item for item in a_box.commands if item["action"] == "cancel"]
            denies = [
                item
                for item in a_box.commands
                if item["action"] == "respond" and item["arguments"].get("option_id") == "deny"
            ]
            cases["S10"] = {
                "revoke_state": revocation["state"],
                "told_records": revocation["told_records"],
                "pending_denied": len(revocation["denied"]),
                "deny_written": len(denies),
                "stop_requested": len(revocation["stopped"]),
                "cancel_written": len(cancels),
                "revocation_says_stopped": any(
                    "stopped" in str(item.get("status")) for item in revocation["stopped"]
                ),
                "unsent_receipt": json.loads(unsent_ops[0].result_json or "{}"),
                "unsent_prompt_written": any(
                    item["id"] == unsent_ops[0].id for item in a_box.commands
                ),
                "parent_told_kinds": sorted({str(item.get("kind")) for item in told}),
                "new_start_after_revoke": after_new.error_code,
                "new_input_after_revoke": after_input.error_code,
                "late_record_state": (await _record(bridge, running.data["id"]))["state"],
                "late_text_forwarded": "late-secret-result" in (late[0]["result_json"] or ""),
                "late_text_in_timeline": "late-secret-result" in json.dumps(timeline),
                "timeline_marks_revocation": "share_revoked_at" in timeline,
                "card_says_revoked": "机主已撤销这项共享" in late_read["card"]["status_line"],
                "revoke_status": revoked.status_code,
                "denied_permissions": len({item["permission_id"] for item in revocation["denied"]}),
                "owner_requests_after_revoke": len(
                    (await desk.get("/client/v1/agent-shares/requests", headers=desks["A"])).json()[
                        "data"
                    ]["requests"]
                ),
            }
            cases["S13"] = {
                key: cases["S10"][key]
                for key in (
                    "revoke_status",
                    "pending_denied",
                    "denied_permissions",
                    "deny_written",
                    "stop_requested",
                    "cancel_written",
                    "owner_requests_after_revoke",
                )
            }
            cases["S14"] = {"pre_question_state": pre_question_state, **late_question}
            regrant = await desk.post(
                "/client/v1/agent-shares", json=body(shared_instance, b), headers=desks["A"]
            )
            # The double gives every prompt one native session, so the still-live narrowed
            # delegation is the old record that could take new input.
            again = await control.tool_outcome(
                "message_task", {"id": narrowed_id, "text": "revive?"}, "revive"
            )
            old_reference = await _start(control, "old-reference", grant["id"])
            cases["S10"]["old_reference_after_regrant"] = old_reference.error_code
            cases["S10"]["regrant_state"] = regrant.json()["data"]["state"]
            cases["S10"]["old_record_input_after_regrant"] = again.error_code
            cases["S10"]["old_record_state_after_regrant"] = (
                await _record(bridge, running.data["id"])
            )["state"]
            cases["S10"]["unsent_record_state"] = (await _record(bridge, unsent.data["id"]))[
                "state"
            ]
            new_grant = regrant.json()["data"]["id"]

            # ---- S16 a held native owner on a revoked share (A×C card) ------------------
            third = await desk.post(
                "/client/v1/agent-shares", json=body(shared_instance, b), headers=desks["A"]
            )
            third_id = third.json()["data"]["id"]
            # Its own native session: no other live record holds it.
            a_box.native_session = "thread-follow"
            follow = await _start(control, "follow", third_id)
            assert follow.ok, follow
            follow_op = await _prompt(bridge, follow.data["id"])
            await settled(bridge)
            await a_box.event(follow_op.id, "completed", {"status": "completed", "text": "done"})
            entries = a_box.entries
            # The native process holds this run's owner and declares follow-ups.
            await a_box.publish_catalog(
                [
                    {
                        **entries[0],
                        "capabilities": [*a_box.capabilities, "followup"],
                        "owners": [follow_op.id],
                    },
                    *entries[1:],
                ]
            )

            async def follow_line() -> str:
                read = await control.tool_outcome(
                    "get_tasks", {"id": follow.data["id"]}, f"follow-{uuid4()}"
                )
                return str(read.data["card"]["status_line"])

            before_revoke = await follow_line()
            ended = await desk.post(
                f"/client/v1/agent-shares/{third_id}/revoke",
                json={"request_id": str(uuid4()), "stop": False},
                headers=desks["A"],
            )
            assert ended.status_code == 200, ended.text
            cases["S16"] = {"before_revoke": before_revoke, "after_revoke": await follow_line()}
            await a_box.publish_catalog(entries)
            del a_box.native_session
    finally:
        gate.set()
        bridge.service._dispatch = original

    # ---- S11 environment, rename and disconnect -------------------------------------------
    environment: dict[str, Any] = {}

    async def state() -> str:
        data = (await desk.get("/client/v1/agent-shares", headers=desks["A"])).json()["data"]
        return next(item["state"] for item in data["published"] if item["id"] == new_grant)

    await a_box.publish_catalog(
        [{"id": "shared-codex", "label": "Renamed", "environment": ISOLATED}]
    )
    environment["after_rename"] = await state()
    await a_box.close()
    environment["while_offline"] = await state()
    async with _work(bridge, b, *g_b) as control:
        offline = await _start(control, "offline", new_grant)
        await settled(bridge)
        offline_ops = await _operations(bridge, offline.data["id"]) if offline.ok else []
        environment["start_while_offline"] = {
            "ok": offline.ok,
            "error": offline.error_code,
            "record_state": (await _record(bridge, offline.data["id"]))["state"]
            if offline.ok
            else None,
            "operations": len(offline_ops),
        }
    a_box2 = Peer(
        bridge,
        bridge.device["token"],
        [{"id": "shared-codex", "environment": {**ISOLATED, "fingerprint": "environment-two"}}],
    )
    await a_box2.start()
    environment["after_environment_replaced"] = await state()
    async with _work(bridge, b, *g_b) as control:
        replaced = await _start(control, "replaced", new_grant)
        environment["start_after_replaced"] = replaced.error_code
    environment["prompts_written_after_replace"] = len(
        [item for item in a_box2.commands if item["action"] == "prompt"]
    )
    await a_box2.close()
    cases["S11"] = environment

    # ---- assertions, after the artifact holds every observation ---------------------------
    assert cases["S2"]["shareable"] == {"dedicated_container": True, "host": False}
    assert cases["S2"]["group_members_listed"] == ["A", "B", "C"]
    assert cases["S2"]["host_publish"] == "share_environment_not_isolated"
    assert cases["S2"]["non_owner_publish"] == "not_found"
    assert cases["S2"]["replay_same_grant"] is True
    assert cases["S2"]["grantee_sees_received"] == ["active"]
    assert cases["S2"]["grantee_sees_owner_instances"] == []
    assert [item["state"] for item in catalogs["B_in_G"]["shared"]] == ["active"]
    assert catalogs["B_in_G"]["shared"][0]["keys"] == [
        "agent",
        "allowed",
        "driver",
        "online",
        "provider",
        "scope",
        "shared_name",
        "state",
    ]
    assert catalogs["B_in_G2"]["shared"] == catalogs["C_in_G"]["shared"] == []
    assert catalogs["A_in_G"]["shared"] == []
    assert set(cases["S3"]["refusals"].values()) <= {
        "share_scope_exceeds",
        "share_new_delegation_only",
    } and all(cases["S3"]["refusals"].values())
    assert cases["S3"]["shared_scope_is_published"] is True
    assert cases["S3"]["narrowed_scope"] == ["/srv/project/docs"]
    assert cases["S3"]["own_instance_scope_full_access"] is True
    assert cases["S5"]["prompt_is_brief_only"] is True
    assert cases["S9"]["children_of_one_work"] == 3
    assert cases["S12"] == {"actor_is_grantee": True, "grant_recorded": True}
    assert cases["S8"]["list_by_share_reference"] and cases["S8"]["list_by_instance"]
    s6 = cases["S6"]
    assert s6["parent_inputs_after_approval_request"] == 0
    assert s6["record_state"] == "waiting_external"
    assert s6["record_reason"] == "resource_owner_approval"
    assert s6["grantee_wait_ok"] is True
    assert s6["grantee_card_names_owner_approval"] is True
    assert s6["grantee_tool_answer"] == "resource_approval_owner_only"
    assert s6["grantee_desktop_answer"] == "resource_approval_owner_only"
    assert s6["owner_list"] == [
        {"tool": "Bash", "request": {"command": "pytest -q"}, "grantee": "test-10002"}
    ]
    assert s6["other_member_list"] == [] and s6["other_member_answer"] == "not_found"
    assert s6["owner_answer_status"] == 200
    assert s6["owner_second_answer"] == "request_already_answered"
    assert s6["responds_written"] == 1
    assert cases["S7"]["parent_woken_state"] == "queued"
    assert cases["S7"]["card_pending_type"] == "question"
    assert cases["S7"]["owner_requests_after_question"] == 0
    assert cases["S7"]["grantee_answer_ok"] is True
    assert cases["S7"]["responds_written"] == 2
    assert cases["result"] == {"record_state": "completed", "parent_result_has_text": True}
    assert cases["S9"]["owner_own_pending_answer_at"] == ["yuki_or_user"]
    assert cases["S9"]["owner_own_scope_full_access"] is True
    assert cases["S4"]["other_member"] and cases["S4"]["other_group"]
    s10 = cases["S10"]
    assert s10["revoke_state"] == "revoked"
    # The narrowed delegation, the running one and the one still unsent.
    assert s10["told_records"] == 3
    cases["S15"] = await _plans(bridge)
    for name, plan in cases["S15"].items():
        assert any("ix_external_agent_operations_grant" in step for step in plan), (name, plan)
        assert not any(step.startswith("SCAN external_agent_operations") for step in plan), plan
    s13 = cases["S13"]
    assert s13["revoke_status"] == 200
    assert s13["pending_denied"] == 2 and s13["denied_permissions"] == 2
    assert s13["deny_written"] == 2
    assert s13["owner_requests_after_revoke"] == 0
    s14 = cases["S14"]
    assert s14["pre_question_state"] == "waiting_user"
    assert s14["pending_question_record_state"] == "waiting_external"
    assert s14["pending_question_answerable"] == []
    assert s14["record_state"] != "waiting_user"
    assert s14["cards_told"] == 1 and s14["card_withheld"] == ["share_revoked"]
    assert s14["text_forwarded"] is False
    assert s14["answerable_after"] == []
    assert s14["grantee_wait_ok"] is True
    assert s10["stop_requested"] >= 1 and s10["cancel_written"] >= 1
    assert s10["revocation_says_stopped"] is False
    assert s10["unsent_receipt"]["executed"] is False
    assert s10["unsent_prompt_written"] is False
    assert "external_agent_share_ended" in s10["parent_told_kinds"]
    assert s10["new_start_after_revoke"] == "share_revoked"
    assert s10["new_input_after_revoke"] == "share_revoked"
    assert s10["late_record_state"] == "completed"
    assert s10["late_text_forwarded"] is False
    assert s10["late_text_in_timeline"] is False
    assert s10["timeline_marks_revocation"] is True
    assert s10["card_says_revoked"] is True
    s16 = cases["S16"]
    # Control: with the owner held and follow-ups declared, the card promises one.
    assert "等它自己交回的下一份结果" in s16["before_revoke"]
    assert "等它自己交回的下一份结果" not in s16["after_revoke"]
    assert "它不会自己交回下一份结果" in s16["after_revoke"]
    assert "机主已撤销这项共享" in s16["after_revoke"]
    assert s10["regrant_state"] == "active"
    assert s10["old_record_input_after_regrant"] == "share_revoked"
    assert s10["old_record_state_after_regrant"] == "completed"
    assert s10["old_reference_after_regrant"] == "share_revoked"
    assert s10["unsent_record_state"] == "failed"
    assert environment["after_rename"] == "active"
    assert environment["while_offline"] == "active"
    # Offline is not a revocation: nothing is dispatched and the record fails with that
    # fact, while the grant itself stays active.
    assert environment["start_while_offline"]["record_state"] == "failed"
    assert environment["start_while_offline"]["operations"] == 0
    assert environment["after_environment_replaced"] == "environment_changed"
    assert environment["start_after_replaced"] == "share_environment_changed"
    assert environment["prompts_written_after_replace"] == 0


async def _plans(bridge) -> dict[str, list[str]]:
    """EXPLAIN QUERY PLAN of the grant lookups, built as sharing.py builds them."""
    from sqlalchemy import text

    from yuki.external_agents.db_models import GRANT_OF
    from yuki.runtime.work_repository import TERMINAL

    grant = "00000000-0000-4000-8000-000000000000"
    queries = {
        "owner_view_and_stop": select(AgentOperationModel.id).where(
            GRANT_OF == grant, AgentOperationModel.action.in_(("prompt", "queue"))
        ),
        "live_records": select(AgentOperationModel.work_id)
        .join(work, work.c.id == AgentOperationModel.work_id)
        .where(GRANT_OF == grant, work.c.state.not_in(TERMINAL))
        .distinct(),
        "owner_approvals": select(AgentOperationModel.work_id, GRANT_OF)
        .join(work, work.c.id == AgentOperationModel.work_id)
        .where(GRANT_OF.in_([grant, grant[:-1] + "1"]), work.c.state.not_in(TERMINAL))
        .distinct(),
    }
    plans: dict[str, list[str]] = {}
    async with bridge.database.read_session() as reader:
        for name, query in queries.items():
            sql = str(query.compile(compile_kwargs={"literal_binds": True}))
            rows = await reader.execute(text("EXPLAIN QUERY PLAN " + sql))
            plans[name] = [str(row[-1]) for row in rows]
    return plans


async def _set(bridge, identity: str, state: str) -> None:
    from sqlalchemy import update

    async with bridge.database.immediate_session() as writer:
        await writer.execute(update(work).where(work.c.id == identity).values(state=state))


async def _pending(bridge, identity: str) -> list[dict[str, Any]]:
    from yuki.external_agents.delegation import pending_requests

    async with bridge.database.read_session() as reader:
        return await pending_requests(reader, identity, "delegate")
