"""Letting another Person use my local agent instance (owner decisions of 2026-12-18).

Real TLS device WebSockets (two separately paired connectors, one per Person), the
real Client API over ASGI for three Desktops, real SQLite Work rows and the real Work
control tools. The native peers are explicit protocol doubles; no model is called.

A (``10001``) owns the computer. Its connector declares two instances: ``a-codex`` as
a 0.10.10 connector does (no ``environment``) and ``a-claude`` as 0.10.9 did on a host
(``environment.isolation: none``). B (``10002``) is the grantee, in group G
(``20001``), group G2 (``20002``) and a private chat. C (``10003``) is in G and a
private chat and holds no grant. M (``10005``) is granted, then merged into B. D
(``10006``) is disabled. The Claude double refuses, as the real driver does, an input
whose scope is not full on a session its process holds in auto mode.

Failure cases, written before the implementation:

F1  Eligibility: a configured instance of a 0.10.10 catalog (no ``environment``) or of a
    0.10.9 host catalog (``isolation: none``) is missing from the owner's list or
    cannot be published; the list still carries ``environment`` or ``shareable``.
F2  Publishing: a non-owner can publish or revoke; an unknown or disabled Person can be
    granted; replaying a ``request_id`` creates a second grant, or replaying it for
    another grantee returns the original one; the grantee sees the owner's instances.
F3  Ended facts: an instance removed from the catalog, or a revoked device, leaves the
    grant ``active`` or still lets the grantee start.
F4  Stable facts: a rename, a short disconnect or a connector upgrade (the catalog drops
    ``environment``) ends the grant; starting while offline dispatches something.
F5  Compatibility: the server still reads ``environment``: a changed 0.10.9 fingerprint
    ends a grant or stops a start.
F6  New delegation: the grantee's omitted scope is not full access on the device; cwd,
    model or an explicit scope are refused or do not reach the device.
F7  Others: C, from G or C's private chat, sees B's grants in ``shared[]``, or can start,
    resume or list sessions with a grant ID; B can use A's instance ID directly.
F8  Material: the prompt reaching A's computer carries more than the delegation brief.
F9  Owner: the owner's own delegation is not full access by default, or its approvals
    are not ``yuki_or_user``.
F10 One Work: B's own instance and a granted one cannot both serve one Work of B.
F11 Resume: resuming rewrites or recomputes the session's scope, loses the session or
    the resume flag; the Claude double holding a session in auto mode refuses the
    resume (``scope_conflict``) when the scope is omitted, or an input the device
    refused changes the scope the next resume inherits.
F12 Narrowed: resuming a narrowed session widens it; an explicitly wider scope is
    accepted; an explicitly narrower one is refused.
F13 Any entry: the grantee cannot start from a private chat, G or G2, cannot resume a
    session the owner opened in another conversation, or cannot list or read the
    instance's sessions (including the owner's own) with the grant ID.
F14 Facts: the owner's original record or operation (actor, source, receipt, scope)
    changes when B resumes; B's new operation is not B's, or carries no ``grant_id``.
F15 Occupancy: resuming while the original delegation still runs is not a conflict.
F16 After revocation: B can still resume or list; revocation changes the original
    session's operations; the owner can no longer resume; another grant stops too.
F17 Owner resumes B's session: treated as a grantee (``grant_id``, ``resource_owner``
    approvals) or not inheriting the scope B's input left on the session.
F18 Merge: after M is merged into B, B cannot use the grant made to M; a grant
    published to M after the merge does not name B.
F19 Approvals: a resource approval wakes B's parent, is answerable by B (tool or
    Desktop), is not listed for A, or is written twice; a question goes to A.
F20 Revocation: an input registered before revocation is written; new input is
    accepted; pending approvals are not each denied; the parent is not told once; late
    result or question text reaches B; the card still promises a next result; a new
    grant revives the old record. The summary, message page or child listing loses
    the last public message from before revocation or shows a later message or action.
    The card reveals late task descriptions or counts activity withheld on the timeline.
F21 Cost: the grantee's catalog, the session's latest input scope or a grant's
    operations and live records are found by a table scan.
F22 Contract: Client API revision is inconsistent; the publish body still has ``scope`` or
    ``space_binding_id``; ``shared[]`` still has ``scope`` or ``allowed`` lacks
    ``resume``, or exposes the owner's device; the overview has no candidate list.
L6  Observation of the owner's sessions stays refused on a grant; takeover is the
    ordinary resume of a session and is open.

The artifact ``test-results/shared-local-agent-e2e.json`` is written before the
assertions; it holds labels, states, booleans and scope shapes, never IDs or native
text, so repeated runs produce the same file.
"""

from __future__ import annotations

import asyncio
import json
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
from fastapi import FastAPI
from sqlalchemy import select, text, update
from tests.integration.test_external_agent_bridge import NativeComputer, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.support.account_observations import apply_observations, profile_message
from tests.support.canonical_identity import ensure_person, ensure_space
from tests.support.event_seed import seed_scoped_event
from tests.support.person_merge import merge_persons
from tests.support.work_sources import message_source
from websockets.asyncio.client import connect

from yuki.client_api.http import ClientApi, attach_client_api
from yuki.client_api.http_errors import install_identity_errors
from yuki.client_api.version import CLIENT_API_REVISION
from yuki.client_api.works import ClientWorks
from yuki.conversation.scope import ConversationScope
from yuki.external_agents.db_models import AgentOperationModel
from yuki.identity.db_models import CanonicalPersonModel
from yuki.persistence.models import ChatEventModel
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work

ARTIFACT = Path("test-results/shared-local-agent-e2e.json")
FULL = {"write_paths": ["/"], "network": True, "commands": ["*"]}
NARROW = {"write_paths": ["/srv/project"], "network": False, "commands": ["git", "pytest"]}
NARROWER = {"write_paths": ["/srv/project/docs"], "network": False, "commands": ["git"]}
WIDER = {"write_paths": ["/srv/project"], "network": True, "commands": ["git", "pytest"]}
HOST_0109 = {"isolation": "none", "evidence": [], "dedicated": False, "fingerprint": "host"}
NOT_FOUND = "external_agent_not_found"

