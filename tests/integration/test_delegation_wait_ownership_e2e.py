"""#844: whoever resumes a delegation owns its record; whoever may resume it may wait on it.

Failure cases, written before the change. P delegated D and W is another Work of the same
person in the same conversation. Cases 1 to 9 are the issue's; X1 to X4 were found while
reading the code.

1   P still pursues its goal and W resumes D. Fails if the record stays with P (W's result
    then goes to P alone), W cannot wait for the round it started, or P's own earlier wait
    never ends. Three waits of P: ``read`` (past a result P read), ``unticked`` (P's round
    ended, its wait is not delivered yet) and ``unread`` (an executor without ``followup``).
2   P accepted complete, then W resumes D (#709): the four orders are covered by
    ``test_delegation_resume_parent_e2e.py`` and stay unchanged.
3   P's round still runs and W adds a requirement to it. Fails if either text is lost, a
    card is delivered twice, or the record moves away from the round P still expects.
    A ``resume`` while that round runs is refused by the connector and moves nothing.
4   W's resume is refused before any native operation is registered while P waits. Fails if
    D's state, reason or parent, or P's wait row, is not exactly what it was.
5   A delegation of another person, of another conversation, of another generation or of a
    SELF Work without a person can be waited on. For a released one, and for one whose
    session another record took, the wait must bring D's own ending and nothing of the
    record that holds the session now.
6   Moving D changes one byte of the stable blocks of P's or W's wake request. Each Work is
    woken with D under P and with D under W, every other fact equal; the dynamic
    ``work_live`` after the cache breakpoint is the only part that may differ.
7   After the move P's requests still list D as unfinished, or P cannot complete while W's
    round runs.
8   The connector restarts, or an event arrives twice, while both wait. Fails if a Work is
    woken twice, an input is added, or a result is missing.
9   An explicit ``all`` wait, a deadline or a time wait of P is satisfied, lost or fired
    early because W resumed D.
X1  W only waits, without resuming, for the round P started (Work ``ec9bb73d`` was refused
    twice in production). P must keep the record and its card.
X2  W is cancelled while its round runs. D ends with it and P's wait must end too.
X3  The resumed round asks a question. It goes to W, who can answer it; P's wait stays and
    ends with the round.
X4  The database reads of one ``wait`` call, or of one scheduler tick, grow with the number
    of delegations of the person, or scan a table.

Boundary: real group ingress, real Main and WorkScheduler activations with a scripted
provider, real SQLite and the bridge suite's TLS device WebSocket with its protocol double.
``deliver_due(now=...)`` is the scheduler's clock tick. No paid call and no real device.

Artifact: ``test-results/delegation-wait-ownership/<scenario>.json`` lists, for every Work,
its waits, why it was woken, the results it received, its model requests and its final
state. Only labels and counts, no IDs. Written even when an assertion fails.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from itertools import pairwise
from typing import Any

import pytest
from sqlalchemy import event, func, insert, literal, select, update
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_delegation_next_result_e2e import (
    ROOT,
    Device,
    Responder,
    Scene,
    _at,
    _open,
    _run,
    _signal,
    _until,
)
from tests.integration.test_external_agent_bridge import accepted_work, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate
from tests.integration.test_work_completion_lookup_e2e import start
from tests.integration.test_work_reply_ownership_e2e import _control, _event, _scope
from tests.support.canonical_identity import ensure_person

from yuki.external_agents.db_models import AgentOperationModel
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_queries import WorkQueries
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

ARTIFACT = ROOT / "test-results" / "delegation-wait-ownership"
STABLE = ("work_current_material", "work_checkpoint", "work_receipts", "work_judgment")
REFUSED = "waiting_requires_owned_execution"
HOUR = 3600


def _done(key: str) -> tuple[str, dict[str, Any], str]:
    return "manage_task", {"action": "finish", "result": "完成"}, key


class Cast(Responder):
    """One script per Work, so the order in which woken Works run does not matter."""

    def __init__(self) -> None:
        super().__init__()
        self.scripts: dict[str, list[Any]] = {}
        self.names: dict[str, str] = {}

    def __call__(self, request):
        if not self.steps:
            control = current_work_control.get()
            current = control.current["id"] if control is not None and control.current else None
            script = self.scripts.get(next((k for k, v in self.names.items() if v == current), ""))
            self.steps = [script.pop(0)] if script else []
        return super().__call__(request)


class Story(Scene):
    """P and W are roots of one person in one group; D is the delegation P started."""

    async def ask(self, who: str, goal: str, *steps: Any) -> None:
        self.responder.names = self.labels
        self.responder.steps = [start(goal, who), *steps]
        handled = await self.harness.processor.handle(
            scene._group(self.bridge.env, goal, who), MemorySender()
        )
        assert handled.reason == "chat", handled
        assert not self.responder.steps
        await settled(self.bridge)
        self.labels[who] = self.responder.results[who]["id"]

    async def delegate(self, *steps: Any) -> str:
        """P starts D and ends its turn with ``steps``; returns D's first round."""
        self.instance, _ = await directory(self.bridge)
        await self.ask(
            "P",
            "修好登录",
            (
                "start_subtask",
                {"goal": "修登录", "executor": {"agent": self.instance}, "cwd": "/D"},
                "D",
            ),
            *steps,
        )
        self.labels["D"] = self.responder.results["D"]["id"]
        (first,) = await self.rounds()
        return first

    async def rounds(self) -> list[str]:
        found = await self.rows(
            AgentOperationModel.__table__,
            AgentOperationModel.work_id == self.labels["D"],
            AgentOperationModel.action.in_(("prompt", "queue")),
        )
        return [row["id"] for row in sorted(found, key=lambda row: (row["created_at"], row["id"]))]

    async def resume_by_w(self, *steps: Any, text: str = "再补一条") -> str:
        """W continues D in the same native session; returns the new round."""
        await self.ask(
            "W",
            "登录再补一条",
            ("manage_task", {"action": "resume", "id": self.labels["D"], "text": text}, "resume"),
            *steps,
        )
        return (await self.rounds())[-1]

    async def ends(self, operation: str, text: str) -> dict[str, Any]:
        return await self.peer.fact(operation, "completed", {"status": "completed", "text": text})

    async def owner(self) -> str:
        return self.name_of((await self.parent("D"))["parent_work_id"])

    async def woken(self, label: str, **scripts: list[Any]) -> dict[str, int]:
        """Run every queued Work now; the model requests each of them made."""
        self.responder.scripts = scripts
        before = len(self.provider.ownership)
        await self.drain(label)
        return dict(Counter(self.name_of(item) for item in self.provider.ownership[before:]))

    def requests(self, who: str) -> list[Any]:
        return [
            request
            for request, owner in zip(self.provider.entered, self.provider.ownership, strict=True)
            if owner == self.labels[who]
        ]

    async def received(self, who: str) -> list[str]:
        return [item["child"] for item in await self.mailbox(who) if item["kind"] == "result"]

    async def finish(self, status: str = "passed") -> None:
        works = {}
        for who in ("P", "W"):
            if who not in self.labels:
                continue
            mail, row = await self.mailbox(who), await self.parent(who)
            works[who] = {
                "waits": await self.waits_view(who),
                "woken_by": [
                    item["reason"] if item["kind"] == "wait_signal" else f"card:{item['event']}"
                    for item in mail
                    if item["kind"] in {"wait_signal", "card"}
                ],
                "results": [item["child"] for item in mail if item["kind"] == "result"],
                # The request that started the Work ran before the Work existed.
                "model_requests": 1 + self.provider.ownership.count(self.labels[who]),
                "final": {"state": row["state"], "reason": row["reason"]},
            }
        record = await self.parent("D") if "D" in self.labels else None
        self.facts.update(
            status=status,
            works=works,
            delegation=None
            if record is None
            else {"owner": self.name_of(record["parent_work_id"]), "state": record["state"]},
            model_requests=len(self.provider.entered),
            native_commands=dict(
                sorted(Counter(command["action"] for command in self.peer.commands).items())
            ),
        )
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{self.name}.json").write_text(
            json.dumps(self.facts, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
        )


