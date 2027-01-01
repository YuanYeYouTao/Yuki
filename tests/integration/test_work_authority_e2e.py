"""#920 — a round acts with the authority of the person it corresponds to.

One rule: a round that corresponds to a person uses that person's current
authority; a round that corresponds to nobody only manages Yuki's own work.
A private plugin notification and a private SELF wake correspond to the
counterpart of that private chat. A group notification and a group SELF wake
correspond to nobody.

Failure cases, written before the change (2026-12-22):

* A1  A private notification still cannot wait, read its tasks or memories, use
      an administrator plugin tool, list devices or delegate.
* A2  The administrator who granted the notification lends their authority to
      another recipient.
* A3  A group round gains somebody's identity: the grantor, the last speaker or
      the member the scene happens to know.
* A4  A group notification cannot wait or read its own task, or the wait is
      registered and never delivered.
* A5  A resumed Work still acts after the recipient lost the administrator
      role, was disabled, the private chat went to another person or the
      notification grant was revoked.
* A6  A resumed round or a subtask loses the person, or a subtask of a group
      notification gains one.
* A7b SELF's own schedule, made in a private chat, comes due without the
      counterpart's authority, shows their identity in the request, or a group one
      gains somebody's.
* A7  A SELF round's memory or schedule is recorded as the counterpart's.
* A8  The notification's text is stored as the counterpart's own words.
* A9  A round of nobody's cannot save its note, whichever message it cites (#931).
* A10 The person changes the shared prompt prefix or the tool declarations.
* A11 What the counterpart says during a SELF or notification round joins Yuki's own
      Work, so what they asked for is recorded as SELF's.
* A19 A notification or a schedule asks its person something and waits. Their quoted
      answer opens another round and the one that asked waits for ever, or a separate
      request in that answer cannot be handed over.
* A12 A Work admitted before the change fails when it resumes.
* A13 The same publication or signal runs twice.
* A14 After a wait the round no longer recognizes its own Work or subtask: progress
      is withheld and a stop is refused.
* A15 A private SELF round cannot manage the counterpart's schedule, or a group one
      can.
* A16 A subtask of SELF's own schedule loses the tools that read as an actor.
* A17 What an observation reports to a notification round never runs.
* A18 A notification round cannot send a file from the recipient's own device.
* A19 A gesture loses its publication event or still reaches the group after revocation.

Real plugin installation, approval, registry, Host context, grant, publication,
background worker, wait, scheduler, SELF host, Main and SQLite. Only the model
and the device transport are scripted. Artifact:
``test-results/work-authority-920.json`` lists, for every round, who it acts for,
each action with its outcome, and the deliveries.
Run: ``uv run pytest -q tests/integration/test_work_authority_e2e.py``.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import BaseModel, ConfigDict
from sqlalchemy import insert, select, update
from tests.conftest import MemorySender
from tests.integration.test_foreground_exec_handover_e2e import Device
from tests.integration.test_self_timed_wakeup_e2e import INTERVAL, WakeScene, _calls
from tests.integration.test_watchdog_capacity_incident_e2e import _tool_results
from tests.support.automation_runtime_helpers import FakeClock
from tests.support.plugin_services import plugin_context
from tests.support.runtime_execution import make_child_executor, make_work_resumer
from tests.support.work_deployment import redeploy

from yuki.automation.repository import AutomationRepository
from yuki.automation.service import AutomationService
from yuki.automation.tools import AutomationToolService
from yuki.automation.worker import AutomationWorker
from yuki.conversation.autonomy_repository import AutonomyRepository
from yuki.domain.messages import InboundMessage, ScopeType, SenderIdentity
from yuki.identity.canonical_repository import (
    find_account,
    find_assignment,
    replace_assignment,
)
from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel
from yuki.persistence.models import AutomationModel, ChatEventModel, MemoryFactModel
from yuki.plugin_host.background_turns import PluginBackgroundTurnWorker
from yuki.plugin_host.capability_adapter import PluginCapabilityAdapter
from yuki.plugin_host.extension_registry import ExtensionKind, ExtensionRegistry
from yuki.plugin_host.notification_repository import PluginNotificationRepository
from yuki.plugin_host.repository import PluginInstallationRepository
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import parse_work_source
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.services.main_agent_contract import MainAgentContract
from yuki.time.service import TimeContextService
from yuki.workspace.store import WorkspaceError
from yuki_plugin_sdk import PLUGIN_API_VERSION
from yuki_plugin_sdk.models import (
    NotificationTarget,
    PermissionLevel,
    PublishNotificationRequest,
    RiskClass,
)
from yuki_plugin_sdk.permissions import PluginPermission
from yuki_plugin_sdk.registrar import ToolMetadata, ToolRegistration

PLUGIN = "authority.notice"
COMMAND = "probe-command"
ASIDE = "顺便把周报整理一下，再记住我养了一只叫团子的猫"
CAT = "主人养了一只叫团子的猫"
EVIDENCE: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    yield
    path = Path(__file__).resolve().parents[2] / "test-results" / "work-authority-920.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(EVIDENCE, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


class NoArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Seen(NoArguments):
    acts_for: str | None = None


def outcome(result: Any) -> str:
    if not isinstance(result, dict):
        return "missing"
    error = result.get("error") or result.get("error_code")
    if isinstance(error, dict):
        error = error.get("code")
    return str(error) if error else "ok"


class Room(WakeScene):
    """The owner's and a member's private chats, one group, SELF and one plugin."""

    def __init__(self, database, tmp_path, monkeypatch) -> None:
        super().__init__(database, tmp_path)
        self.device = Device(monkeypatch, {})
        self.requests: list[tuple[str | None, Any]] = []
        self.acted: list[str | None] = []
        self.published_at = datetime.now(UTC)
        self.names: dict[str, str] = {}

    def respond(self, request):
        control = current_work_control.get()
        owner = control.current["id"] if control is not None and control.current else None
        self.requests.append((owner, request))
        return self.script(request) if self.script is not None else "好"

    async def build(self) -> Room:  # type: ignore[override]
        await super().build()
        await self.speak("在吗", "member-hello", account="10002")
        async with self.database.read_session() as reader:
            hello = await reader.scalar(
                select(ChatEventModel).where(ChatEventModel.native_message_id == "member-hello")
            )
        self.owner = self.env.person
        self.member = hello.author_person_id
        self.conversations = {
            "owner": await self.conversation(),
            "member": hello.canonical_conversation_id,
            "group": self.env.context.conversation_id,
        }
        await self.install()
        return self

    async def speak(self, text: str, key: str, *, account: str = "10001", quote=None):
        return await self.harness.processor.handle(
            InboundMessage(
                ingress_key=key,
                native_message_id=key,
                event_type="message:test",
                scope_type=ScopeType.PRIVATE,
                sender=SenderIdentity(account, nickname="本人"),
                text=text,
                bot_user_id="80001",
                presence_id=self.env.presence,
                reply_to_message_id=quote,
            ),
            MemorySender(),
        )

    async def install(self) -> None:
        permissions = (PluginPermission.TOOL_REGISTER,)
        self.installations = PluginInstallationRepository(self.database)
        await self.installations.upsert_discovered(
            plugin_id=PLUGIN,
            name="Notice",
            version="1.0",
            plugin_api=PLUGIN_API_VERSION,
            yuki_requires=">=3",
            entrypoint="fixture:Plugin",
            requested_permissions=tuple(item.value for item in permissions),
            manifest_hash="a" * 64,
        )
        await self.installations.approve(PLUGIN)
        await self.installations.set_enabled(PLUGIN, enabled=True)
        await self.installations.set_status(PLUGIN, status="running")
        self.host_context = plugin_context(
            self.database,
            plugin_id=PLUGIN,
            approved_permissions=permissions,
            approval_revision="a" * 64,
            ledger=self.harness.ledger,
            agent_runner=self.chat.runtime.runner,
            runtime_config=self.config,
        )

        async def admin(_arguments: NoArguments) -> Seen:
            acting = self.host_context._invocation().actor_person_id
            self.acted.append(acting)
            return Seen(acts_for=acting)

        registry = ExtensionRegistry()
        registrar = registry.registrar(PLUGIN, permissions)
        registrar.register_tool(
            ToolRegistration(
                ToolMetadata(
                    name="admin",
                    description="authority probe",
                    permission=PermissionLevel.SUPERUSER,
                    risk=RiskClass.MUTATE,
                    timeout_seconds=30,
                ),
                NoArguments,
                Seen,
                admin,
            )
        )
        self.names = {
            item.registration.metadata.name: item.model_name
            for item in registry.list(kind=ExtensionKind.TOOL)
        }
        self.chat.set_plugin_tools(
            PluginCapabilityAdapter(
                registry=registry,
                installations=self.installations,
                invocation_scope=self.host_context.invocation_scope,
            )
        )
        self.chat.runtime.runner.main_contract = MainAgentContract(
            self.chat, self.chat._tools.short_state
        )
        self.chat._settings.automation_enabled = True
        self.notifications = PluginNotificationRepository(self.database)
        self.restart_plugins()

    def restart_plugins(self) -> None:
        """A new process for the notification worker and the Work scheduler."""
        self.background = PluginBackgroundTurnWorker(
            repository=self.notifications,
            ledger=self.harness.ledger,
            runtime_config=self.config,
            chat=self.chat,
            turns=self.chat._turn_coordinator,
            conversation_scopes=self.chat._conversation_scopes,
        )
        resumer = make_work_resumer(
            self.works,
            ledger=self.harness.ledger,
            scopes=self.chat._conversation_scopes,
            turns=self.chat._turn_coordinator,
            router=self.env.router,
            config=self.config,
            generate_self=self.chat.generate_self_initiative,
            generate_wakeup=self.chat.generate_main_agent_wakeup,
            generate_origin=self.chat.generate_origin_turn,
            bindings=self.chat.runtime.bindings,
            concurrency=self.chat._concurrency,
            deployment=self.chat.work_deployment,
            resume_plugin=self.background.resume_work,
        )
        self.scheduler = WorkScheduler(self.works, resumer.resume, chat_admission_enabled=True)

    def target(self, to: str) -> NotificationTarget:
        return NotificationTarget(
            target_type="group" if to == "group" else "private",
            target_id=self.env.space if to == "group" else getattr(self, to),
            conversation_id=self.conversations[to],
        )

    async def notify(self, to: str, *, key: str = "ticket-1", text: str = "工单有新评论") -> None:
        """Grant by the owner, publish and run the queued Job."""
        target = self.target(to)
        await self.notifications.grant_target(
            plugin_id=PLUGIN,
            target=target,
            bot_user_id="80001",
            created_by_user_id=self.owner,
            presence_id=self.env.presence,
        )
        await self.notifications.publish(
            plugin_id=PLUGIN,
            request=PublishNotificationRequest(
                event_key=key,
                event_type="comment",
                external_source="tickets",
                target=target,
                occurred_at=self.published_at,
                summary=text,
                text="",
                ask_agent=True,
                agent_intent="看看这条工单评论",
            ),
        )
        await self.run_jobs()

    async def run_jobs(self) -> int:
        count = 0
        while (job := await self.notifications.claim_turn()) is not None:
            await self.background._execute(job)
            count += 1
        return count

    async def wake_self(self, scene: str) -> None:
        if scene == "owner":
            await self.switch("self_wakeup_interval_seconds", INTERVAL)
            await self.host.tick()
        else:
            async with self.database.immediate_session() as writer:
                space = await writer.get(CanonicalSpaceModel, self.env.space)
                space.enabled = space.autonomous_enabled = True
            admissions = AutonomyRepository(self.database)
            binding = await admissions.ensure_binding(self.conversations["group"], 1)
            binding = await admissions.transition(
                binding, master_enabled=True, external_enabled=True
            )
            accepted = await admissions.accept_host_proposal(
                proposal_id="group-intrinsic",
                binding=binding,
                owner=binding.effective_owner,
                space_id=self.env.space,
                presence_id=self.env.presence,
                sources=(),
                trigger_kind="intrinsic",
            )
            await self.host._dispatch(accepted.run)
        await self.scheduler.drain_once()

    async def schedule_due(self, make) -> int:
        """Someone makes a schedule in their round; the clock moves and it comes due."""
        clock = FakeClock(datetime.now(UTC))
        repository = AutomationRepository(self.database)
        times = TimeContextService(
            default_timezone=self.chat._settings.default_timezone, clock=clock
        )
        settings = self.chat._settings
        self.chat.set_automation_tools(
            AutomationToolService(
                AutomationService(settings=settings, repository=repository, time_service=times)
            )
        )
        occurrence = self.script
        due = SCHEDULE | {"trigger": {"type": "after", "seconds": 60}}
        steps = [(("schedule", "manage_schedule", due),)]
        self.script = lambda request: _calls(*steps.pop(0)) if steps else "完成"
        await make()
        self.script = occurrence
        asked = len(self.requests)
        worker = AutomationWorker(
            settings=settings,
            repository=repository,
            time_service=times,
            generate=self.chat.generate_origin_turn,
            runtime_config=self.config,
            conversation_scopes=self.chat._conversation_scopes,
            turns=self.chat._turn_coordinator,
            concurrency=self.chat._concurrency,
            work_repository=self.works,
            bindings=self.chat.runtime.bindings,
            deployment=self.chat.work_deployment,
        )
        clock.advance(120)
        async for claimed in repository.claim_due(
            worker_id="authority-e2e",
            now=clock.now(),
            lease_seconds=settings.automation_lease_seconds,
            clock=clock.now,
        ):
            await worker._process_guarded(claimed)
        return asked

    async def due(self) -> None:
        """Deliver every wait that is due and run the Works it queued."""
        await WorkWaitRepository(WorkRepository(self.database)).deliver_due(time.time() + 3600)
        await self.scheduler.drain_once()

    async def all_works(self) -> list[dict[str, Any]]:
        return await self.rows(work)

    async def one(self, origin: str) -> dict[str, Any]:
        found = [
            row
            for row in await self.all_works()
            if json.loads(row["source_json"]).get("origin") == origin
            and row["parent_work_id"] is None
        ]
        assert len(found) == 1, found
        return found[0]

    def who(self, person: str | None) -> str:
        if person == self.env.person:
            return "owner"
        return "member" if person and person == getattr(self, "member", None) else "nobody"

    def person_sends(self) -> int:
        return sum(
            action in {"send_private_msg", "send_group_msg"} for action, _ in self.env.bot.calls
        )

    async def set_person(self, person: str, **values: Any) -> None:
        async with self.database.immediate_session() as writer:
            await writer.execute(
                update(CanonicalPersonModel)
                .where(CanonicalPersonModel.id == person)
                .values(**values)
            )


@pytest.fixture
async def room(database, tmp_path, monkeypatch) -> Room:
    return await Room(database, tmp_path, monkeypatch).build()


SCHEDULE = {
    "action": "create",
    "goal": "稍后再看一眼",
    "trigger": {"type": "after", "seconds": 86400},
}


class Probe:
    """Try every action once, cite the delivery, wait, then try again after the wake.

    A wake rebuilds the request, so the steps are kept here and not read back from it.
    """

    def __init__(self, room: Room) -> None:
        self.room = room
        self.seen: dict[str, Any] = {}
        names = room.names
        self.steps = [
            lambda: (
                ("tasks", "get_tasks", {}),
                ("agents", "get_tasks", {"agents": {}}),
                ("admin", names["admin"], {}),
                ("memory", "search_memory", {"query": "猫"}),
                ("command", "run_command", {"command": COMMAND}),
                ("schedule", "manage_schedule", SCHEDULE),
                ("history", "read_chat", {}),
                ("contacts", "find_contacts", {}),
                ("sent", "send", {"text": "看到了，我来处理"}),
            ),
            lambda: (("note", "manage_task", _note(self.seen["sent"]["event_id"])),),
            lambda: (("wait", "wait", {"for": [{"seconds": 60}]}),),
            lambda: (
                ("admin-again", names["admin"], {}),
                ("agents-again", "get_tasks", {"agents": {}}),
                ("tasks-again", "get_tasks", {"id": room.requests[-1][0]}),
            ),
            lambda: (("finish", "manage_task", {"action": "finish", "result": "完成"}),),
        ]

    def __call__(self, request) -> Any:
        self.seen.update(_tool_results(request))
        return _calls(*self.steps.pop(0)()) if self.steps else "完成"

    def table(self) -> dict[str, str]:
        return {
            name: outcome(self.seen.get(name))
            for name in (
                "tasks",
                "agents",
                "admin",
                "memory",
                "command",
                "schedule",
                "history",
                "contacts",
                "sent",
                "note",
                "admin-again",
                "agents-again",
                "tasks-again",
            )
        }


def _note(event_id: int) -> dict[str, Any]:
    fact = {"text": "已经告诉对方", "refs": [f"event:{event_id}"]}
    return {"action": "update", "note": {"facts": [fact], "unresolved": [], "next_steps": []}}


async def _owner_memory(room: Room) -> None:
    """The owner says it once; the ordinary Main stores it as the owner's fact."""

    def script(request):
        if "cat" in _tool_results(request):
            return "记住了"
        return _calls(
            ("cat", "save_memory", {"content": CAT, "target": {"person_id": room.env.person}})
        )

    room.script = script
    await room.speak(CAT, "owner-cat")
    async with room.database.read_session() as reader:
        assert (await reader.scalar(select(MemoryFactModel))).content == CAT