EXPECTED: dict[str, Any] = {
    "F1": {
        "instances": [["Claude", "claude"], ["Codex", "codex"]],
        "instance_keys": ["device", "driver", "instance_id", "label"],
        "publish_no_environment_0110": 200,
        "publish_host_0109": 200,
    },
    "F2": {
        "replay_same_grant": True,
        "replay_other_grantee": "idempotency_conflict",
        "non_owner_publish": "not_found",
        "unknown_grantee": "not_found",
        "disabled_grantee": "not_found",
        "non_owner_revoke": "not_found",
        "grantee_received_states": ["active", "active"],
        "grantee_sees_owner_instances": False,
    },
    "F3": {
        "instance_removed_state": "instance_removed",
        "start_on_removed": "share_instance_removed",
        "device_revoked_state": "device_revoked",
        "start_on_revoked_device": "share_device_revoked",
    },
    "F4": {
        "after_rename": "active",
        "after_connector_upgrade": "active",
        "while_offline": "active",
        "start_while_offline": {"record_state": "failed", "operations": 0},
    },
    "F5": {"after_fingerprint_change": "active", "start_after_fingerprint_change": True},
    "F6": {
        "default_scope": FULL,
        "explicit_scope": NARROW,
        "options_reach_device": {"cwd": "/work/b", "model": "model-x"},
    },
    "F7": {
        "C_in_G": {"shared": [], "start": NOT_FOUND, "resume": NOT_FOUND, "list": NOT_FOUND},
        "C_private": {"shared": [], "start": NOT_FOUND, "resume": NOT_FOUND, "list": NOT_FOUND},
        "B_by_owner_instance": {"start": NOT_FOUND, "list": NOT_FOUND},
    },
    "F8": {"prompt_is_brief_only": True},
    "F9": {"owner_scope": FULL, "owner_answer_at": ["yuki_or_user"]},
    "F10": {"children_of_one_work": 3},
    "F11": {
        "inherited_full": FULL,
        "device_session": "owner-session",
        "device_resume": True,
        "claude_auto_explicit_narrow": "scope_conflict",
        "claude_auto_omitted_scope": {"ok": True, "scope": FULL},
    },
    "F12": {
        "inherited_narrow": NARROW,
        "explicit_wider": "session_scope_exceeds",
        "explicit_narrower": NARROWER,
    },
    "F13": {
        "catalog": {
            "private": ["active", "active"],
            "G": ["active", "active"],
            "G2": ["active", "active"],
        },
        "start": {"private": FULL, "G": FULL, "G2": FULL},
        "listed_owner_session": True,
        "read_owner_session": True,
        "resumed_from_private_opened_in_G": True,
        "resumed_from_G2_opened_in_G": True,
    },
    "F14": {
        "owner_operation_unchanged": True,
        "owner_record_unchanged": True,
        "grantee_actor": "B",
        "grantee_grant_recorded": True,
        "record_grant_recorded": True,
    },
    "F15": {"while_owner_runs": "conflict"},
    "F16": {
        "resume_after_revoke": "share_revoked",
        "list_after_revoke": "share_revoked",
        "original_session_unchanged": True,
        "owner_resume_after_revoke": True,
        "other_grant_still_usable": True,
    },
    "F17": {
        "owner_inherits": NARROW,
        "owner_grant_recorded": False,
        "owner_answer_at": ["yuki_or_user"],
    },
    "F18": {"merged_grant_usable": True, "published_to_merged_names": "B"},
    "F19": {
        "parent_inputs_after_permission": 0,
        "record_state": "waiting_external",
        "record_reason": "resource_owner_approval",
        "grantee_wait_ok": True,
        "card_names_owner_approval": True,
        "grantee_tool_answer": "resource_approval_owner_only",
        "grantee_desktop_answer": "resource_approval_owner_only",
        "owner_list": [{"tool": "Bash", "request": {"command": "pytest -q"}, "grantee": "B"}],
        "other_list": [],
        "other_answer": "not_found",
        "owner_answer_status": 200,
        "owner_second_answer": "request_already_answered",
        "responds_written": 1,
        "question_parent_state": "queued",
        "question_card_type": "question",
        "owner_requests_after_question": 0,
        "grantee_question_answer_ok": True,
        "result_to_parent": True,
    },
    "F20": {
        "revoke_status": 200,
        "revoke_state": "revoked",
        "told_records": 3,
        "pending_denied": 2,
        "deny_written": 2,
        "stop_requested": True,
        "revocation_says_stopped": False,
        "unsent_executed": False,
        "unsent_prompt_written": False,
        "parent_told_share_ended": True,
        "new_start_after_revoke": "share_revoked",
        "new_input_after_revoke": "share_revoked",
        "owner_requests_after_revoke": 0,
        "pending_question_record_state": "waiting_external",
        "pending_question_answerable": [],
        "late_question_cards": 1,
        "late_question_withheld": ["share_revoked"],
        "late_question_text_forwarded": False,
        "late_question_answerable": [],
        "late_wait_ok": True,
        "late_record_state": "completed",
        "late_text_forwarded": False,
        "late_text_in_timeline": False,
        "progress_preserved": {"summary": True, "messages": True, "child": True},
        "late_progress_leaked": False,
        "activity_matches_visible_event": True,
        "late_description_in_card": False,
        "card_matches_visible_events": True,
        "timeline_marks_revocation": True,
        "card_says_revoked": True,
        "regrant_state": "active",
        "old_record_input_after_regrant": "share_revoked",
        "old_reference_after_regrant": "share_revoked",
        "unsent_record_state": "failed",
        "follow_card_before": True,
        "follow_card_after": False,
        "follow_card_after_says_revoked": True,
    },
    "F21": {
        "grantee_catalog": {"index": "ix_external_agent_grants_grantee", "scan": False},
        "session_latest_input": {
            "index": "ix_external_agent_operations_session",
            "scan": False,
        },
        "grant_operations": {"index": "ix_external_agent_operations_grant", "scan": False},
        "grant_live_records": {"index": "ix_external_agent_operations_grant", "scan": False},
        "grant_approvals": {"index": "ix_external_agent_operations_grant", "scan": False},
    },
    "F22": {
        "api_revision": CLIENT_API_REVISION,
        "publish_body_fields": ["grantee_person_id", "instance_id", "label", "request_id"],
        "overview_keys": ["candidates", "instances", "published", "received"],
        "candidates": ["B", "C", "M"],
        "published_keys": [
            "created_at",
            "driver",
            "grantee",
            "id",
            "instance_id",
            "label",
            "operations",
            "revoked_at",
            "state",
        ],
        "received_keys": [
            "created_at",
            "driver",
            "id",
            "label",
            "provider",
            "revoked_at",
            "state",
        ],
        "shared_entry_keys": [
            "agent",
            "allowed",
            "driver",
            "online",
            "provider",
            "shared_name",
            "state",
        ],
        "shared_allowed": ["delegate", "resume"],
        "shared_exposes_device": False,
    },
    "L6": {"observe": "share_observe_owner_only", "takeover": {"ok": True, "scope": NARROWER}},
}


def _write(evidence: dict[str, Any]) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


class Peer(NativeComputer):
    """A connector paired by its own Person, declaring its own instances.

    For a Claude instance it keeps the real driver's rule: a session its process holds
    in auto mode (opened with a full scope) refuses an input whose scope is not full.
    """

    def __init__(self, bridge, token: str, instances: list[dict[str, Any]]):
        super().__init__(bridge)
        self.token = token
        self.entries = instances
        self.local_id = instances[0]["id"]
        self.auto_sessions: set[tuple[str, str]] = set()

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

    async def reply(self, message, result, *, error=None):
        claude = any(
            entry["id"] == message.get("instance_id") and entry.get("driver") == "claude"
            for entry in self.entries
        )
        if error is None and claude and message["action"] in {"prompt", "queue"}:
            session = message.get("session_id") or (result or {}).get("session_id")
            key = (message["instance_id"], str(session))
            full = message["arguments"].get("scope") == FULL
            if message.get("session_id") and key in self.auto_sessions and not full:
                error = {"code": "scope_conflict", "admitted": False}
            elif full:
                self.auto_sessions.add(key)
        await super().reply(message, None if error else result, error=error)