async def _story(name, database, bridge, **options) -> Story:
    return await _open(name, database, bridge, kind=Story, cast=Cast, **options)


async def _p_read_then(s: Story, *steps: Any) -> None:
    """P delegated D, was woken by its first round, read it, and ended with ``steps``."""
    first = await s.delegate(s.wait("p-1", "D"))
    await s.ends(first, "第一轮结果")
    assert await s.tick("first_round") == 1
    assert (await s.woken("first_round", P=list(steps)))["P"] == len(steps)
    assert await s.received("P") == ["D"]


def _matched(kind: str, status: str = "completed", **more: Any) -> list[dict[str, Any]]:
    return [{"kind": kind, "run": "D", "matched": {"kind": "owned_run", "status": status, **more}}]


# ------------------------------------------------------------------------------ 1


@pytest.mark.parametrize("waiting", ["read", "unticked", "unread"])
async def test_resume_moves_the_record_and_both_works_are_woken(database, bridge, waiting):
    s = await _story(f"live_parent_{waiting}", database, bridge, followup=waiting != "unread")

    async def body(s: Story) -> None:
        if waiting == "read":
            await _p_read_then(s, s.wait("p-2", "D"))
        elif waiting == "unticked":
            await s.ends(await s.delegate(s.wait("p-1", "D")), "第一轮结果")
        else:
            await _p_read_then(s, s.wait("p-2", seconds=HOUR))
        second = await s.resume_by_w(s.wait("w-1", "D"))
        assert await s.owner() == "W"
        assert (await s.parent("W"))["state"] == "waiting_external"
        # What already ended for P is delivered now; the running round is not.
        running = await s.tick("second_round_running")
        assert running == (1 if waiting == "unticked" else 0)
        if running:
            assert _signal(await s.mailbox("P"))["matched"] == _matched("owned_run", "succeeded")
            assert await s.woken("first_round_read", P=[_done("p-done")]) == {"P": 1}
            # P completes at once: the running round is W's (case 7).
            assert (await s.parent("P"))["state"] == "completed"
        await s.ends(second, "第二轮结果")
        assert await s.tick("second_round") == (2 if waiting == "read" else 1)
        assert await s.received("W") == ["D"]
        assert await s.received("P") == ["D"]  # Its own first round, and only that.
        assert _signal(await s.mailbox("W"))["matched"] == _matched("owned_run", "succeeded")
        if waiting == "read":
            assert _signal(await s.mailbox("P"))["matched"] == _matched("owned_run:next_result")
            made = await s.woken("second_round", P=[_done("p-done")], W=[_done("w-done")])
            assert made == {"P": 1, "W": 1}
        else:
            assert await s.woken("second_round", W=[_done("w-done")]) == {"W": 1}
        if waiting == "unread":
            assert await s.tick("p_time", time.time() + HOUR + 1) == 1
            assert await s.woken("p_time", P=[_done("p-done")]) == {"P": 1}
        assert "第二轮结果" in scene._plain(s.requests("W")[-1])
        assert [(await s.parent(who))["state"] for who in "PW"] == ["completed"] * 2
        assert await s.tick("nothing_left", time.time() + 2 * HOUR) == 0
        assert not [v for who in "PW" for v in await s.waits_view(who) if v["status"] == "active"]

    await _run(s, body)