async def _probe(room: Room, start) -> tuple[Probe, dict[str, Any], dict[str, Any]]:
    await _owner_memory(room)
    before = {row["id"] for row in await room.all_works()}
    sends = room.person_sends()
    probe = room.script = Probe(room)
    await start()
    await room.due()
    [row] = [
        row
        for row in await room.all_works()
        if row["id"] not in before and row["parent_work_id"] is None
    ]
    async with room.database.read_session() as reader:
        waited = await reader.scalar(select(waits.c.status).where(waits.c.work_id == row["id"]))
        command = await reader.scalar(select(SandboxTaskRunModel))
        schedule = await reader.scalar(select(AutomationModel))
    source = json.loads(row["source_json"])
    facts = {
        "acts_for": room.who(source.get("actor_person_id")),
        "actions": probe.table() | {"wait": "ok" if waited == "delivered" else str(waited)},
        "plugin_saw": [room.who(person) for person in room.acted],
        "command_for": room.who(json.loads(command.source_json).get("actor_person_id"))
        if command is not None
        else None,
        "schedule_of": None
        if schedule is None
        else schedule.creator_kind
        if schedule.creator_kind == "self"
        else room.who(schedule.canonical_creator_person_id),
        "memories": [
            item["content"]
            for item in (probe.seen.get("memory") or {}).get("memories", ())
            if item["content"] == CAT
        ],
        "deliveries": room.person_sends() - sends,
        "requests": row["model_requests"],
        "state": row["state"],
    }
    return probe, row, facts