class Desktop:
    """A Desktop request never runs inside a Work activation, even when the test does."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def _outside(self, method: str, *args: Any, **kwargs: Any) -> httpx.Response:
        token = current_work_control.set(None)
        try:
            response: httpx.Response = await getattr(self.http, method)(*args, **kwargs)
            return response
        finally:
            current_work_control.reset(token)

    async def get(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return await self._outside("get", *args, **kwargs)

    async def post(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return await self._outside("post", *args, **kwargs)

    async def delete(self, *args: Any, **kwargs: Any) -> httpx.Response:
        return await self._outside("delete", *args, **kwargs)


def _problem(response: httpx.Response) -> str | None:
    return response.json().get("problem", {}).get("code")


async def _person(bridge, user_id: str, *groups: str, private: bool = False) -> str:
    async with bridge.database.immediate_session() as session:
        person = await ensure_person(session, user_id, display_name=f"user-{user_id}")
        for group_id in groups:
            await ensure_space(session, group_id)
    writer = ScopedEventLedgerUnitOfWork(bridge.database)
    for group_id in groups:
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
    if private:
        await seed_scoped_event(
            writer,
            scope=ConversationScope.private(bridge.env.bot.self_id, user_id),
            origin_key=f"inbound-{user_id}-private",
            sender_user_id=user_id,
            direction="inbound",
            content=f"private message from {user_id}",
        )
    return person


async def _conversation(bridge, origin_key: str) -> tuple[str, int]:
    async with bridge.database.read_session() as reader:
        event = await reader.scalar(
            select(ChatEventModel).where(ChatEventModel.origin_key == origin_key)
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
async def _work(bridge, person: str, entry: tuple[str, int]):
    conversation, event_id = entry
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
        lease, source_key=f"shared:{uuid4()}", source=source, goal="Goal of this Work"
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


async def _executor(bridge, identity) -> dict[str, Any]:
    [row] = await _rows(bridge, children, children.c.work_id == identity)
    return json.loads(row["executor_json"])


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


def _command(box: Peer, operation: AgentOperationModel) -> dict[str, Any]:
    return next(item for item in box.commands if item["id"] == operation.id)


async def _scope(bridge, box: Peer, outcome) -> Any:
    """What the device received as the scope of a start, or the start's refusal."""
    if not outcome.ok:
        return outcome.error_code
    return _command(box, await _prompt(bridge, outcome.data["id"]))["arguments"].get("scope")


async def _start(control, key: str, agent: str | None, **extra):
    return await control.tool_outcome(
        "start_subtask",
        {"goal": f"Goal {key}", "executor": {"agent": agent, **extra.pop("executor", {})}, **extra},
        key,
    )


async def _complete(bridge, box: Peer, identity: str) -> None:
    operation = await _prompt(bridge, identity)
    await box.event(operation.id, "completed", {"status": "completed", "text": "done"})
    await settled(bridge)


async def _session_of(bridge, identity: str) -> str:
    operation = await _prompt(bridge, identity)
    assert operation.session_id is not None
    return operation.session_id


async def _listed(control, agent: str, key: str) -> tuple[bool, list[str], str | None]:
    listing = await control.tool_outcome("get_tasks", {"agents": {"agent": agent}}, key)
    sessions = [item["id"] for item in listing.data.get("sessions", [])] if listing.ok else []
    return listing.ok, sessions, listing.error_code


def _row_facts(operation: AgentOperationModel) -> dict[str, Any]:
    return {
        "actor": operation.actor_person_id,
        "source": operation.source_json,
        "result": operation.result_json,
        "command": operation.command_json,
        "session": operation.session_id,
        "detached": operation.detached_at,
    }


async def _phase(cases: dict[str, Any], name: str, run) -> None:
    """Record what one phase observed; a crash is an observation, never hidden."""
    try:
        await run()
    except Exception as error:
        traceback.print_exc()
        cases.setdefault("_crashed", {})[name] = (
            f"{type(error).__name__}:{getattr(error, 'code', '')}"
        )


async def test_shared_local_agent_story(bridge):
    cases: dict[str, Any] = {}
    evidence: dict[str, Any] = {"cases": cases}
    a = bridge.env.person
    b = await _person(bridge, "10002", "20001", "20002", private=True)
    c = await _person(bridge, "10003", "20001", private=True)
    m = await _person(bridge, "10005", "20001")
    d = await _person(bridge, "10006", "20001")
    async with bridge.database.immediate_session() as session:
        await session.execute(
            update(CanonicalPersonModel).where(CanonicalPersonModel.id == d).values(enabled=False)
        )
    entries = {
        "a_g": await _conversation(bridge, "inbound"),
        "b_private": await _conversation(bridge, "inbound-10002-private"),
        "b_g": await _conversation(bridge, "inbound-10002-20001"),
        "b_g2": await _conversation(bridge, "inbound-10002-20002"),
        "c_g": await _conversation(bridge, "inbound-10003-20001"),
        "c_private": await _conversation(bridge, "inbound-10003-private"),
    }
    assert entries["a_g"][0] == entries["b_g"][0] == entries["c_g"][0]
    assert len({entries[key][0] for key in ("b_private", "b_g", "b_g2", "c_private")}) == 4
    a_box = Peer(
        bridge,
        bridge.device["token"],
        [
            {"id": "a-codex"},
            {"id": "a-claude", "label": "Claude", "driver": "claude", "environment": HOST_0109},
        ],
    )
    # The Codex instance declares a per-input model choice (F6).
    a_box.entries[0]["capabilities"] = [*a_box.capabilities, "model"]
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
    devices = (await bridge.http.get("/agents/v1/devices", headers=desks["B"])).json()
    ctx: dict[str, Any] = {
        "a": a,
        "b": b,
        "c": c,
        "m": m,
        "d": d,
        "labels": {a: "A", b: "B", c: "C", m: "M", d: "D"},
        "entries": entries,
        "a_box": a_box,
        "b_box": b_box,
        "b_own_instance": devices["instances"][0]["id"],
        "desks": desks,
        "grants": {},
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://desktop"
    ) as http:
        ctx["desk"] = Desktop(http)
        try:
            for name, phase in (
                ("publish", _publish),
                ("new_delegation", _new_delegation),
                ("owner_own", _owner_own),
                ("resume", _resume),
                ("others", _others),
                ("revocation", _revocation),
                ("merge", _merge),
                ("states", _states),
                ("plans", _plans),
            ):
                await _phase(cases, name, lambda phase=phase: phase(bridge, ctx, cases))
        finally:
            passed = {name: cases.get(name) == expected for name, expected in EXPECTED.items()}
            evidence["passed"] = passed
            evidence["cases_passed"] = sorted(name for name, ok in passed.items() if ok)
            evidence["cases_failed"] = sorted(name for name, ok in passed.items() if not ok)
            evidence["all_cases_passed"] = all(passed.values()) and "_crashed" not in cases
            _write(evidence)
            await ctx["a_box"].close()
            await b_box.close()
    failed = {
        name: {"expected": EXPECTED[name], "observed": cases.get(name)}
        for name in evidence["cases_failed"]
    }
    assert not cases.get("_crashed"), cases.get("_crashed")
    assert not failed, json.dumps(failed, ensure_ascii=False, indent=1, sort_keys=True)


# ---- phases ------------------------------------------------------------------------------