# ------------------------------------------------------------------------------ 3


async def test_two_works_add_to_one_running_round(database, bridge):
    s = await _story("two_requirements", database, bridge)

    async def body(s: Story) -> None:
        first = await s.delegate(s.wait("p-1", "D"))
        await s.ask(
            "W",
            "登录再补一条",
            ("message_task", {"id": s.labels["D"], "text": "再补一条"}, "add"),
            s.wait("w-1", "D"),
        )
        assert await s.owner() == "P"
        _, second = await s.rounds()
        await s.ends(first, "第一轮结果")
        # P's wait was for the round it knew; W's is for both.
        assert await s.tick("first_round") == 1
        read = ("get_tasks", {"id": s.labels["D"], "view": "timeline"}, "p-read")
        assert await s.woken("first_round", P=[read, s.wait("p-2", "D")]) == {"P": 2}
        assert "第一轮结果" in scene._plain(s.requests("P")[-1])
        original = await s.ends(second, "第二轮结果")
        await s.peer.replay(original)
        await s.ends(second, "第二轮结果")
        assert await s.tick("second_round") == 2
        assert await s.received("P") == ["D"] and await s.received("W") == []
        read = ("get_tasks", {"id": s.labels["D"], "view": "timeline"}, "w-read")
        made = await s.woken("second_round", P=[_done("p-done")], W=[read, _done("w-done")])
        assert made == {"P": 1, "W": 2}
        seen = scene._plain(s.requests("W")[-1])
        assert "第一轮结果" in seen and "第二轮结果" in seen
        assert "第二轮结果" in scene._plain(s.requests("P")[-1])
        assert await s.tick("nothing_left") == 0

    await _run(s, body)