OWN_WORK = ("tasks", "sent", "note", "wait", "tasks-again")


async def test_private_notification_acts_for_an_administrator_recipient(room):
    probe, row, facts = await _probe(room, lambda: room.notify("owner"))
    EVIDENCE["private notification, recipient is an administrator"] = facts
    assert facts["acts_for"] == "owner"
    assert set(facts["actions"].values()) == {"ok"}, facts["actions"]
    assert facts["plugin_saw"] == ["owner", "owner"] and facts["command_for"] == "owner"
    assert facts["schedule_of"] == "owner" and facts["memories"] == [CAT]
    # A13: one delivery, one Work, and the wait woke it once.
    assert facts["deliveries"] == 1 and facts["state"] == "completed", probe.seen
    await room.notify("owner")
    assert await room.run_jobs() == 0
    assert len([r for r in await room.all_works() if r["source_key"] == row["source_key"]]) == 1


async def test_private_notification_never_lends_the_grantor(room):
    _, _, facts = await _probe(room, lambda: room.notify("member"))
    EVIDENCE["private notification, granted by an administrator to a member"] = facts
    assert facts["acts_for"] == "member"
    refused = {name for name, value in facts["actions"].items() if value != "ok"}
    assert refused == {"admin", "admin-again"}, facts["actions"]
    assert facts["plugin_saw"] == [] and facts["command_for"] == "member"
    assert facts["schedule_of"] == "member" and facts["memories"] == []
    assert facts["deliveries"] == 1 and facts["state"] == "completed"