async def _publish(bridge, ctx, cases):
    """F1 F2 F22: any configured instance is published by its owner to a valid Person."""
    from yuki.client_api.openapi import client_openapi

    desk, desks, labels = ctx["desk"], ctx["desks"], ctx["labels"]
    b, c, d, m = ctx["b"], ctx["c"], ctx["d"], ctx["m"]
    overview = (await desk.get("/client/v1/agent-shares", headers=desks["A"])).json()["data"]
    by_label = {item["label"]: item for item in overview["instances"]}
    codex, claude = by_label["Codex"]["instance_id"], by_label["Claude"]["instance_id"]
    ctx["instances"] = {"codex": codex, "claude": claude}
    ctx["a_device"] = by_label["Codex"]["device"]["id"]

    def body(instance: str, grantee: str, request: str | None = None) -> dict[str, Any]:
        return {
            "request_id": request or str(uuid4()),
            "instance_id": instance,
            "grantee_person_id": grantee,
            "label": "Project reviewer",
        }

    ctx["body"] = body
    request = str(uuid4())
    published_codex = await desk.post(
        "/client/v1/agent-shares", json=body(codex, b, request), headers=desks["A"]
    )
    published_claude = await desk.post(
        "/client/v1/agent-shares", json=body(claude, b), headers=desks["A"]
    )
    cases["F1"] = {
        "instances": sorted([item["label"], item["driver"]] for item in overview["instances"]),
        "instance_keys": sorted(overview["instances"][0]),
        "publish_no_environment_0110": published_codex.status_code,
        "publish_host_0109": published_claude.status_code,
    }
    # A change on this peer only invalidates the owner and its current grantees.
    hints = bridge.database.commit_hints
    queues = [hints.subscribe() for _ in range(3)]
    try:
        owner, grantee, unrelated = [
            hints.follow_receipts(queue, set(), {person})
            for queue, person in zip(queues, (ctx["a"], b, c), strict=True)
        ]
        box = ctx["a_box"]
        await box.publish_catalog(box.entries)
        assert owner == {"agent-shares", "computer-access"}
        assert "agent-shares" in grantee and not unrelated
    finally:
        for queue in queues:
            hints.unsubscribe(queue)
    grant = published_codex.json()["data"]
    ctx["grants"] = {"codex": grant["id"], "claude": published_claude.json()["data"]["id"]}
    replay = await desk.post(
        "/client/v1/agent-shares", json=body(codex, b, request), headers=desks["A"]
    )
    other = await desk.post(
        "/client/v1/agent-shares", json=body(codex, c, request), headers=desks["A"]
    )
    by_b = await desk.post("/client/v1/agent-shares", json=body(codex, c), headers=desks["B"])
    unknown = await desk.post(
        "/client/v1/agent-shares", json=body(codex, str(uuid4())), headers=desks["A"]
    )
    disabled = await desk.post("/client/v1/agent-shares", json=body(codex, d), headers=desks["A"])
    b_revokes = await desk.post(
        f"/client/v1/agent-shares/{grant['id']}/revoke",
        json={"request_id": str(uuid4())},
        headers=desks["B"],
    )
    received = (await desk.get("/client/v1/agent-shares", headers=desks["B"])).json()["data"]
    cases["F2"] = {
        "replay_same_grant": replay.json().get("data", {}).get("id") == grant["id"],
        "replay_other_grantee": _problem(other),
        "non_owner_publish": _problem(by_b),
        "unknown_grantee": _problem(unknown),
        "disabled_grantee": _problem(disabled),
        "non_owner_revoke": _problem(b_revokes),
        "grantee_received_states": [item["state"] for item in received["received"]],
        "grantee_sees_owner_instances": any(
            item["instance_id"] in (codex, claude) for item in received["instances"]
        ),
    }
    # M is granted before being merged into B (F18).
    to_m = await desk.post("/client/v1/agent-shares", json=body(codex, m), headers=desks["A"])
    ctx["grants"]["m"] = to_m.json()["data"]["id"]
    contract = client_openapi()
    cases.setdefault("F22", {}).update(
        api_revision=contract["info"]["x-yuki-api-revision"],
        publish_body_fields=sorted(
            contract["components"]["schemas"]["SharePublishBody"]["properties"]
        ),
        overview_keys=sorted(overview),
        candidates=sorted(
            labels.get(item["person_id"], "?") for item in overview.get("candidates", [])
        ),
        published_keys=sorted(grant),
        received_keys=sorted(received["received"][0]),
    )


async def _new_delegation(bridge, ctx, cases):
    """F6 F8 F10 F13 F19 F22: the grantee starts from any entry, like the owner."""
    a_box, b, entries = ctx["a_box"], ctx["b"], ctx["entries"]
    grant = ctx["grants"]["codex"]
    catalogs: dict[str, Any] = {}
    starts: dict[str, Any] = {}
    shared_entry: dict[str, Any] = {}
    for label, entry in (("private", "b_private"), ("G", "b_g"), ("G2", "b_g2")):
        a_box.native_session = f"b-new-{label}"
        async with _work(bridge, b, entries[entry]) as control:
            view = await control.tool_outcome("get_tasks", {"agents": {}}, f"agents-{label}")
            shared = view.data.get("shared", []) if view.ok else []
            catalogs[label] = [item["state"] for item in shared]
            shared_entry = shared[0] if shared else shared_entry
            started = await _start(control, f"start-{label}", grant)
            starts[label] = await _scope(bridge, a_box, started)
            if label == "private" and started.ok:
                prompt = _command(a_box, await _prompt(bridge, started.data["id"]))
                cases["F8"] = {
                    "prompt_is_brief_only": prompt["arguments"]["prompt"] == "Goal start-private"
                }
                await _complete(bridge, a_box, started.data["id"])
                a_box.native_session = "b-options"
                options = await _start(
                    control,
                    "options",
                    grant,
                    cwd="/work/b",
                    executor={"model": "model-x"},
                    scope=NARROW,
                )
                arguments = (
                    _command(a_box, await _prompt(bridge, options.data["id"]))["arguments"]
                    if options.ok
                    else {}
                )
                cases["F6"] = {
                    "default_scope": starts["private"],
                    "explicit_scope": arguments.get("scope"),
                    "options_reach_device": {
                        "cwd": arguments.get("cwd"),
                        "model": arguments.get("model"),
                    },
                }
                if options.ok:
                    ctx["b_options_session"] = await _session_of(bridge, options.data["id"])
                    await _complete(bridge, a_box, options.data["id"])
                own = await _start(control, "own", ctx["b_own_instance"])
                if own.ok:
                    await _prompt(bridge, own.data["id"])
                cases["F10"] = {
                    "children_of_one_work": len(
                        await _rows(bridge, work, work.c.parent_work_id == control.current["id"])
                    )
                }
            if label == "G" and started.ok:
                await _phase(
                    cases,
                    "approvals",
                    lambda control=control, started=started: _approvals(
                        bridge, ctx, cases, control, started.data["id"]
                    ),
                )
            if label == "G2" and started.ok:
                await _complete(bridge, a_box, started.data["id"])
    cases.setdefault("F13", {}).update(catalog=catalogs, start=starts)
    cases.setdefault("F22", {}).update(
        shared_entry_keys=sorted(shared_entry),
        shared_allowed=shared_entry.get("allowed"),
        shared_exposes_device=any("device" in key for key in shared_entry),
    )