async def test_resume_of_a_running_round_moves_nothing(database, bridge):
    s = await _story("resume_while_running", database, bridge)

    async def body(s: Story) -> None:
        first = await s.delegate(s.wait("p-1", "D"))
        # As the Claude connector answers a prompt to a session that is still busy.
        s.peer.fail["prompt"] = {"code": "conflict", "message": "Original session is busy"}
        await s.resume_by_w(s.wait("w-1", seconds=HOUR))
        assert await s.owner() == "P"
        assert (await s.parent("D"))["state"] == "waiting_external"
        await s.ends(first, "第一轮结果")
        assert await s.tick("first_round") == 1
        assert await s.received("P") == ["D"] and await s.received("W") == []
        assert "第一轮结果" in json.dumps(
            [json.loads(r["payload_json"]) for r in await s.rows(inputs)], ensure_ascii=False
        )

    await _run(s, body)


# ------------------------------------------------------------------------------ 4


async def test_refused_resume_gives_record_and_wait_back(database, bridge):
    s = await _story("refused_resume", database, bridge)

    async def body(s: Story) -> None:
        await _p_read_then(s, s.wait("p-2", "D"))
        fields = ("state", "reason", "parent_work_id")

        async def facts() -> dict[str, Any]:
            record = await s.parent("D")
            return {
                "record": {key: record[key] for key in fields},
                "waits": await s.bindings("P"),
                "mailbox": await s.mailbox("P"),
            }

        before = await facts()
        # The live catalog stops declaring scope: refused before anything is registered.
        row = {
            **s.peer.instance(),
            "capabilities": [c for c in s.peer.capabilities if c != "scope"],
        }
        s.peer.catalog_ready.clear()
        await s.peer.socket.send(json.dumps({"type": "catalog", "instances": [row]}))
        await s.peer.catalog_ready.wait()
        await s.resume_by_w(_done("w-done"))
        assert s.responder.results["resume"]["error"] == "connector_outdated"
        assert await facts() == before
        assert await s.tick("refused") == 0
        # D's own next result still reaches P, once.
        (first,) = await s.rounds()
        await s.peer.fact(first, "progress", {"status": "running", "self_started": True}, turn="t")
        await s.peer.fact(first, "completed", {"status": "completed", "text": "后续"}, turn="t")
        assert await s.tick("next_result") == 1
        assert _signal(await s.mailbox("P"))["matched"] == _matched("owned_run:next_result")

    await _run(s, body)


# ------------------------------------------------------------------------------ 5


@pytest.fixture
async def peer(bridge):
    device = await Device(bridge).start()
    try:
        yield device
    finally:
        await device.close()


async def _mail(bridge, work_id: str) -> list[dict[str, Any]]:
    async with bridge.database.read_session() as reader:
        rows = await reader.scalars(
            select(inputs.c.payload_json).where(inputs.c.work_id == work_id)
        )
        return [json.loads(row) for row in rows]


@pytest.mark.parametrize("caller", ["other_person", "no_person", "other_conversation"])
async def test_who_may_not_resume_here_may_not_wait(bridge, peer, caller):
    instance, _ = await directory(bridge)
    repository = WorkRepository(bridge.database)
    async with accepted_work(bridge) as owner:
        record, first = await _delegate(bridge, owner, instance, key="d", cwd="/d")
    async with bridge.database.immediate_session() as writer:
        stranger = await ensure_person(writer, "30003")
    if caller == "other_conversation":
        scope = await _scope(bridge.database, "qq")
        other = await _control(repository, await _event(bridge.database, scope, "private"), "same")
        try:
            assert other.source.actor_person_id == bridge.env.person
            refused = [
                await other.tool_outcome("wait", {"for": [{"run": run}]}, f"wait-{index}")
                for index, run in enumerate((record, first.run_id))
            ]
        finally:
            await repository.release(other.lease)
    else:
        async with accepted_work(bridge) as other:
            other.source = other.source.model_copy(
                update={"actor_person_id": stranger if caller == "other_person" else None}
            )
            refused = [
                await other.tool_outcome("wait", {"for": [{"run": run}]}, f"wait-{index}")
                for index, run in enumerate((record, first.run_id))
            ]
            # Nor for itself, whoever it acts for.
            refused.append(
                await other.tool_outcome("wait", {"for": [{"run": other.current["id"]}]}, "self")
            )
    assert {item.error_code for item in refused} == {REFUSED}
    async with bridge.database.read_session() as reader:
        assert await reader.scalar(select(func.count()).select_from(waits)) == 0