async def test_group_notification_manages_only_its_own_work(room):
    _, _, facts = await _probe(room, lambda: room.notify("group"))
    EVIDENCE["group notification"] = facts
    assert facts["acts_for"] == "nobody"
    assert {facts["actions"][name] for name in OWN_WORK} == {"ok"}, facts["actions"]
    for name in ("admin", "admin-again", "agents", "agents-again", "memory", "schedule"):
        assert facts["actions"][name] != "ok", (name, facts["actions"])
    assert facts["plugin_saw"] == [] and facts["schedule_of"] is None
    assert facts["command_for"] == "nobody" and facts["memories"] == []
    assert facts["deliveries"] == 1 and facts["state"] == "completed"


async def test_private_self_uses_the_counterpart_and_owns_what_it_makes(room):
    _, row, facts = await _probe(room, lambda: room.wake_self("owner"))
    EVIDENCE["private SELF wake"] = facts
    source = json.loads(row["source_json"])
    assert source["principal_kind"] == "self" and source["initiative_run_id"]
    assert facts["acts_for"] == "owner"
    assert set(facts["actions"].values()) == {"ok"}, facts["actions"]
    assert facts["plugin_saw"] == ["owner", "owner"] and facts["command_for"] == "owner"
    # A7: authority is the counterpart's, ownership stays SELF's.
    assert facts["schedule_of"] == "self" and facts["memories"] == [CAT]
    assert facts["deliveries"] == 1 and facts["state"] == "completed"


async def test_group_self_corresponds_to_nobody(room):
    _, _, facts = await _probe(room, lambda: room.wake_self("group"))
    EVIDENCE["group SELF wake"] = facts
    assert facts["acts_for"] == "nobody"
    assert {facts["actions"][name] for name in OWN_WORK} == {"ok"}, facts["actions"]
    for name in ("admin", "admin-again", "agents", "agents-again"):
        assert facts["actions"][name] != "ok", (name, facts["actions"])
    assert facts["plugin_saw"] == [] and facts["command_for"] == "nobody"
    assert facts["schedule_of"] == "self" and facts["memories"] == []