async def _approvals(bridge, ctx, cases, control, shared_id):
    """F19: resource approvals go to the owner's Desktop, questions to B's Work."""
    a_box, desk, desks = ctx["a_box"], ctx["desk"], ctx["desks"]
    shared_op = await _prompt(bridge, shared_id)
    parent_id = control.current["id"]
    await a_box.event(
        shared_op.id,
        "permission",
        {
            "native_request_id": "approve-1",
            "native_method": "item/commandExecution/requestApproval",
            "tool": "Bash",
            "native_request": {"command": "pytest -q"},
            "options": ["allow", "deny"],
        },
    )
    parent_inputs = await _rows(bridge, inputs, inputs.c.work_id == parent_id)
    record = await _record(bridge, shared_id)
    waited = await control.tool_outcome("wait", {"for": [{"run": shared_id}]}, "wait-share")
    read = (
        await control.tool_outcome("get_tasks", {"view": "timeline", "id": shared_id}, "read-share")
    ).data
    [permission] = [item for item in read["timeline"]["events"] if item["kind"] == "permission"]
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
    names = {"user-10002": "B", "test-10002": "B"}
    a_list = (await desk.get("/client/v1/agent-shares/requests", headers=desks["A"])).json()
    c_list = (await desk.get("/client/v1/agent-shares/requests", headers=desks["C"])).json()
    assert a_list["data"]["requests"][0]["native_method"] == "item/commandExecution/requestApproval"
    c_answer = await desk.post(
        f"/client/v1/agent-shares/requests/{permission['permission_id']}/answer",
        json={"request_id": str(uuid4()), "option_id": "allow"},
        headers=desks["C"],
    )
    answer_path = f"/client/v1/agent-shares/requests/{permission['permission_id']}/answer"
    choice_id = str(uuid4())
    answer = await desk.post(
        answer_path,
        json={"request_id": choice_id, "option_id": "allow"},
        headers=desks["A"],
    )
    assert answer.json()["data"]["settlement"] in {"in_flight", "submitted"}
    await settled(bridge)
    receipt = await desk.get(answer_path, params={"request_id": choice_id}, headers=desks["A"])
    assert receipt.json()["data"] == {"settlement": "submitted"}
    for other in ("B", "C"):
        denied = await desk.get(answer_path, params={"request_id": choice_id}, headers=desks[other])
        assert denied.status_code == 404
    await settled(bridge)
    again = await desk.post(
        f"/client/v1/agent-shares/requests/{permission['permission_id']}/answer",
        json={"request_id": str(uuid4()), "option_id": "deny"},
        headers=desks["A"],
    )
    await settled(bridge)
    responds = [item for item in a_box.commands if item["action"] == "respond"]
    observed = {
        "parent_inputs_after_permission": len(parent_inputs),
        "record_state": record["state"],
        "record_reason": record["reason"],
        "grantee_wait_ok": waited.ok,
        "card_names_owner_approval": "在等机主审批" in read["card"]["status_line"],
        "grantee_tool_answer": by_tool.error_code,
        "grantee_desktop_answer": _problem(by_b_desk),
        "owner_list": [
            {
                "tool": item["tool"],
                "request": item["request"],
                "grantee": names.get(item["grantee"], item["grantee"]),
            }
            for item in a_list["data"]["requests"]
        ],
        "other_list": c_list["data"]["requests"],
        "other_answer": _problem(c_answer),
        "owner_answer_status": answer.status_code,
        "owner_second_answer": _problem(again),
        "responds_written": len(responds),
    }
    await _set(bridge, parent_id, "waiting_external")
    await a_box.event(
        shared_op.id,
        "question",
        {"native_request_id": "ask-1", "question": "Which module?", "options": ["a", "b"]},
    )
    woken = await _record(bridge, parent_id)
    question_inputs = await _rows(bridge, inputs, inputs.c.work_id == parent_id)
    card = json.loads(json.loads(question_inputs[-1]["payload_json"])["text"])
    a_after = (await desk.get("/client/v1/agent-shares/requests", headers=desks["A"])).json()
    await _set(bridge, parent_id, "running")
    replied = await control.tool_outcome(
        "message_task",
        {"id": shared_id, "reply_to": card["permission_id"], "answer": "a"},
        "b-replies",
    )
    await settled(bridge)
    await a_box.event(
        shared_op.id, "completed", {"status": "completed", "text": "Review: two findings"}
    )
    results = await _rows(bridge, children, children.c.work_id == shared_id)
    cases["F19"] = {
        **observed,
        "question_parent_state": woken["state"],
        "question_card_type": card["pending"]["type"],
        "owner_requests_after_question": len(a_after["data"]["requests"]),
        "grantee_question_answer_ok": replied.ok,
        "result_to_parent": "two findings" in (results[0]["result_json"] or ""),
    }


async def _owner_own(bridge, ctx, cases):
    """F9: the owner's own delegation on the same instance is unchanged."""
    a_box = ctx["a_box"]
    a_box.native_session = "owner-own"
    async with _work(bridge, ctx["a"], ctx["entries"]["a_g"]) as control:
        own = await _start(control, "owner-own", ctx["instances"]["codex"])
        operation = await _prompt(bridge, own.data["id"])
        await a_box.event(
            operation.id, "permission", {"native_request_id": "own-1", "tool": "Write"}
        )
        cases["F9"] = {
            "owner_scope": _command(a_box, operation)["arguments"]["scope"],
            "owner_answer_at": [
                item["answer_at"] for item in await _pending(bridge, own.data["id"])
            ],
        }
        await a_box.event(operation.id, "completed", {"status": "completed", "text": "done"})
        await settled(bridge)