@pytest.mark.parametrize("ending", ["released", "taken_over"])
async def test_wait_on_an_ended_record_never_reads_the_current_holder(bridge, peer, ending):
    instance, _ = await directory(bridge)
    waiting = WorkWaitRepository(WorkRepository(bridge.database))
    taken = None
    async with accepted_work(bridge) as owner:
        record, first = await _delegate(bridge, owner, instance, key="d", cwd="/d")
        await peer.fact(first.id, "completed", {"status": "completed", "text": "D 的结果"})
        if ending == "released":
            released = await owner.tool_outcome(
                "manage_task", {"action": "release", "id": record}, "release"
            )
            assert released.ok, released
            await settled(bridge)
        else:
            _, taken = await _delegate(bridge, owner, instance, first.session_id, key="t")
            assert taken.session_id == first.session_id
    async with accepted_work(bridge) as other:
        waited = await other.tool_outcome("wait", {"for": [{"run": record}]}, "wait")
        assert waited.ok, waited
        identity = other.current["id"]
        row = await other.repository.get(identity)
        await other.repository.transition(
            other.lease, identity, row["revision"], "waiting_external"
        )
    assert await waiting.deliver_due() == 1
    (signal,) = [json.loads(item["text"]) for item in await _mail(bridge, identity)]
    (condition,) = signal["conditions"]
    # D ended on its own terms; its text is never part of a wait signal.
    assert condition["matched"]["status"] == "completed" and "D 的结果" not in json.dumps(
        signal, ensure_ascii=False
    )
    if taken is not None:
        await peer.fact(taken.id, "completed", {"status": "completed", "text": "T 的结果"})
        assert await waiting.deliver_due() == 0
        assert len(await _mail(bridge, identity)) == 1


# ------------------------------------------------------------------------------ 6


def _parts(request) -> tuple[list[tuple[str, bool]], dict[str, Any]]:
    """The stable blocks' exact text in order (with their breakpoint) and the live block."""
    stable, live = [], {}
    for message in request.messages:
        text = message.content if isinstance(message.content, str) else ""
        if not text.lstrip().startswith('{"kind"'):
            continue
        value = json.loads(text)
        if value["kind"] in STABLE:
            assert not live, "a stable block follows the live block"
            stable.append((text, message.cache_breakpoint))
        elif value["kind"] == "work_live":
            live = value
    assert stable and stable[-1][1], "the breakpoint closes the stable blocks"
    return stable, live


def _appended(earlier: list[tuple[str, bool]], later: list[tuple[str, bool]]) -> list[str]:
    """The effect keys ``later`` adds; every block of ``earlier`` is there, byte for byte."""
    kept = len(earlier)
    assert [text for text, _ in later[:kept]] == [text for text, _ in earlier]
    added = [json.loads(text) for text, _ in later[kept:]]
    assert {block["kind"] for block in added} <= {"work_receipts"}, added
    return [row["effect_key"] for block in added for row in block["execution_evidence"]]