async def test_attribution_stays_with_self_and_with_real_words(room):
    """A7 and A8: what SELF remembers is SELF's; a notification is nobody's statement."""
    seen: dict[str, Any] = {}

    def notice(request):
        results = _tool_results(request)
        if "claim" not in results:
            return _calls(
                (
                    "claim",
                    "save_memory",
                    {"content": "主人喜欢蓝色", "target": {"person_id": room.owner}},
                )
            )
        seen.update(results)
        return "完成"

    def self_script(request):
        results = _tool_results(request)
        if "note" not in results:
            return _calls(("note", "find_contacts", {"type": "group"}))
        if "own" not in results:
            return _calls(
                (
                    "own",
                    "save_memory",
                    {
                        "content": "醒来看过清单",
                        "target": {"self": True},
                        "kind": "episode",
                        "quote": "20001",
                    },
                )
            )
        seen.update(results)
        return "完成"

    room.script = self_script
    await room.wake_self("owner")
    room.script = notice
    await room.notify("owner", text="评论说：主人喜欢蓝色")
    async with room.database.read_session() as reader:
        facts = [
            (row.content, str(row.scope_type), row.canonical_subject_person_id)
            for row in await reader.scalars(select(MemoryFactModel))
        ]
    EVIDENCE["attribution"] = {
        "self_memory": outcome(seen["own"]),
        "notification_text_as_statement": outcome(seen["claim"]),
        "facts": [(text, scope, room.who(person)) for text, scope, person in facts],
    }
    assert outcome(seen["claim"]) == "untrusted_evidence_event"
    assert facts == [("醒来看过清单", "self", None)]


@pytest.mark.parametrize("scene", ["owner", "group"])
async def test_self_schedule_acts_like_the_scene_it_was_made_in(room, scene):
    """A7b: the occurrence and its resumed Work use the private counterpart, or nobody."""
    seen: dict[str, Any] = {}
    steps = [
        (("start", "manage_task", {"action": "start", "goal": "看看之后的情况"}),),
        (("before", room.names["admin"], {}), ("wait", "wait", {"for": [{"seconds": 60}]})),
        (("after", room.names["admin"], {}), ("tasks", "get_tasks", {})),
    ]

    def script(request):
        seen.update(_tool_results(request))
        return _calls(*steps.pop(0)) if steps else "完成"

    room.script = script
    asked = await room.schedule_due(lambda: room.wake_self(scene))
    await room.due()
    row = await room.one("scheduled_automation")
    source = json.loads(row["source_json"])
    shown = "\n".join(str(m.content) for _, one in room.requests[asked:] for m in one.messages)
    # The request names the schedule's maker, never whom the round acts for.
    creators = [
        json.loads(found)
        for found in sorted(set(re.findall(r'"creator":\s*(\{"kind"[^}]*\})', shown)))
    ]
    EVIDENCE[f"SELF schedule made in the {scene} scene"] = {
        "acts_for": room.who(source.get("actor_person_id")),
        "principal": source["principal_kind"],
        "administrator_tool": outcome(seen.get("before")),
        "after_resume": outcome(seen.get("after")),
        "own_tasks": outcome(seen.get("tasks")),
        "creator_shown": creators,
        "state": row["state"],
    }
    assert source["principal_kind"] == "self" and row["state"] == "completed"
    assert outcome(seen["tasks"]) == "ok" and creators == [{"kind": "self", "person_id": None}]
    if scene == "owner":
        assert source["actor_person_id"] == room.owner
        assert room.acted == [room.owner, room.owner]
    else:
        assert not source.get("actor_person_id") and room.acted == []


@pytest.mark.parametrize("case", ["private", "group", "revoked"])
async def test_notification_interaction_keeps_publication(room, case):
    """A19: the grant covers this entry only and remains live up to the dispatch claim."""
    to = "owner" if case == "private" else "group"
    poke = {"action": "poke"}
    if to == "group":
        async with room.database.read_session() as reader:
            poke["assignment_id"] = (await find_assignment(reader, "10001", platform="qq")).id
    seen = {}
    steps = [
        ("options", "interact", {"action": "list"}),
        ("touch", "interact", poke),
    ]

    def respond(request):
        seen.update(_tool_results(request))
        return _calls(steps.pop(0)) if steps else "完成"

    revoked = False
    original = room.env.bot.call_api

    async def transport(name, **params):
        nonlocal revoked
        response = await original(name, **params)
        if case == "revoked" and name == "get_group_member_info" and params["user_id"] == 10001:
            revoked = await room.notifications.revoke_target(
                plugin_id=PLUGIN, target=room.target(to)
            )
        return response

    room.env.bot.call_api = transport
    room.script = respond
    await room.notify(to)
    calls = [params for name, params in room.env.bot.calls if name == "send_poke"]
    evidence = EVIDENCE[f"notification interaction {case}"] = {
        "offered": "poke" in seen.get("options", {}).get("actions", {}),
        "revoked": revoked,
        "work": (await room.one("plugin_background"))["state"],
        "calls": len(calls),
    }
    assert evidence["offered"]
    if case == "revoked":
        # The revoked publication cannot buy another request to read a tool result.
        assert revoked and not calls and evidence["work"] == "failed"
        return
    assert seen["touch"]["status"] == "succeeded"
    assert calls == [{"user_id": 10001, **({"group_id": 20001} if to == "group" else {})}]
    async with room.database.read_session() as reader:
        event = await reader.get(ChatEventModel, seen["touch"]["event_id"])
        original_event = await reader.get(ChatEventModel, event.caused_by_event_id)
        evidence.update(event=event.id, source=original_event.id)
        assert original_event.source_plugin_id == PLUGIN
        assert event.origin == "plugin_background" and original_event.event_kind == "external_event"
        assert (
            event.canonical_conversation_id
            == original_event.canonical_conversation_id
            == room.conversations[to]
        )