async def _resume(bridge, ctx, cases):
    """F11-F15 F17 L6: the grantee lists and resumes the instance's sessions."""
    a_box, a, b, entries = ctx["a_box"], ctx["a"], ctx["b"], ctx["entries"]
    codex, grant, labels = ctx["instances"]["codex"], ctx["grants"]["codex"], ctx["labels"]
    # The owner opens a full session in G; B resumes it from its private chat.
    a_box.native_session = "owner-session"
    async with _work(bridge, a, entries["a_g"]) as control:
        owner_full = await _start(control, "owner-full", codex)
        full_session = await _session_of(bridge, owner_full.data["id"])
        ctx["full_session"] = full_session
        async with _work(bridge, b, entries["b_private"]) as b_control:
            busy = await _start(b_control, "resume-busy", grant, session=full_session)
        cases["F15"] = {"while_owner_runs": busy.error_code}
        await _complete(bridge, a_box, owner_full.data["id"])
    owner_op = await _prompt(bridge, owner_full.data["id"])
    owner_before = _row_facts(owner_op)
    owner_record_before = await _record(bridge, owner_full.data["id"])

    async with _work(bridge, b, entries["b_private"]) as control:
        listed_ok, listed, _ = await _listed(control, grant, "list-private")
        read = await control.tool_outcome(
            "get_tasks", {"agents": {"agent": grant, "session": full_session}}, "read-session"
        )
        resumed = await _start(control, "resume-full", grant, session=full_session)
        operation = await _prompt(bridge, resumed.data["id"]) if resumed.ok else None
        command = _command(a_box, operation) if operation is not None else {"arguments": {}}
        if resumed.ok:
            await _complete(bridge, a_box, resumed.data["id"])
        executor = await _executor(bridge, resumed.data["id"]) if resumed.ok else {}
    owner_after = _row_facts(await _prompt(bridge, owner_full.data["id"]))
    owner_record_after = await _record(bridge, owner_full.data["id"])
    cases["F14"] = {
        "owner_operation_unchanged": owner_before == owner_after,
        "owner_record_unchanged": owner_record_before == owner_record_after,
        "grantee_actor": labels.get(operation.actor_person_id) if operation else None,
        "grantee_grant_recorded": operation is not None
        and json.loads(operation.source_json).get("grant_id") == grant,
        "record_grant_recorded": executor.get("grant_id") == grant,
    }
    f11: dict[str, Any] = {
        "inherited_full": command["arguments"].get("scope"),
        "device_session": command.get("session_id"),
        "device_resume": command["arguments"].get("resume"),
    }

    # The owner opens a narrowed session in G; B resumes it from G2.
    a_box.native_session = "owner-narrow"
    async with _work(bridge, a, entries["a_g"]) as control:
        owner_narrow = await _start(control, "owner-narrow", codex, scope=NARROW)
        narrow_session = await _session_of(bridge, owner_narrow.data["id"])
        await _complete(bridge, a_box, owner_narrow.data["id"])
    async with _work(bridge, b, entries["b_g2"]) as control:
        g2_listed_ok, g2_listed, _ = await _listed(control, grant, "list-g2")
        inherited = await _start(control, "resume-narrow", grant, session=narrow_session)
        inherited_scope = await _scope(bridge, a_box, inherited)
        if inherited.ok:
            await _complete(bridge, a_box, inherited.data["id"])
        wider = await _start(control, "resume-wider", grant, session=narrow_session, scope=WIDER)
        narrower = await _start(
            control, "resume-narrower", grant, session=narrow_session, scope=NARROWER
        )
        narrower_scope = await _scope(bridge, a_box, narrower)
        if narrower.ok:
            await _complete(bridge, a_box, narrower.data["id"])
        # L6: takeover is the ordinary resume of a session; observation stays the owner's.
        takeover = await _start(
            control, "takeover", grant, session=narrow_session, relationship="takeover"
        )
        takeover_scope = await _scope(bridge, a_box, takeover) if takeover.ok else None
        if takeover.ok:
            await _complete(bridge, a_box, takeover.data["id"])
        observe = await _start(
            control, "observe", grant, session=narrow_session, relationship="observe"
        )
    cases["F12"] = {
        "inherited_narrow": inherited_scope,
        "explicit_wider": wider.error_code,
        "explicit_narrower": narrower_scope,
    }
    cases["L6"] = {
        "observe": observe.error_code,
        "takeover": {"ok": takeover.ok, "scope": takeover_scope},
    }
    cases.setdefault("F13", {}).update(
        listed_owner_session=listed_ok
        and g2_listed_ok
        and full_session in listed
        and narrow_session in g2_listed,
        read_owner_session=read.ok,
        resumed_from_private_opened_in_G=resumed.ok,
        resumed_from_G2_opened_in_G=inherited.ok,
    )

    # F17: the owner resumes the session B opened (B's input there was narrowed).
    a_box.native_session = "b-options"
    async with _work(bridge, a, entries["a_g"]) as control:
        owner_resume = await _start(
            control, "owner-resume-b", codex, session=ctx["b_options_session"]
        )
        operation = await _prompt(bridge, owner_resume.data["id"])
        await a_box.event(
            operation.id, "permission", {"native_request_id": "own-2", "tool": "Write"}
        )
        cases["F17"] = {
            "owner_inherits": _command(a_box, operation)["arguments"]["scope"],
            "owner_grant_recorded": "grant_id" in json.loads(operation.source_json)
            or "grant_id" in await _executor(bridge, owner_resume.data["id"]),
            "owner_answer_at": [
                item["answer_at"] for item in await _pending(bridge, owner_resume.data["id"])
            ],
        }
        await a_box.event(operation.id, "completed", {"status": "completed", "text": "done"})
        await settled(bridge)

    # F11: the Claude double holds the owner's session in auto mode.
    a_box.local_id, a_box.native_session = "a-claude", "claude-auto"
    try:
        async with _work(bridge, a, entries["a_g"]) as control:
            owner_claude = await _start(control, "owner-claude", ctx["instances"]["claude"])
            claude_session = await _session_of(bridge, owner_claude.data["id"])
            await _complete(bridge, a_box, owner_claude.data["id"])
        async with _work(bridge, b, entries["b_private"]) as control:
            narrow = await _start(
                control,
                "claude-narrow",
                ctx["grants"]["claude"],
                session=claude_session,
                scope=NARROW,
            )
            narrow_result = (
                json.loads((await _prompt(bridge, narrow.data["id"])).result_json or "{}")
                if narrow.ok
                else {"error": {"code": narrow.error_code}}
            )
            omitted = await _start(
                control, "claude-omitted", ctx["grants"]["claude"], session=claude_session
            )
            omitted_scope = await _scope(bridge, a_box, omitted)
            omitted_result = (
                json.loads((await _prompt(bridge, omitted.data["id"])).result_json or "{}")
                if omitted.ok
                else {}
            )
            if omitted.ok:
                await _complete(bridge, a_box, omitted.data["id"])
    finally:
        a_box.local_id = "a-codex"
    cases["F11"] = {
        **f11,
        "claude_auto_explicit_narrow": (narrow_result.get("error") or {}).get("code"),
        "claude_auto_omitted_scope": {
            "ok": omitted.ok and "error" not in omitted_result,
            "scope": omitted_scope,
        },
    }


async def _others(bridge, ctx, cases):
    """F7: nobody else reaches a grant, from any entry; B does not reach A's instance."""
    c, b, entries, grant = ctx["c"], ctx["b"], ctx["entries"], ctx["grants"]["codex"]
    observed: dict[str, Any] = {}
    for label, entry in (("C_in_G", "c_g"), ("C_private", "c_private")):
        async with _work(bridge, c, entries[entry]) as control:
            view = await control.tool_outcome("get_tasks", {"agents": {}}, f"c-agents-{label}")
            start = await _start(control, f"c-start-{label}", grant)
            resume = await _start(control, f"c-resume-{label}", grant, session=ctx["full_session"])
            _, _, listed = await _listed(control, grant, f"c-list-{label}")
            observed[label] = {
                "shared": view.data.get("shared", []),
                "start": start.error_code,
                "resume": resume.error_code,
                "list": listed,
            }
    async with _work(bridge, b, entries["b_private"]) as control:
        direct = await _start(control, "b-direct", ctx["instances"]["codex"])
        _, _, listed = await _listed(control, ctx["instances"]["codex"], "b-direct-list")
        observed["B_by_owner_instance"] = {"start": direct.error_code, "list": listed}
    cases["F7"] = observed