async def test_owner_changes_no_stable_byte_of_either_work(database, bridge):
    s = await _story("stable_blocks", database, bridge)
    wakes: dict[str, list[dict[str, Any]]] = {"P": [], "W": []}

    async def wake(who: str, *steps: Any) -> None:
        """Only this Work's timer is due; it takes ``steps`` and waits for its timer again."""
        async with s.database.immediate_session() as writer:
            await writer.execute(
                update(waits)
                .where(waits.c.status == "active", waits.c.work_id == s.labels[who])
                .values(conditions_json=func.json_set(waits.c.conditions_json, "$[0].due", 1.0))
            )
        label, owner = f"{who}_{len(wakes[who])}", await s.owner()
        assert await s.tick(label) == 1
        script = [*steps, s.wait(f"{label}-wait", seconds=HOUR)]
        first = len(s.requests(who))
        assert await s.woken(label, **{who: script}) == {who: len(steps) + 1}
        stable, live = _parts(s.requests(who)[first])
        wakes[who].append(
            {
                "owner": owner,
                "stable": stable,
                "unfinished": [
                    s.name_of(i["id"])
                    for i in live.get("subtasks", ())
                    if i["state"] != "completed"
                ],
            }
        )

    async def windows() -> dict[str, Any]:
        """The only stable material read through the Work tree, at one stored state."""
        repository = WorkRepository(s.database)
        lease = await repository.acquire(s.bridge.env.context.conversation_id, 1)
        try:
            return {
                who: await repository.effect_window(lease, s.labels[who], limit=32)
                for who in ("P", "W")
            }
        finally:
            await repository.release(lease)

    async def owned_by(who: str) -> None:
        """The owner as the only changed fact."""
        async with s.database.immediate_session() as writer:
            await writer.execute(
                update(work)
                .where(work.c.id == s.labels["D"])
                .values(parent_work_id=s.labels[who], revision=work.c.revision + 1)
            )

    async def body(s: Story) -> None:
        await _p_read_then(s, s.wait("p-2", seconds=HOUR))
        await s.ask("W", "登录再补一条", s.wait("w-0", seconds=HOUR))
        await wake("P")
        resume = {"action": "resume", "id": s.labels["D"], "text": "再补一条"}
        await wake("W", ("manage_task", resume, "resume"))
        await settled(s.bridge)
        assert await s.owner() == "W"
        read = {}
        for owner in ("W", "P", "W"):
            await owned_by(owner)
            now = await windows()
            await owned_by("P" if owner == "W" else "W")
            assert await windows() == now
            await owned_by(owner)
            read[owner] = now
            await wake("P")
            await wake("W")
        for who, found in wakes.items():
            for earlier, later in pairwise(found):
                added = _appended(earlier["stable"], later["stable"])
                # What a wake adds is this Work's own calls of the wake before it.
                rows = await s.rows(effects, effects.c.effect_key.in_(added))
                assert added and {row["work_id"] for row in rows} == {s.labels[who]}, rows
        s.check(
            "wakes",
            {
                who: [
                    {
                        "owner_of_D": item["owner"],
                        "stable_blocks": len(item["stable"]),
                        "stable_bytes": sum(len(text.encode()) for text, _ in item["stable"]),
                        "unfinished": item["unfinished"],
                    }
                    for item in found
                ]
                for who, found in wakes.items()
            },
        )
        # The dynamic block after the breakpoint is where the owner shows, and only there.
        for who, found in wakes.items():
            for item in found[1:]:
                assert item["unfinished"] == (["D"] if item["owner"] == who else []), wakes

    await _run(s, body)


# ------------------------------------------------------------------------------ 7


async def test_earlier_parent_completes_while_the_resumed_round_runs(database, bridge):
    s = await _story("earlier_parent_completes", database, bridge)

    async def body(s: Story) -> None:
        await _p_read_then(s, s.wait("p-2", seconds=HOUR))
        second = await s.resume_by_w(s.wait("w-1", "D"))
        assert await s.tick("p_time", time.time() + HOUR + 1) == 1
        assert await s.woken("p_time", P=[_done("p-done")]) == {"P": 1}
        _, live = _parts(s.requests("P")[-1])
        assert "subtasks" not in live  # The record is W's now.
        assert (await s.parent("P"))["state"] == "completed"
        await s.ends(second, "第二轮结果")
        assert await s.tick("second_round") == 1
        assert await s.received("P") == ["D"] and await s.received("W") == ["D"]

    await _run(s, body)


# ------------------------------------------------------------------------------ 8


@pytest.mark.parametrize("when", ["after_the_end", "while_running"])
async def test_reconnect_and_replay_wake_each_work_once(database, bridge, when):
    s = await _story(f"reconnect_{when}", database, bridge)

    async def body(s: Story) -> None:
        await _p_read_then(s, s.wait("p-2", "D"))
        second = await s.resume_by_w(s.wait("w-1", "D"))
        if when == "while_running":
            await s.peer.close()

            async def told() -> bool:
                return (await s.parent("W"))["state"] == "queued"

            await _until(told)
            # The device's fact goes to the Work that owns the record; it waits again.
            assert await s.woken("offline", W=[s.wait("w-2", "D")]) == {"W": 1}
            await s.peer.start()
        original = await s.ends(second, "第二轮结果")
        if when == "after_the_end":
            await s.peer.close()
            await s.peer.start()
        await s.peer.replay(original)
        await s.ends(second, "第二轮结果")
        assert await s.tick("second_round") == 2
        assert await s.received("W") == ["D"] and await s.received("P") == ["D"]
        await s.peer.replay(original)
        made = await s.woken("second_round", P=[_done("p-done")], W=[_done("w-done")])
        assert made == {"P": 1, "W": 1}
        assert await s.tick("nothing_left") == 0
        assert [(await s.parent(who))["state"] for who in "PW"] == ["completed"] * 2

    await _run(s, body)