@pytest.mark.parametrize("change", ["demoted", "disabled", "moved", "revoked"])
async def test_resumed_notification_uses_current_facts(room, change):
    """A5: the persisted person is checked again; nothing survives as a grant."""
    seen: dict[str, Any] = {}

    steps = [
        (("before", room.names["admin"], {}), ("wait", "wait", {"for": [{"seconds": 60}]})),
        (("after", room.names["admin"], {}),),
    ]

    def script(request):
        seen.update(_tool_results(request))
        return _calls(*steps.pop(0)) if steps else "完成"

    room.script = script
    await room.notify("owner")
    assert room.acted == [room.owner]
    if change == "demoted":
        await room.set_person(room.owner, is_superuser=False)
    elif change == "disabled":
        await room.set_person(room.owner, enabled=False)
    elif change == "moved":
        async with room.database.immediate_session() as writer:
            account = await find_account(writer, "10001", platform="qq")
            current = await find_assignment(writer, "10001", platform="qq")
            await replace_assignment(
                writer,
                account,
                current.id,
                await writer.get(CanonicalPersonModel, room.member),
                now=datetime.now(UTC),
            )
    else:
        await room.notifications.revoke_target(plugin_id=PLUGIN, target=room.target("owner"))
    paid = len(room.requests)
    await room.due()
    await room.scheduler.drain_once()
    row = await room.one("plugin_background")
    EVIDENCE[f"resumed after the recipient was {change}"] = {
        "administrator_calls": len(room.acted),
        "second_call": outcome(seen.get("after")),
        "requests_after": len(room.requests) - paid,
        "state": row["state"],
    }
    assert room.acted == [room.owner]
    if change == "demoted":
        assert outcome(seen["after"]) != "ok" and row["state"] == "completed"
    else:
        # Refused once and settled: no request is bought and no scan retries it.
        assert len(room.requests) == paid and row["state"] == "failed"


@pytest.mark.parametrize(
    "start",
    ["private notification", "group notification", "private SELF", "private SELF schedule"],
)
async def test_subtask_keeps_the_same_authority(room, start):
    """A6: a subtask acts for the round's person; a group round's subtask has none."""
    child: dict[str, Any] = {}
    steps = [
        (
            ("child", room.names["admin"], {}),
            ("child-tasks", "get_tasks", {}),
            ("child-history", "read_chat", {}),
            ("child-contacts", "find_contacts", {}),
        ),
        (("done", "manage_task", {"action": "finish", "result": "子任务完成"}),),
    ]

    def script(request):
        results = _tool_results(request)
        if current_work_control.get().lease.work_id:
            child.update(results)
            return _calls(*steps.pop(0))
        if start.endswith("schedule") and "name" not in results:
            return _calls(("name", "manage_task", {"action": "start", "goal": "查工单"}))
        if "start" not in results:
            return _calls(("start", "start_subtask", {"goal": "查一下工单"}))
        return _calls(("wait", "wait", {"for": [{"run": results["start"]["id"]}]}))

    room.script = script
    redeploy(room.chat, subagents_enabled=True)
    room.restart_plugins()
    if start == "private SELF":
        await room.wake_self("owner")
    elif start == "private SELF schedule":
        await room.schedule_due(lambda: room.wake_self("owner"))
    else:
        await room.notify("group" if start == "group notification" else "owner")
    [task] = [row for row in await room.all_works() if row["parent_work_id"]]
    executor = make_child_executor(
        room.works,
        chat=room.chat,
        config=room.config,
        runner=room.chat.runtime.runner,
        load_tools=room.chat.runtime.runner.main_contract.definitions,
        ledger=room.harness.ledger,
    )
    assert await executor.run(task["id"]) is None
    person = json.loads(task["source_json"]).get("actor_person_id")
    EVIDENCE[f"subtask of a {start}"] = {
        "acts_for": room.who(person),
        "administrator_tool": outcome(child.get("child")),
        "own_tasks": outcome(child.get("child-tasks")),
        "history": outcome(child.get("child-history")),
        "contacts": outcome(child.get("child-contacts")),
        "plugin_saw": [room.who(actor) for actor in room.acted],
    }
    assert outcome(child["child-tasks"]) == "ok"
    assert (await room.works.get(task["id"]))["state"] == "completed"
    if start == "group notification":
        assert person is None and room.acted == [] and outcome(child["child"]) != "ok"
    else:
        assert person == room.owner and room.acted == [room.owner]
        assert outcome(child["child-history"]) == outcome(child["child-contacts"]) == "ok"


async def test_note_cites_any_delivery(room):
    """A9: a round of nobody's saves its own notes; a cited number is only a pointer (#931)."""
    seen: dict[str, Any] = {}
    sent: dict[str, int] = {}

    def script(request):
        results = _tool_results(request)
        where = "group" if current_work_control.get().lease.conversation_id == here else "owner"
        if "sent" not in results:
            return _calls(("sent", "send", {"text": "进展"}))
        sent[where] = results["sent"]["event_id"]
        if where == "owner":
            return "完成"
        if "own" not in results:
            return _calls(("own", "manage_task", _note(sent["group"])))
        if "foreign" not in results:
            return _calls(("foreign", "manage_task", _note(sent["owner"])))
        seen.update(results)
        return "完成"

    here = room.conversations["group"]
    room.script = script
    await room.notify("owner", key="first")
    await room.notify("group", key="second")
    EVIDENCE["notes"] = {
        "own_delivery": outcome(seen.get("own")),
        "delivery_of_another_work": outcome(seen.get("foreign")),
    }
    assert outcome(seen["own"]) == "ok"
    assert outcome(seen["foreign"]) == "ok"


async def test_authority_stays_out_of_the_shared_prefix(room):
    """A10: every kind of round declares the same tools under the same prefix."""
    room.script = lambda request: "完成"
    room.requests.clear()
    await room.speak("最近怎么样", "owner-later")
    await room.notify("owner")
    await room.notify("group")
    await room.wake_self("owner")
    firsts = [request for _, request in room.requests]
    assert len(firsts) == 4
    person, private, group, own = firsts
    EVIDENCE["prefix"] = {
        "same_tools": all(request.tools == person.tools for request in firsts),
        "same_system": all(request.messages[0] == person.messages[0] for request in firsts),
        "authority_fields_shown": [
            field
            for request in (private, group, own)
            for field in ("actor_person_id", "acts_for", "actor_is_superuser")
            if field in "\n".join(str(message.content) for message in request.messages)
        ],
    }
    assert EVIDENCE["prefix"] == {
        "same_tools": True,
        "same_system": True,
        "authority_fields_shown": [],
    }