async def _revocation(bridge, ctx, cases):
    """F16 F20: revocation stops new input from B and nothing of the owner's."""
    a_box, desk, desks, b, a = ctx["a_box"], ctx["desk"], ctx["desks"], ctx["b"], ctx["a"]
    grant, codex = ctx["grants"]["codex"], ctx["instances"]["codex"]
    gate = asyncio.Event()
    original = bridge.service._dispatch

    async def held(identity, connection, command):
        if command["action"] == "prompt" and command["arguments"].get("prompt") == "Goal unsent":
            await gate.wait()
        await original(identity, connection, command)

    bridge.service._dispatch = held
    observed: dict[str, Any] = {}
    try:
        async with _work(bridge, b, ctx["entries"]["b_g"]) as control:
            a_box.native_session = "revoke-running"
            running = await _start(control, "running", grant)
            running_op = await _prompt(bridge, running.data["id"])

            async def report(text: str) -> None:
                await a_box.event(
                    running_op.id,
                    "progress",
                    {
                        "native_method": "item/completed",
                        "item": {"type": "agentMessage", "id": text, "text": text},
                        "text": text,
                    },
                )

            await report("visible-update")
            for request, tool in (("approve-2", "Bash"), ("approve-3", "Write")):
                await a_box.event(
                    running_op.id,
                    "permission",
                    {"native_request_id": request, "tool": tool, "options": ["allow", "deny"]},
                )
            a_box.native_session = "revoke-asking"
            asking = await _start(control, "asking", grant)
            asking_op = await _prompt(bridge, asking.data["id"])
            await a_box.event(
                asking_op.id,
                "question",
                {"native_request_id": "ask-pre", "question": "Which file?", "options": ["x"]},
            )
            unsent = await _start(control, "unsent", grant)
            parent_id = control.current["id"]
            await _set(bridge, parent_id, "waiting_external")
            owner_session_before = [
                _row_facts(item) for item in await _session_operations(bridge, ctx["full_session"])
            ]
            revoked = await desk.post(
                f"/client/v1/agent-shares/{grant}/revoke",
                json={"request_id": str(uuid4()), "stop": True},
                headers=desks["A"],
            )
            gate.set()
            await settled(bridge)
            revocation = revoked.json()["data"]
            unsent_ops = await _operations(bridge, unsent.data["id"])
            told = [
                json.loads(json.loads(item["payload_json"])["text"])
                for item in await _rows(bridge, inputs, inputs.c.work_id == parent_id)
            ]
            before_late = len(told)
            a_box.native_session = "revoke-running"
            await report("late-secret-progress")
            await a_box.event(
                running_op.id,
                "question",
                {"native_request_id": "ask-late", "question": "late-secret", "options": ["y"]},
            )
            late_cards = [
                json.loads(json.loads(item["payload_json"])["text"])
                for item in (await _rows(bridge, inputs, inputs.c.work_id == parent_id))[
                    before_late:
                ]
            ]
            await _set(bridge, parent_id, "running")
            late_wait = await control.tool_outcome(
                "wait", {"for": [{"run": running.data["id"]}]}, "late-wait"
            )
            after_new = await _start(control, "after", grant)
            after_input = await control.tool_outcome(
                "message_task", {"id": running.data["id"], "text": "one more"}, "after-input"
            )
            await settled(bridge)
            await a_box.event(
                running_op.id, "completed", {"status": "completed", "text": "late-secret-result"}
            )
            await a_box.event(
                running_op.id,
                "progress",
                {
                    "native_task": {
                        "frame": "started",
                        "task_id": "after-revoke",
                        "task_type": "local_agent",
                        "description": "withheld-background-job",
                    }
                },
            )
            late = await _rows(bridge, children, children.c.work_id == running.data["id"])

            async def read(key: str, **args: Any) -> dict[str, Any]:
                result = await control.tool_outcome("get_tasks", args, key)
                assert result.ok, result
                return result.data

            record = running.data["id"]
            late_read = await read("late-read", id=record, view="timeline")
            summary = await read("late-summary", id=record)
            messages = await read("late-messages", id=record, view="messages")
            listing = await read("late-list", parent=parent_id, status="all")
            child = next(item for item in listing["tasks"] if item["id"] == record)
            projections = {"summary": summary, "messages": messages, "child": child}
            visible = late_read["timeline"]["events"]
            cards = [summary["card"], late_read["card"]]
            cancels = [item for item in a_box.commands if item["action"] == "cancel"]
            denies = [
                item
                for item in a_box.commands
                if item["action"] == "respond" and item["arguments"].get("option_id") == "deny"
            ]
            requests_after = (
                await desk.get("/client/v1/agent-shares/requests", headers=desks["A"])
            ).json()["data"]["requests"]
            observed = {
                "revoke_status": revoked.status_code,
                "revoke_state": revocation["state"],
                "told_records": revocation["told_records"],
                "pending_denied": len({item["permission_id"] for item in revocation["denied"]}),
                "deny_written": len(denies),
                "stop_requested": bool(revocation["stopped"]) and bool(cancels),
                "revocation_says_stopped": any(
                    "stopped" in str(item.get("status")) for item in revocation["stopped"]
                ),
                "unsent_executed": json.loads(unsent_ops[0].result_json or "{}").get("executed"),
                "unsent_prompt_written": any(
                    item["id"] == unsent_ops[0].id for item in a_box.commands
                ),
                "parent_told_share_ended": "external_agent_share_ended"
                in {str(item.get("kind")) for item in told},
                "new_start_after_revoke": after_new.error_code,
                "new_input_after_revoke": after_input.error_code,
                "owner_requests_after_revoke": len(requests_after),
                "pending_question_record_state": (await _record(bridge, asking.data["id"]))[
                    "state"
                ],
                "pending_question_answerable": [
                    item["answer_at"] for item in await _pending(bridge, asking.data["id"])
                ],
                "late_question_cards": len(late_cards),
                "late_question_withheld": [item.get("withheld") for item in late_cards],
                "late_question_text_forwarded": "late-secret" in json.dumps(late_cards),
                "late_question_answerable": [
                    item["answer_at"] for item in await _pending(bridge, running.data["id"])
                ],
                "late_wait_ok": late_wait.ok,
                "late_record_state": (await _record(bridge, running.data["id"]))["state"],
                "late_text_forwarded": "late-secret-result" in (late[0]["result_json"] or ""),
                "late_text_in_timeline": "late-secret-result" in json.dumps(late_read["timeline"]),
                "progress_preserved": {
                    name: [m["text"] for m in view.get("recent_messages", [])] == ["visible-update"]
                    for name, view in projections.items()
                },
                "late_progress_leaked": "late-secret" in json.dumps([projections, late_read]),
                "activity_matches_visible_event": all(
                    view.get("latest_activity", {}).get("at") == visible[0]["received_at"]
                    for view in (summary, child)
                ),
                "late_description_in_card": "withheld-background-job" in json.dumps(cards),
                "card_matches_visible_events": all(
                    card["last_event_at"] == visible[0]["received_at"]
                    and card["counts"]["events"] == len(visible)
                    and card["after_result"]["events"] == 0
                    for card in cards
                ),
                "timeline_marks_revocation": "share_revoked_at" in late_read["timeline"],
                "card_says_revoked": "机主已撤销这项授权" in late_read["card"]["status_line"],
            }

            # F16: after revocation B neither resumes nor lists; the owner is unaffected.
            resume_after = await _start(
                control, "resume-after-revoke", grant, session=ctx["full_session"]
            )
            _, _, list_after = await _listed(control, grant, "list-after-revoke")
            a_box.native_session = "other-grant"
            other_grant = await _start(control, "other-grant", ctx["grants"]["claude"])
            owner_session_after = [
                _row_facts(item) for item in await _session_operations(bridge, ctx["full_session"])
            ]
            regrant = await desk.post(
                "/client/v1/agent-shares", json=ctx["body"](codex, b), headers=desks["A"]
            )
            again = await control.tool_outcome(
                "message_task", {"id": asking.data["id"], "text": "revive?"}, "revive"
            )
            old_reference = await _start(control, "old-reference", grant)
            observed.update(
                regrant_state=regrant.json()["data"]["state"],
                old_record_input_after_regrant=again.error_code,
                old_reference_after_regrant=old_reference.error_code,
                unsent_record_state=(await _record(bridge, unsent.data["id"]))["state"],
            )
            ctx["grants"]["codex2"] = regrant.json()["data"]["id"]

            # A held native owner on a revoked grant: the card stops promising a result.
            third = await desk.post(
                "/client/v1/agent-shares", json=ctx["body"](codex, b), headers=desks["A"]
            )
            third_id = third.json()["data"]["id"]
            a_box.native_session = "thread-follow"
            follow = await _start(control, "follow", third_id)
            follow_op = await _prompt(bridge, follow.data["id"])
            await a_box.event(follow_op.id, "completed", {"status": "completed", "text": "done"})
            entries = a_box.entries
            await a_box.publish_catalog(
                [
                    {
                        **entries[0],
                        "capabilities": [*entries[0]["capabilities"], "followup"],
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
            after_revoke = await follow_line()
            await a_box.publish_catalog(entries)
            observed.update(
                follow_card_before="等它自己交回的下一份结果" in before_revoke,
                follow_card_after="等它自己交回的下一份结果" in after_revoke,
                follow_card_after_says_revoked="机主已撤销这项授权" in after_revoke,
            )
        if other_grant.ok:
            a_box.local_id, a_box.native_session = "a-claude", "other-grant"
            try:
                await _complete(bridge, a_box, other_grant.data["id"])
            finally:
                a_box.local_id = "a-codex"
        a_box.native_session = "owner-session"
        async with _work(bridge, a, ctx["entries"]["a_g"]) as control:
            owner_resume = await _start(
                control, "owner-resume-after-revoke", codex, session=ctx["full_session"]
            )
            if owner_resume.ok:
                await _complete(bridge, a_box, owner_resume.data["id"])
        cases["F16"] = {
            "resume_after_revoke": resume_after.error_code,
            "list_after_revoke": list_after,
            "original_session_unchanged": owner_session_before == owner_session_after,
            "owner_resume_after_revoke": owner_resume.ok,
            "other_grant_still_usable": other_grant.ok,
        }
    finally:
        gate.set()
        bridge.service._dispatch = original
        cases["F20"] = observed


async def _merge(bridge, ctx, cases):
    """F18: a grant follows the Person it was made to through a merge."""
    desk, desks, b, m = ctx["desk"], ctx["desks"], ctx["b"], ctx["m"]
    async with bridge.database.immediate_session() as session:
        await merge_persons(session, m, b)
    ctx["a_box"].native_session = "merged"
    async with _work(bridge, b, ctx["entries"]["b_private"]) as control:
        merged = await _start(control, "merged", ctx["grants"]["m"])
        if merged.ok:
            await _complete(bridge, ctx["a_box"], merged.data["id"])
    after = await desk.post(
        "/client/v1/agent-shares",
        json=ctx["body"](ctx["instances"]["codex"], m),
        headers=desks["A"],
    )
    grantee = after.json().get("data", {}).get("grantee", {}).get("person_id")
    cases["F18"] = {
        "merged_grant_usable": merged.ok,
        "published_to_merged_names": ctx["labels"].get(grantee, grantee),
    }


async def _states(bridge, ctx, cases):
    """F3 F4 F5: a grant ends only with facts about the owner's device and instance."""
    desk, desks, b, a_box = ctx["desk"], ctx["desks"], ctx["b"], ctx["a_box"]
    codex_grant, claude_grant = ctx["grants"]["codex2"], ctx["grants"]["claude"]

    async def state(grant: str) -> str:
        data = (await desk.get("/client/v1/agent-shares", headers=desks["A"])).json()["data"]
        return str(next(item["state"] for item in data["published"] if item["id"] == grant))

    codex_entry, claude_entry = a_box.entries
    await a_box.publish_catalog([{**codex_entry, "label": "Renamed"}, claude_entry])
    after_rename = await state(codex_grant)
    upgraded = {key: value for key, value in claude_entry.items() if key != "environment"}
    await a_box.publish_catalog([codex_entry, upgraded])
    after_upgrade = await state(claude_grant)
    await a_box.publish_catalog(
        [codex_entry, {**claude_entry, "environment": {**HOST_0109, "fingerprint": "other"}}]
    )
    after_fingerprint = await state(claude_grant)
    a_box.local_id, a_box.native_session = "a-claude", "fingerprint"
    try:
        async with _work(bridge, b, ctx["entries"]["b_g2"]) as control:
            fingerprint_start = await _start(control, "after-fingerprint", claude_grant)
            if fingerprint_start.ok:
                await _complete(bridge, a_box, fingerprint_start.data["id"])
    finally:
        a_box.local_id = "a-codex"
    cases["F5"] = {
        "after_fingerprint_change": after_fingerprint,
        "start_after_fingerprint_change": fingerprint_start.ok,
    }
    await a_box.close()
    while_offline = await state(codex_grant)
    async with _work(bridge, b, ctx["entries"]["b_g"]) as control:
        offline = await _start(control, "offline", codex_grant)
        await settled(bridge)
        offline_state = (await _record(bridge, offline.data["id"]))["state"] if offline.ok else None
        offline_ops = len(await _operations(bridge, offline.data["id"])) if offline.ok else None
    cases["F4"] = {
        "after_rename": after_rename,
        "after_connector_upgrade": after_upgrade,
        "while_offline": while_offline,
        "start_while_offline": {"record_state": offline_state, "operations": offline_ops},
    }
    replacement = Peer(bridge, bridge.device["token"], [codex_entry])
    ctx["a_box"] = replacement
    await replacement.start()
    removed_state = await state(claude_grant)
    async with _work(bridge, b, ctx["entries"]["b_g"]) as control:
        removed = await _start(control, "removed", claude_grant)
    revoked = await desk.delete(f"/client/v1/devices/{ctx['a_device']}", headers=desks["A"])
    assert revoked.status_code == 200, revoked.text
    revoked_state = await state(codex_grant)
    async with _work(bridge, b, ctx["entries"]["b_g"]) as control:
        on_revoked = await _start(control, "revoked-device", codex_grant)
    cases["F3"] = {
        "instance_removed_state": removed_state,
        "start_on_removed": removed.error_code,
        "device_revoked_state": revoked_state,
        "start_on_revoked_device": on_revoked.error_code,
    }


async def _plans(bridge, ctx, cases):
    """F21: EXPLAIN QUERY PLAN of the lookups, built as the runtime builds them."""
    from yuki.external_agents.db_models import GRANT_OF
    from yuki.external_agents.sharing import granted_to, latest_input_scope
    from yuki.runtime.work_repository import TERMINAL

    grant = "00000000-0000-4000-8000-000000000000"
    queries = {
        "grantee_catalog": granted_to(ctx["b"]),
        "session_latest_input": latest_input_scope("session"),
        "grant_operations": select(AgentOperationModel.id).where(
            GRANT_OF == grant, AgentOperationModel.action.in_(("prompt", "queue"))
        ),
        "grant_live_records": select(AgentOperationModel.work_id)
        .join(work, work.c.id == AgentOperationModel.work_id)
        .where(GRANT_OF == grant, work.c.state.not_in(TERMINAL))
        .distinct(),
        "grant_approvals": select(AgentOperationModel.work_id, GRANT_OF)
        .join(work, work.c.id == AgentOperationModel.work_id)
        .where(GRANT_OF.in_([grant, grant[:-1] + "1"]), work.c.state.not_in(TERMINAL))
        .distinct(),
    }
    observed: dict[str, Any] = {}
    async with bridge.database.read_session() as reader:
        for name, query in queries.items():
            sql = str(query.compile(compile_kwargs={"literal_binds": True}))
            plan = [str(row[-1]) for row in await reader.execute(text("EXPLAIN QUERY PLAN " + sql))]
            index = EXPECTED["F21"][name]["index"]
            observed[name] = {
                "index": index if any(index in step for step in plan) else None,
                "scan": any(
                    step.startswith(f"SCAN {table}") and "INDEX" not in step
                    for step in plan
                    for table in ("external_agent_grants", "external_agent_operations")
                ),
            }
    cases["F21"] = observed


async def _session_operations(bridge, session_id: str) -> list[AgentOperationModel]:
    async with bridge.database.read_session() as reader:
        return list(
            await reader.scalars(
                select(AgentOperationModel)
                .where(AgentOperationModel.session_id == session_id)
                .order_by(AgentOperationModel.created_at, AgentOperationModel.id)
            )
        )


async def _set(bridge, identity: str, state: str) -> None:
    async with bridge.database.immediate_session() as writer:
        await writer.execute(update(work).where(work.c.id == identity).values(state=state))


async def _pending(bridge, identity: str) -> list[dict[str, Any]]:
    from yuki.external_agents.delegation import pending_requests

    async with bridge.database.read_session() as reader:
        return await pending_requests(reader, identity, "delegate")