# ------------------------------------------------------------------------------ 9


@pytest.mark.parametrize("form", ["all", "deadline"])
async def test_explicit_conditions_of_the_earlier_parent_hold(database, bridge, form):
    s = await _story(f"explicit_{form}", database, bridge)

    async def body(s: Story) -> None:
        if form == "all":
            await _p_read_then(s, s.wait("p-2", "D", seconds=HOUR, all=True))
        else:
            await _p_read_then(s, s.wait("p-2", "D", deadline=_at(time.time() + HOUR)))
        due = time.time() + HOUR + 1
        second = await s.resume_by_w(s.wait("w-1", "D"))
        assert await s.tick("second_round_running") == 0
        if form == "all":
            await s.ends(second, "第二轮结果")
            assert await s.tick("second_round") == 1  # W only: P's time is not due.
            assert (await s.parent("P"))["state"] == "waiting_external"
            assert await s.tick("time_due", due) == 1
            signal = _signal(await s.mailbox("P"))
            assert [item["kind"] for item in signal["matched"]] == [
                "owned_run:native_terminal",
                "time_due",
            ]
        else:
            assert await s.tick("deadline", due) == 1
            signal = _signal(await s.mailbox("P"))
            assert (signal["reason"], signal["matched"]) == ("deadline", [])
            assert (await s.parent("W"))["state"] == "waiting_external"
            await s.ends(second, "第二轮结果")
            assert await s.tick("second_round", due) == 1
        assert await s.received("W") == ["D"]
        assert await s.tick("nothing_left", due + HOUR) == 0

    await _run(s, body)


# ------------------------------------------------------------------------------ X1 X2 X3


async def test_a_work_that_only_waits_leaves_the_record_where_it_is(database, bridge):
    s = await _story("only_waits", database, bridge)

    async def body(s: Story) -> None:
        first = await s.delegate(s.wait("p-1", "D"))
        await s.ask("W", "修好后发版", s.wait("w-1", "D"))
        assert (await s.parent("W"))["state"] == "waiting_external"
        assert await s.owner() == "P"
        await s.ends(first, "第一轮结果")
        assert await s.tick("first_round") == 2
        assert await s.received("P") == ["D"] and await s.received("W") == []
        assert _signal(await s.mailbox("W"))["matched"] == _matched("owned_run", "succeeded")
        read = ("get_tasks", {"id": s.labels["D"]}, "w-read")
        made = await s.woken("first_round", P=[_done("p-done")], W=[read, _done("w-done")])
        assert made == {"P": 1, "W": 2}
        assert "第一轮结果" in scene._plain(s.requests("W")[-1])

    await _run(s, body)


async def test_cancelled_resumer_ends_the_earlier_wait(database, bridge):
    s = await _story("resumer_cancelled", database, bridge)

    async def body(s: Story) -> None:
        await _p_read_then(s, s.wait("p-2", "D"))
        await s.resume_by_w(s.wait("w-1", "D"))
        async with accepted_work(s.bridge) as other:
            cancelled = await other.tool_outcome(
                "manage_task", {"action": "cancel", "id": s.labels["W"]}, "cancel-w"
            )
            assert cancelled.ok, cancelled
        await settled(s.bridge)
        s.check("record", (await s.parent("D"))["state"])
        # The scheduler's maintenance pass publishes the ending of a child stopped with its tree.
        await SubagentRepository(WorkRepository(s.database)).maintain(None)
        assert await s.until_delivered("resumer_cancelled") == 1
        (condition,) = _signal(await s.mailbox("P"))["matched"]
        assert condition["matched"]["status"] in {"cancelled", "unknown"}, condition
        assert (await s.parent("P"))["state"] == "queued"

    await _run(s, body)


