"""Chat-path ``computer`` snapshot/restore are checked at execution like Desktop (#816).

Failure cases, written before the fix:
- a non-superuser actor's ``computer(action="snapshot")`` reaches the Manager and, with
  the default ``SNAPSHOT_KEEP=1``, replaces the only restore point;
- a non-superuser actor's ``computer(action="restore")`` reaches the Manager;
- a revoked superuser still passes because the runtime carries an earlier flag instead
  of the Person's current qualification;
- a superuser's snapshot or restore is refused;
- other ``computer`` actions (screenshot, wake) of an ordinary actor start being refused;
- the refusal is reported as uncertain or as a committed mutation.

Real AgentToolService and SQLite Person rows; only the Manager RPC (a separate process
in production) is recorded. Artifact: ``test-results/computer-snapshot-authority.json``.
"""

import json
from pathlib import Path

import pytest
from sqlalchemy import update
from tests.conftest import make_settings
from tests.support.canonical_identity import ensure_person
from tests.support.service_dependencies import tool_dependencies

from yuki.capabilities.invocation import ToolInvocationContext, current_invocation
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage, SenderIdentity
from yuki.identity.db_models import CanonicalPersonModel
from yuki.memory.repository import MemoryFactRepository
from yuki.memory.service import MemoryFactService
from yuki.persistence.repositories import EventLedgerRepository
from yuki.services.agent_tools import AgentToolService, ToolRuntime

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "computer-snapshot-authority.json"
RESULTS: dict[str, object] = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


async def _scene(database):
    settings = make_settings(database.url)
    tools = AgentToolService(
        settings=settings,
        ledger=EventLedgerRepository(database),
        memories=MemoryFactService(MemoryFactRepository(database)),
        **tool_dependencies(database, settings),
    )
    sent: list[tuple[str, dict]] = []

    async def manager(name, args, *, request_id, source=None):
        sent.append((name, {key: args[key] for key in ("action", "snapshot") if key in args}))
        return {"snapshot": {"id": "snap-new", "state": "ready"}}

    tools.sandbox_client.execute = manager
    async with database.immediate_session() as session:
        member = await ensure_person(session, "10001")
        owner = await ensure_person(session, "10002")
        await session.execute(
            update(CanonicalPersonModel)
            .where(CanonicalPersonModel.id == owner)
            .values(is_superuser=True)
        )
    return tools, sent, member, owner


def _runtime(person: str, user: str, *, flagged: bool = False) -> ToolRuntime:
    return ToolRuntime(
        inbound=InboundMessage(
            "snapshot-trigger",
            "snapshot-trigger",
            "message:group:normal",
            ScopeType.GROUP,
            SenderIdentity(user),
            "给电脑拍个快照",
            bot_user_id="80001",
            group_id="20001",
            person_id=person,
        ),
        execution_id="snapshot-execution",
        conversation_id="snapshot-conversation",
        target_presence_id="presence-test",
        # A stale flag the runtime may carry; execution reads the Person again.
        actor_is_superuser=flagged,
    )


async def _call(tools, runtime, key: str, **arguments):
    token = current_invocation.set(ToolInvocationContext(runtime, key))
    try:
        result = await tools.execute("computer", json.dumps(arguments), runtime)
    finally:
        current_invocation.reset(token)
    return {
        "ok": result.ok,
        "error": result.error_code,
        "uncertain": result.uncertain,
        "mutation_committed": result.mutation_committed,
    }


async def test_ordinary_member_cannot_snapshot_or_restore_through_chat(database):
    tools, sent, member, _ = await _scene(database)
    runtime = _runtime(member, "10001")
    facts = {
        "snapshot": await _call(tools, runtime, "member-snapshot", action="snapshot", text="x"),
        "restore": await _call(
            tools, runtime, "member-restore", action="restore", snapshot="snap-old"
        ),
        "screenshot": await _call(tools, runtime, "member-screenshot", action="screenshot"),
        "wake": await _call(tools, runtime, "member-wake", action="wake"),
        "manager_requests": [list(item) for item in sent],
    }
    RESULTS["ordinary_member"] = facts
    refused = {"ok": False, "error": "permission_denied", "uncertain": False}
    assert {key: facts["snapshot"][key] for key in refused} == refused, facts
    assert {key: facts["restore"][key] for key in refused} == refused, facts
    assert not facts["snapshot"]["mutation_committed"], facts
    assert not facts["restore"]["mutation_committed"], facts
    # Only the actions outside snapshot/restore reach the Manager, unchanged.
    assert facts["manager_requests"] == [
        ["computer_action", {"action": "screenshot"}],
        ["computer_action", {"action": "wake"}],
    ], facts


async def test_revoked_superuser_is_refused_and_current_superuser_proceeds(database):
    tools, sent, member, owner = await _scene(database)
    revoked = await _call(
        tools, _runtime(member, "10001", flagged=True), "revoked-snapshot", action="snapshot"
    )
    owner_runtime = _runtime(owner, "10002")
    snapshot = await _call(tools, owner_runtime, "owner-snapshot", action="snapshot", text="ok")
    restore = await _call(
        tools, owner_runtime, "owner-restore", action="restore", snapshot="snap-new"
    )
    facts = {
        "revoked_flag_snapshot": revoked,
        "superuser_snapshot": snapshot,
        "superuser_restore": restore,
        "manager_requests": [list(item) for item in sent],
    }
    RESULTS["superuser"] = facts
    assert revoked["error"] == "permission_denied", facts
    assert snapshot["ok"] and restore["ok"], facts
    assert facts["manager_requests"] == [
        ["computer_action", {"action": "snapshot"}],
        ["computer_action", {"action": "restore", "snapshot": "snap-new"}],
    ], facts