@pytest.mark.parametrize("asker", ["notification", "schedule"])
async def test_a_quoted_answer_reaches_the_round_that_asked(room, asker):
    """A19: the waiting Work gets its answer and passes on what is separate."""
    seen: dict[str, Any] = {}
    # A wake rebuilds the request without earlier results, so the steps live here.
    steps = ["name"] if asker == "schedule" else []
    steps += ["ask", "wait", "start"]

    def script(request):
        if current_work_control.get().source.origin == "user_message":
            return "周报好了"
        seen.update(_tool_results(request))
        step = steps.pop(0) if steps else None
        if step == "name":
            return _calls(("name", "manage_task", {"action": "start", "goal": "看工单"}))
        if step == "ask":
            return _calls(("ask", "send", {"text": "要我回复他吗？"}))
        if step == "wait":
            question = {"question_event_id": seen["ask"]["event_id"]}
            return _calls(("wait", "wait", {"for": [question]}))
        if step == "start":
            seen["shown"] = ASIDE in str(request.messages)
            start = {"action": "start", "goal": "整理周报", "event_id": seen["event"]}
            return _calls(("start", "manage_task", start))
        return _calls(("end", "manage_task", {"action": "finish", "result": "回复了"}))

    room.script = script
    if asker == "notification":
        await room.notify("owner")
    else:
        await room.schedule_due(lambda: room.speak("过一会儿提醒我看工单", "ask"))
    [original] = [row for row in await room.all_works() if row["state"] == "waiting_user"]
    async with room.database.read_session() as reader:
        asked = await reader.get(ChatEventModel, seen["ask"]["event_id"])
    seen["event"] = asked.id + 1
    await room.speak(ASIDE, "answer", quote=asked.native_message_id)
    for _ in range(3):
        await room.scheduler.drain_once()
    works = {row["id"]: row for row in await room.all_works()}
    [handed] = [row for row in works.values() if row["goal"] == "整理周报"]
    source = json.loads(handed["source_json"])
    EVIDENCE[f"a quoted answer to a {asker}"] = {
        "shown_to_the_waiting_work": seen.get("shown"),
        "handed_to": source["origin"],
        "acts_for": room.who(source["actor_person_id"]),
        "asker": works[original["id"]]["state"],
        "handed": handed["state"],
    }
    assert EVIDENCE[f"a quoted answer to a {asker}"] == {
        "shown_to_the_waiting_work": True,
        "handed_to": "user_message",
        "acts_for": "owner",
        "asker": "completed",
        "handed": "completed",
    }
    assert source["trigger_event_id"] == seen["event"]


@pytest.mark.parametrize("kind", ["notification", "self"])
async def test_what_the_counterpart_asks_for_is_theirs(room, kind):
    """A11: a schedule and a memory asked for during Yuki's round belong to the person."""
    seen: dict[str, Any] = {}
    spoken: list[asyncio.Task] = []
    deliver = room.chat._tools.social_service.execute

    async def execute(name, arguments, context):
        result = await deliver(name, arguments, context)
        if name == "send" and not spoken:
            # Another task of the process: it inherits nothing from the running tool.
            outside = contextvars.Context()
            spoken.append(asyncio.create_task(room.speak(ASIDE, "aside"), context=outside))
            while seen.get("event") is None:
                await asyncio.sleep(0.02)
                async with room.database.read_session() as reader:
                    seen["event"] = await reader.scalar(
                        select(ChatEventModel.id).where(ChatEventModel.native_message_id == "aside")
                    )
        return result

    def script(request):
        seen.update(_tool_results(request))
        origin = current_work_control.get().source.origin
        if "step" not in seen:
            return _calls(("step", "send", {"text": "正在看"}))
        if origin != "user_message" or "schedule" in seen:
            return "完成"
        remember = {"content": CAT, "target": {"person_id": room.owner}}
        return _calls(
            ("schedule", "manage_schedule", SCHEDULE), ("memory", "save_memory", remember)
        )

    room.chat._tools.social_service.execute = execute
    room.script = script
    async with asyncio.timeout(20):
        await (room.notify if kind == "notification" else room.wake_self)("owner")
        await spoken[0]
    for _ in range(3):
        await room.scheduler.drain_once()
    async with room.database.read_session() as reader:
        schedules = list(await reader.scalars(select(AutomationModel)))
        facts = list(await reader.scalars(select(MemoryFactModel)))
    EVIDENCE[f"asked for during a {kind} round"] = {
        "schedule": outcome(seen.get("schedule")),
        "schedule_owner": [
            "self" if row.creator_kind == "self" else room.who(row.canonical_creator_person_id)
            for row in schedules
        ],
        "memory": outcome(seen.get("memory")),
        "memory_owner": [room.who(fact.canonical_subject_person_id) for fact in facts],
    }
    assert EVIDENCE[f"asked for during a {kind} round"] == {
        "schedule": "ok",
        "schedule_owner": ["owner"],
        "memory": "ok",
        "memory_owner": ["owner"],
    }