async def test_question_of_the_resumed_round_goes_to_its_owner(database, bridge):
    s = await _story("question", database, bridge)

    async def body(s: Story) -> None:
        await _p_read_then(s, s.wait("p-2", "D"))
        second = await s.resume_by_w(s.wait("w-1", "D"))
        await s.peer.fact(
            second,
            "permission",
            {
                "native_request_id": "bash-1",
                "tool": "Bash",
                "connection_id": "c1",
                "options": ["allow", "deny"],
            },
        )
        cards = {who: [i for i in await s.mailbox(who) if i["kind"] == "card"] for who in "PW"}
        assert (len(cards["P"]), len(cards["W"])) == (0, 1)
        assert (await s.parent("P"))["state"] == "waiting_external"
        (row,) = await s.rows(
            inputs, inputs.c.work_id == s.labels["W"], inputs.c.source_key.like("delegation:%")
        )
        permission = json.loads(json.loads(row["payload_json"])["text"])["permission_id"]
        answer = {"id": s.labels["D"], "reply_to": permission, "answer": "allow", "text": "可以"}
        made = await s.woken("question", W=[("message_task", answer, "answer"), s.wait("w-2", "D")])
        assert made == {"W": 2}
        await s.ends(second, "第二轮结果")
        assert await s.tick("second_round") == 2
        assert await s.received("W") == ["D"] and await s.received("P") == ["D"]

    await _run(s, body)


# ------------------------------------------------------------------------------ X4


async def test_waiting_reads_do_not_grow_with_the_persons_delegations(bridge, peer):
    """X4: statements of one ``wait`` and one tick, with 1 and with 401 delegations."""
    instance, _ = await directory(bridge)
    database = bridge.database
    waiting = WorkWaitRepository(WorkRepository(database))
    seen: list[tuple[str, Any]] = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        seen.append((statement, parameters))

    async def measure(label: str) -> tuple[str, dict[str, int], dict[str, Any]]:
        async with accepted_work(bridge) as owner:
            record, first = await _delegate(bridge, owner, instance, key=label, cwd=f"/{label}")
        async with accepted_work(bridge) as other:
            async with database.read_session() as reader:
                access = WorkQueries.native_access(other.source).subquery()
                counts = {"delegations": await reader.scalar(select(func.count(access.c.id)))}
            seen.clear()
            waited = await other.tool_outcome("wait", {"for": [{"run": record}]}, f"w-{label}")
            assert waited.ok, waited
            counts["wait"] = len(seen)
            identity = other.current["id"]
            # Capture the ownership lookup by its two actual inputs, in either traversal order.
            ownership = next(item for item in seen if record in item[1] and identity in item[1])
            row = await other.repository.get(identity)
            await other.repository.transition(
                other.lease, identity, row["revision"], "waiting_external"
            )
        await peer.fact(first.id, "completed", {"status": "completed", "text": label})
        seen.clear()
        assert await waiting.deliver_due() == 1
        counts["tick"] = len(seen)
        tick = next(item for item in seen if "requested_runs" in item[0])
        return record, counts, {"wait": ownership, "tick": tick}

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        record, few, _ = await measure("few")
        async with database.immediate_session() as writer:
            numbers = func.json_each(json.dumps(list(range(400)))).table_valued("value")
            for table, key in ((work, "id"), (children, "work_id")):
                copied = {key: literal("copy-"), "source_key": literal("copy-")}
                await writer.execute(
                    insert(table).from_select(
                        [column.name for column in table.c],
                        select(
                            *(
                                copied[column.name].op("||")(numbers.c.value)
                                if column.name in copied
                                else column
                                for column in table.c
                            )
                        )
                        .select_from(table.join(numbers, literal(True)))
                        .where(table.c[key] == record),
                    )
                )
        _, many, changed = await measure("many")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    # The two queries this rule lives in: who may wait, and the runs a tick reads.
    plans = {}
    async with database.engine.connect() as connection:
        for name, (statement, parameters) in changed.items():
            rows = await connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
            plans[name] = [line for (*_, line) in rows]
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / "query_cost.json").write_text(
        json.dumps({"statements": [few, many], "plans": plans}, indent=1) + "\n", encoding="utf-8"
    )
    assert (few.pop("delegations"), many.pop("delegations")) == (1, 402)
    assert few == many
    scanned = [line for lines in plans.values() for line in lines if line.startswith("SCAN")]
    assert not [
        line for line in scanned if "runtime_" in line or "sandbox_" in line or "external_" in line
    ], plans