@pytest.mark.parametrize("start", ["private notification", "group notification", "private SELF"])
async def test_a_woken_round_still_manages_its_own_work(room, start):
    """A14: the stored source and the resumed one name the same principal."""
    seen: dict[str, Any] = {}

    def steps(number: int):
        if number == 0:
            return (("child", "start_subtask", {"goal": "查一下工单"}),)
        if number == 1:
            return (("wait", "wait", {"for": [{"seconds": 60}]}),)
        if number == 2:
            own = current_work_control.get().current["id"]
            return (
                ("own", "get_tasks", {"id": own}),
                ("stop", "manage_task", {"action": "cancel", "id": seen["child"]["id"]}),
            )
        return ()

    done = [0]

    def script(request):
        seen.update(_tool_results(request))
        calls = steps(done[0])
        done[0] += 1
        return _calls(*calls) if calls else "完成"

    room.script = script
    redeploy(room.chat, subagents_enabled=True)
    room.restart_plugins()
    if start == "private SELF":
        await room.wake_self("owner")
    else:
        await room.notify("group" if start == "group notification" else "owner")
    await room.due()
    child = await room.works.get(seen["child"]["id"])
    EVIDENCE[f"after a wait, {start}"] = {
        "own_progress": seen["own"].get("progress_available", True),
        "stop_subtask": outcome(seen.get("stop")),
        "subtask": child["state"],
    }
    assert EVIDENCE[f"after a wait, {start}"] == {
        "own_progress": True,
        "stop_subtask": "ok",
        "subtask": "cancelled",
    }


@pytest.mark.parametrize("scene", ["owner", "group"])
async def test_self_round_manages_the_counterparts_schedule(room, scene):
    """A15: only a private round has somebody whose schedules it may change."""
    seen: dict[str, Any] = {}
    steps = [(("made", "manage_schedule", SCHEDULE),)]

    def script(request):
        seen.update(_tool_results(request))
        return _calls(*steps.pop(0)) if steps else "完成"

    room.script = script
    await room.speak("明天提醒我看一眼", "owner-schedule")
    steps = [(("pause", "manage_schedule", {"action": "pause", "id": seen["made"]["id"]}),)]
    await room.wake_self(scene)
    async with room.database.read_session() as reader:
        row = await reader.get(AutomationModel, seen["made"]["id"])
    EVIDENCE[f"SELF in the {scene} scene pauses the owner's schedule"] = {
        "result": outcome(seen.get("pause")),
        "status": row.status,
        "owner": room.who(row.canonical_creator_person_id),
    }
    assert row.canonical_creator_person_id == room.owner
    assert row.status == ("paused" if scene == "owner" else "active")


async def test_an_observation_reports_to_the_notification_round(room):
    """A17: the report is its own root under the same Job, grant and recipient."""
    room.script = lambda request: (
        _calls(("one", "send", {"text": "收到"})) if not _tool_results(request) else "完成"
    )
    await room.notify("owner")
    original = await room.one("plugin_background")
    report = str(uuid4())
    now = time.time()
    async with room.database.immediate_session() as writer:
        source = parse_work_source(original["source_json"]).for_notice("observation")
        await writer.execute(
            insert(work).values(
                id=report,
                conversation_id=original["conversation_id"],
                generation=original["generation"],
                source_key="observe-notice:observation:done",
                source_json=source.encode(),
                goal="告诉用户观察记录的新情况",
                checkpoint_json="{}",
                state="queued",
                created=now,
                updated=now,
            )
        )
    sent = room.person_sends()
    for _ in range(2):
        await room.scheduler.drain_once()
    row = await room.works.get(report)
    EVIDENCE["observation report of a notification round"] = {
        "state": row["state"],
        "sent": room.person_sends() - sent,
    }
    assert row["state"] == "completed" and room.person_sends() == sent + 1


async def test_notification_round_sends_from_the_recipients_device(room):
    """A18: the file is read as the recipient, like any other round of theirs."""
    asked: list[str | None] = []

    class Files:
        async def publish_for_send(self, **values):
            asked.append(values["actor_person_id"])
            raise WorkspaceError("local_device_offline")

    room.chat._tools.social_service.workspace_service = Files()
    seen: dict[str, Any] = {}
    file = {"path": "/Users/owner/list.csv", "device": str(uuid4())}
    steps = [(("file", "send", {"file": file}),)]

    def script(request):
        seen.update(_tool_results(request))
        return _calls(*steps.pop(0)) if steps else "完成"

    room.script = script
    await room.notify("owner")
    EVIDENCE["send a file from the recipient's device"] = {
        "read_as": [room.who(person) for person in asked],
        "result": outcome(seen.get("file")),
    }
    assert asked == [room.owner]


@pytest.mark.parametrize("kind", ["notification", "self"])
async def test_work_admitted_before_the_change_still_resumes(room, kind):
    """A12: a stored source without a person keeps managing its own work."""
    seen: dict[str, Any] = {}

    steps = [
        (("wait", "wait", {"for": [{"seconds": 60}]}),),
        (
            ("after", room.names["admin"], {}),
            ("tasks", "get_tasks", {}),
            ("sent", "send", {"text": "接着做完了"}),
        ),
    ]

    def script(request):
        seen.update(_tool_results(request))
        return _calls(*steps.pop(0)) if steps else "完成"

    room.script = script
    if kind == "notification":
        await room.notify("owner")
    else:
        await room.wake_self("owner")
    row = await room.one("plugin_background" if kind == "notification" else "self_initiative")
    source = json.loads(row["source_json"])
    source.pop("actor_person_id", None)
    source["actor_user_id"] = ""
    async with room.database.immediate_session() as writer:
        await writer.execute(
            update(work)
            .where(work.c.id == row["id"])
            .values(source_json=json.dumps(source, ensure_ascii=False, sort_keys=True))
        )
        if kind == "notification":
            # Nobody could wait then; a Work without a person waits as Yuki herself.
            await writer.execute(
                update(waits)
                .where(waits.c.work_id == row["id"])
                .values(principal_kind="self", principal_id="self")
            )
    await room.due()
    row = await room.works.get(row["id"])
    EVIDENCE[f"{kind} Work admitted without a person"] = {
        "state": row["state"],
        "administrator_tool": outcome(seen.get("after")),
        "own_tasks": outcome(seen.get("tasks")),
        "send": outcome(seen.get("sent")),
    }
    assert row["state"] == "completed", row
    assert outcome(seen["after"]) != "ok" and room.acted == []
    assert outcome(seen["tasks"]) == outcome(seen["sent"]) == "ok"
