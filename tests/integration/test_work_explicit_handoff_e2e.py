"""Exercise S15 through Processor, Main, SQLite, Social and the real Scheduler.

Failure cases specified before implementation
- A whole new instruction is dropped, rewritten or duplicated when the model
  first checks tasks or chat, within one response or across paid responses.
- A question or timer remains armed, a failed Work loses its chain, the old
  query changes owners, or a fresh root processes the instruction instead.
- A bare wake carries the whole message, including material addressed to A.
- An interjection is forwarded using the busy Work's original trigger instead
  of the selected event, or a mere status check takes over the interjection.
- A different member, another conversation, an old event or a group fragment
  can change the target. A final completion or cancellation can reopen.
- A separate group clarification is lost or the mixed message goes to B.
- A timer reassigns the original request, an adopted or assigned input goes
  to another Work as a whole, or a generation reset revives an old target.
- An audio-only interjection loses its stored transcript on handoff. Protect
  the distinct ability to split two private assignments from a single event.
- A quoted speaker's voice is transferred as the current speaker's instruction.
- Losing the current paid response before or after handoff repurchases its
  tools, replays its input twice or loses the handoff after a cold restart.
- A pre-upgrade background query lends the original trigger to a new turn.
  Only a previously paid private fragment may retain that old interpretation.
- Waking an already queued target fails or creates a second input.
- A public summary omits the pending correction and the target consumes its
  input without ever seeing the original instruction in a Main request.
- A restart after saving that summary but before publishing its checkpoint
  buys the summary again or drops the correction while rebuilding Main.
- A cut also covers the next batch, whose inputs are then incorrectly
  deduplicated against the pre-cut chat.
- A handed-off requirement is presented as a fresh decision. An update
  naming its event fails, takes ownership of a sibling assignment, or
  overwrites the original effect of a previously adopted interjection.
- A transferred event from the same source can still change the old host.

Reproduce with pytest -q tests/integration/test_work_explicit_handoff_e2e.py
and inspect test-results/work-explicit-handoff/*.json.
"""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_model_invocation_request_kind_e2e import oracle
from tests.integration.test_work_contract_cutover_e2e import upgrade
from tests.integration.test_work_foreground_e2e import _drain, _reopen
from tests.support.canonical_identity import ensure_person
from tests.unit.test_auto_reply_merge import VOICE_REQUIREMENT, _asr, _voice
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.conversation.hydrate import bump_canonical_generation
from yuki.domain.messages import ChatResponse, SenderIdentity
from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, journal, work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

AMENDMENT = "继续 A，改用 Documents-RED 目录。"
STATES = {
    "question": "waiting_user",
    "timer": "waiting_external",
    "fail": "failed",
    "finish": "completed",
    "cancel": "cancelled",
}


def task(action, key, **args):
    return scene._call("manage_task", {"action": action, **args}, key)


def batch(*responses):
    return ChatResponse("", 0, tool_calls=tuple(step.tool_calls[0] for step in responses))


def handoff(target, **args):
    return task(
        "resume",
        "transfer",
        id=target,
        event_id=current_work_control.get().source.trigger_event_id,
        **args,
    )


@pytest.fixture
def evidence(request):
    facts = {}
    yield facts
    root = Path("test-results/work-explicit-handoff")
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{request.node.name}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


@pytest.fixture
async def lab(evidence, database, tmp_path, monkeypatch):
    script = []
    results = {}

    def respond(req):
        step = script.pop(0) if script else "done"
        return step(req) if callable(step) else step

    provider = scene.ScriptedProvider(respond)
    env, harness, chat, settings = await scene._private_scene(
        database, tmp_path, provider, conversation_auto_reply_enabled=False
    )
    runner = chat.runtime.runner
    execute = runner._execute_control_call

    async def observe(call, *args, **kwargs):
        output, ran = await execute(call, *args, **kwargs)
        results[call.id] = json.loads(output)
        return output, ran

    monkeypatch.setattr(runner, "_execute_control_call", observe)

    async def handle(message):
        return await harness.processor.handle(message, MemorySender())

    evidence.update(receipts=results, model_owners=provider.ownership)
    return SimpleNamespace(
        script=script,
        provider=provider,
        env=env,
        harness=harness,
        runner=runner,
        settings=settings,
        results=results,
        evidence=evidence,
        handle=handle,
        db=database,
    )


async def park(lab, inbound, state, goal="A", *, seconds=3600):
    lab.script.append(task("start", f"open-{goal}", goal=goal))
    if state == "question":
        lab.script.extend(
            [
                scene._call("send", {"text": "Which folder?"}, "ask"),
                lambda req: scene._call(
                    "wait",
                    {"for": [{"question_event_id": scene._tool_results(req)["ask"]["event_id"]}]},
                    "watch",
                ),
            ]
        )
    elif state == "timer":
        lab.script.append(scene._call("wait", {"for": [{"seconds": seconds}]}, f"timer-{goal}"))
    else:
        lab.script.append(task(state, f"close-{goal}", text="fixture"))
    await lab.handle(inbound(lab.env, f"Prepare {goal}", goal))
    (original,) = await scene._rows(lab.db, work, work.c.goal == goal)
    assert original["state"] == STATES[state], lab.results
    return original


async def facts(lab, db, event):
    roots = await scene._rows(db, work)
    rows = await scene._rows(db, inputs, inputs.c.event_id == event)
    owners = []
    receipts = {}
    for row in await scene._rows(db, effects):
        receipt = json.loads(row["receipt_json"])
        call = receipt.get("invocation", {}).get("provider_call_id")
        if call in {"read", "transfer", "wake"}:
            receipts[row["effect_key"]] = [call, row["work_id"], row["state"]]
        if call == "read":
            owners.append(row["work_id"])
    lab.evidence.update(
        event=event,
        read_owners=owners,
        effects=receipts,
        roots={r["id"]: [r["goal"], r["state"], r["model_requests"]] for r in roots},
        inputs=[
            {k: r[k] for k in ("id", "event_id", "work_id", "state", "disposition", "payload_json")}
            for r in rows
        ],
    )
    assert all(state == "accepted" for call, _, state in receipts.values() if call == "read")
    return {r["id"]: r for r in roots}, rows, owners


@pytest.mark.parametrize("inbound", [scene._private, scene._group], ids=["private", "group"])
@pytest.mark.parametrize("state", ["fail", "question", "timer"])
@pytest.mark.parametrize("path", ["direct", "get_same", "get_next", "read_same", "read_next"])
async def test_whole_instruction(lab, inbound, state, path):
    original = await park(lab, inbound, state)
    target = original["id"]
    query = (
        scene._call("get_tasks", {"id": target}, "lookup")
        if path.startswith("get")
        else scene._call("read_chat", {"limit": 1}, "read")
    )
    if path.endswith("next"):
        lab.script.append(query)
    lab.script.append(
        lambda _: batch(query, handoff(target)) if path.endswith("same") else handoff(target)
    )
    message = inbound(lab.env, AMENDMENT, "amend")
    await lab.handle(message)
    assert (await lab.handle(message)).reason == "duplicate_delivery"
    event = await scene._event_id(lab.db, "amend")
    roots, rows, read_owners = await facts(lab, lab.db, event)
    if path.startswith("get"):
        assert lab.results["lookup"]["id"] == target
    result = lab.results["transfer"]
    assert result.get("event_id") == event and result.get("input_id"), result
    (entry,) = rows
    assert (entry["id"], entry["work_id"]) == (result["input_id"], target)
    assert AMENDMENT in json.loads(entry["payload_json"])["text"]
    assert roots[target]["state"] == "queued"
    assert not await scene._rows(
        lab.db, waits, waits.c.work_id == target, waits.c.status == "active"
    )
    if path.startswith("read"):
        (owner,) = read_owners
        assert owner != target and owner in roots
        assert json.loads(roots[owner]["checkpoint_json"])["admission"] == "host_execution"
    else:
        assert set(roots) == {target}
    before = len(lab.provider.entered)
    await _drain(lab.db, lab.harness, lab.env.router)
    roots, rows, final_owners = await facts(lab, lab.db, event)
    assert final_owners == read_owners
    assert len(rows) == 1 and rows[0]["state"] == "consumed"
    assert roots[target]["state"] == "completed"
    assert roots[target]["model_requests"] > original["model_requests"]
    visits = [
        req
        for owner, req in zip(
            lab.provider.ownership[before:], lab.provider.entered[before:], strict=True
        )
        if owner == target
    ]
    assert len(visits) == 1 and "Documents-RED" in scene._plain(visits[0])


@pytest.mark.parametrize(
    ("inbound", "fragment"),
    [(scene._private, False), (scene._group, False), (scene._private, True)],
    ids=["private", "group", "split"],
)
async def test_update_after_handoff_keeps_existing_assignment(lab, inbound, fragment):
    target = (await park(lab, inbound, "timer"))["id"]
    text = "论文重点检查统计设计"
    expected = {target: text}
    if fragment:
        other = (await park(lab, inbound, "timer", "B"))["id"]
        expected[other] = "代码只读审查"
        lab.script.append(
            lambda _: batch(
                handoff(target, text=text),
                task(
                    "resume",
                    "other",
                    id=other,
                    event_id=current_work_control.get().source.trigger_event_id,
                    text=expected[other],
                ),
            )
        )
    else:
        lab.script.append(lambda _: handoff(target))
    await lab.handle(inbound(lab.env, "，".join(expected.values()), "supplement"))
    event = await scene._event_id(lab.db, "supplement")

    def amend(req):
        owner = current_work_control.get().current["id"]
        lab.evidence.setdefault("assignment", {})[owner] = [
            m.content for m in req.messages if f"event_id={event}" in (m.content or "")
        ]
        return task("update", owner, event_id=event, goal=expected[owner])

    for _ in expected:
        lab.script.extend([amend, "done"])
    await _drain(lab.db, lab.harness, lab.env.router)
    roots, rows, _ = await facts(lab, lab.db, event)
    assert {r["id"]: r["goal"] for r in roots.values()} == expected, lab.results
    assert len(rows) == len(expected)
    for row in rows:
        owner = row["work_id"]
        assert lab.results[owner]["id"] == owner
        assert row["state"] == "consumed"
        assert row["disposition"] is row["effect_key"] is None
        assert json.loads(row["payload_json"])["text"] == expected[owner]
        assert any("已归入当前任务" in s for s in lab.evidence["assignment"][owner])


@pytest.mark.parametrize("inbound", [scene._private, scene._group], ids=["private", "group"])
@pytest.mark.parametrize("query", [False, True], ids=["neutral", "current"])
@pytest.mark.parametrize("state", ["fail", "question", "timer"])
async def test_wake_only(lab, inbound, query, state):
    target = (await park(lab, inbound, state))["id"]
    if query:
        lab.script.append(scene._call("read_chat", {"limit": 1}, "read"))
    lab.script.append(task("resume", "wake", id=target))
    lab.script.append(task("resume", "wake-again", id=target))
    await lab.handle(inbound(lab.env, "只唤醒 A。另一个任务用 BLUE 目录。", "wake"))
    roots, rows, _ = await facts(lab, lab.db, await scene._event_id(lab.db, "wake"))
    assert lab.results["wake"] == {"id": target, "status": "queued", "input_delivered": False}
    assert lab.results["wake-again"] == lab.results["wake"]
    assert roots[target]["state"] == "queued"
    assert not [r for r in rows if r["work_id"] == target]
    assert scene._tool_results(lab.provider.entered[-1])["wake"] == lab.results["wake"]


@asynccontextmanager
async def busy_work(lab, inbound, goal):
    provider = lab.provider
    pause = len(provider.entered) + 2
    provider.arrived[pause] = asyncio.Event()
    provider.release[pause] = asyncio.Event()
    lab.script.extend(
        [task("start", f"open-{goal}", goal=goal), scene._call("get_tasks", {}, "inspect")]
    )
    busy = asyncio.create_task(lab.handle(inbound(lab.env, f"Prepare {goal}", goal)))
    try:
        await provider.wait(pause)
        yield
    finally:
        provider.release[pause].set()
        await asyncio.wait_for(busy, 10)


async def test_repeat_adoption_keeps_first_effect_and_rejects_transferred_event(lab):
    target = (await park(lab, scene._private, "timer"))["id"]
    async with busy_work(lab, scene._private, "B"):
        for name in ("one", "two", "other"):
            await lab.handle(scene._private(lab.env, f"补充 {name}", name))
        one, two, other = [await scene._event_id(lab.db, i) for i in ("one", "two", "other")]
        lab.script.extend(
            [
                task("update", "first", event_id=one),
                task("resume", "transfer", id=target, event_id=other),
                task("update", "invalid", event_ids=[one, two, other], goal="wrong"),
                task("update", "both", event_ids=[one, two], goal="B updated"),
                task("update", "again", event_id=one),
            ]
        )
    roots, _, _ = await facts(lab, lab.db, other)
    (host,) = [r for r in roots.values() if r["id"] != target]
    items = await scene._rows(lab.db, inputs, inputs.c.work_id == host["id"])
    keys = {r["event_id"]: r["effect_key"] for r in items}
    lab.evidence["effect_keys"] = keys
    assert lab.results["invalid"]["error"] == "work_input_not_open"
    assert lab.results["both"]["id"] == lab.results["again"]["id"] == host["id"]
    assert host["goal"] == "B updated"
    assert keys[one].endswith(":first") and keys[two].endswith(":both")
    assert {r["event_id"]: r["disposition"] for r in items} == {
        one: "adopted",
        two: "adopted",
        other: "transferred",
    }


@pytest.mark.parametrize("inbound", [scene._private, scene._group], ids=["private", "group"])
@pytest.mark.parametrize("case", ["aside", "explicit", "adopted", "voice"])
async def test_interjection_while_busy(lab, inbound, case):
    target = (await park(lab, inbound, "timer"))["id"]
    async with busy_work(lab, inbound, "B"):
        text = "今天开会吗？" if case == "aside" else AMENDMENT
        message = inbound(lab.env, text, "aside")
        if case == "voice":
            _asr(lab.harness.processor)
            message = _voice(message)
        await lab.handle(message)
        event = await scene._event_id(lab.db, "aside")
        if case == "adopted":
            lab.script.append(task("update", "adopt", event_id=event))
        if case != "aside":
            lab.script.append(task("resume", "transfer", id=target, event_id=event))
        if case == "explicit":
            # A second provider call may ask for the original receipt even
            # though the first transfer already resolved the open input.
            lab.script.append(task("resume", "repeat", id=target, event_id=event))
    await _drain(lab.db, lab.harness, lab.env.router)
    roots, rows, _ = await facts(lab, lab.db, event)
    (host,) = [r for r in rows if r["work_id"] != target]
    assert roots[host["work_id"]]["goal"] == "B"
    if case in {"voice", "explicit"}:
        assert host["disposition"] == "transferred"
        (entry,) = [r for r in rows if r["work_id"] == target]
        assert lab.results["transfer"]["input_id"] == entry["id"]
        if case == "voice":
            assert VOICE_REQUIREMENT in json.loads(host["payload_json"])["text"]
            assert VOICE_REQUIREMENT in json.loads(entry["payload_json"])["text"]
        else:
            assert json.loads(entry["payload_json"])["text"] == AMENDMENT
            assert lab.results["repeat"]["input_id"] == entry["id"]
        assert roots[target]["state"] == "completed"
    else:
        if case == "adopted":
            assert host["disposition"] == "adopted"
            assert lab.results["transfer"].get("ok") is False
        assert len(rows) == 1 and host["disposition"] != "transferred"
        assert roots[target]["state"] == "waiting_external"


@pytest.mark.parametrize("inbound", [scene._private, scene._group], ids=["private", "group"])
@pytest.mark.parametrize("source", ["timer", "assigned", "timer_fragment", "assigned_fragment"])
async def test_wakeup_cannot_reassign_original(lab, inbound, source):
    a = (await park(lab, inbound, "timer"))["id"]
    b = (await park(lab, inbound, "timer", "B", seconds=60))["id"]
    if source.startswith("timer"):
        assert await WorkWaitRepository(WorkRepository(lab.db)).deliver_due(time.time() + 61) == 1
        event = await scene._event_id(lab.db, "B")
    else:
        lab.script.append(lambda _: handoff(b))
        await lab.handle(inbound(lab.env, "新增要求只给 B", "b-only"))
        event = await scene._event_id(lab.db, "b-only")
    part = {"text": "给 A 的资料"} if source.endswith("_fragment") else {}
    lab.script.append(task("resume", "reassign", id=a, event_id=event, **part))
    before = len(lab.provider.entered)
    await _drain(lab.db, lab.harness, lab.env.router)
    roots, rows, _ = await facts(lab, lab.db, event)
    assert lab.provider.ownership[before] == b
    assert lab.results["reassign"].get("ok") is False
    assert roots[a]["state"] == "waiting_external"
    assert not [row for row in rows if row["work_id"] == a]


@pytest.mark.parametrize("case", ["whole", "fragment", "paid_fragment"])
async def test_legacy_wakeup_cannot_lend_its_trigger_to_a_new_call(lab, monkeypatch, case):
    """Settle the paid batch first, then buy a new response on the same activation."""
    a = (await park(lab, scene._private, "timer"))["id"]
    b = (await park(lab, scene._private, "timer", "B", seconds=60))["id"]
    event = await scene._event_id(lab.db, "B")
    repo = WorkRepository(lab.db)
    chat = lab.harness.processor._chat
    assert await WorkWaitRepository(repo).deliver_due(time.time() + 61) == 1
    # The first business read persists the complete response before the
    # get_tasks barrier. A lone metadata lookup would be saved after dispatch.
    paid = [
        scene._call("read_chat", {"limit": 1}, "read"),
        scene._call("get_tasks", {"id": a}, "old-query"),
    ]
    if case == "paid_fragment":
        c = (await park(lab, scene._private, "timer", "C"))["id"]
        paid.append(task("resume", "old-fragment", id=c, event_id=event, text="已付给 C"))
    lab.script.append(batch(*paid))
    save = WorkJournal.save

    async def legacy_save(self, *args, **kwargs):
        # eeffc460 stored no foreground marker. Both selected operations
        # already existed and have the same declaration hashes in that build.
        kwargs["metadata"].pop("foreground_event_id", None)
        return await save(self, *args, **kwargs)

    async def interrupt(call, *args, **kwargs):
        assert call.id == "old-query"
        raise LLMUnavailableError("old timer response saved before query dispatch")

    with monkeypatch.context() as old:
        old.setattr(WorkJournal, "save", legacy_save)
        old.setattr(lab.runner, "_execute_control_call", interrupt)
        await original_scheduler(repo, lab.env, lab.harness, chat).drain_once()
    (saved,) = await scene._rows(lab.db, journal, journal.c.work_id == b)
    assert saved["phase"] == "response"
    prior = await ProtocolStore(lab.db).hydrate(json.loads(saved["payload_json"]))
    assert "foreground_event_id" not in prior["metadata"]
    assert [r["id"] for r in prior["pending"]] == [r.tool_calls[0].id for r in paid]
    lab.evidence["legacy_pending"] = prior["pending"]
    upgrade(chat, monkeypatch)
    await retry_due_now(lab.db)
    extra = {"text": "新的错误转交"} if case == "fragment" else {}
    lab.script.append(task("resume", "new-attempt", id=a, event_id=event, **extra))
    before = len(lab.provider.entered)
    await original_scheduler(repo, lab.env, lab.harness, chat).drain_once()
    roots, rows, reads = await facts(lab, lab.db, event)
    assert reads == [b]
    assert lab.provider.ownership[before] == b
    assert lab.results["old-query"]["id"] == a
    if case == "paid_fragment":
        (paid_input,) = [r for r in rows if r["work_id"] == c]
        assert lab.results["old-fragment"]["input_id"] == paid_input["id"]
        assert json.loads(paid_input["payload_json"])["text"] == "已付给 C"
    assert lab.results["new-attempt"].get("ok") is False
    assert roots[a]["state"] == "waiting_external"
    assert not [r for r in rows if r["work_id"] == a]


async def test_whole_group_handoff_excludes_quoted_voice(lab):
    target = (await park(lab, scene._group, "timer"))["id"]
    _asr(lab.harness.processor, source="reply")
    message = scene._group(lab.env, AMENDMENT, "quote")
    (audio,) = _voice(message).attachments
    lab.script.append(lambda _: handoff(target))
    await lab.handle(replace(message, reply_attachments=(replace(audio, source="reply"),)))
    event = await scene._event_id(lab.db, "quote")
    original = await lab.harness.ledger.get_event(event)
    assert VOICE_REQUIREMENT in original.audio_transcript
    assert original.evidence_content == AMENDMENT
    _, rows, _ = await facts(lab, lab.db, event)
    (entry,) = rows
    assert entry["work_id"] == target
    assert json.loads(entry["payload_json"])["text"] == original.evidence_content


@pytest.mark.parametrize("inbound", [scene._private, scene._group], ids=["private", "group"])
async def test_reset_excludes_old_target(lab, inbound):
    original = await park(lab, inbound, "timer")
    old = await scene._event_id(lab.db, "A")
    async with lab.db.immediate_session() as writer:
        generation = await bump_canonical_generation(
            writer, original["conversation_id"], event_id=old
        )
    assert generation == original["generation"] + 1
    lab.script.append(lambda _: handoff(original["id"]))
    await lab.handle(inbound(lab.env, AMENDMENT, "amend"))
    roots, rows, _ = await facts(lab, lab.db, await scene._event_id(lab.db, "amend"))
    lab.evidence["generation"] = generation
    assert lab.results["transfer"].get("ok") is False
    assert not rows and roots[original["id"]]["state"] == "cancelled"


@pytest.mark.parametrize("busy", [False, True], ids=["direct", "interjection"])
async def test_distinct_private_fragments_share_source(lab, busy):
    a = (await park(lab, scene._private, "timer"))["id"]
    b = (await park(lab, scene._private, "timer", "B"))["id"]

    def split(event):
        return batch(
            task("resume", "first", id=a, event_id=event, text="删 A 附录"),
            task("resume", "second", id=b, event_id=event, text="给 B 添标题"),
        )

    message = scene._private(lab.env, "删 A 附录，给 B 添标题", "split")
    if busy:
        async with busy_work(lab, scene._private, "C"):
            await lab.handle(message)
            lab.script.append(split(await scene._event_id(lab.db, "split")))
    else:
        lab.script.append(lambda _: split(current_work_control.get().source.trigger_event_id))
        await lab.handle(message)
    event = await scene._event_id(lab.db, "split")
    _, rows, _ = await facts(lab, lab.db, event)
    if busy:
        (host,) = [r for r in rows if r["work_id"] not in {a, b}]
        assert host["disposition"] == "transferred"
        rows.remove(host)
    assert len(rows) == 2
    assert {r["work_id"]: json.loads(r["payload_json"])["text"] for r in rows} == {
        a: "删 A 附录",
        b: "给 B 添标题",
    }
    assert {lab.results[key]["input_id"] for key in ("first", "second")} == {r["id"] for r in rows}


@pytest.mark.parametrize("query", [False, True], ids=["neutral", "current"])
async def test_partial_a_and_wake_b(lab, query):
    a = (await park(lab, scene._private, "timer"))["id"]
    b = (await park(lab, scene._private, "timer", "B"))["id"]
    if query:
        lab.script.append(scene._call("read_chat", {"limit": 1}, "read"))
    lab.script.append(lambda _: batch(handoff(a, text="删 A 的附录"), task("resume", "wake", id=b)))
    await lab.handle(scene._private(lab.env, "删 A 的附录，顺便唤醒 B。", "pair"))
    event = await scene._event_id(lab.db, "pair")
    roots, rows, _ = await facts(lab, lab.db, event)
    assert roots[a]["state"] == roots[b]["state"] == "queued"
    assert lab.results["wake"] == {"id": b, "status": "queued", "input_delivered": False}
    (entry,) = rows
    assert entry["work_id"] == a and json.loads(entry["payload_json"])["text"] == "删 A 的附录"
    assert lab.results["transfer"]["input_id"] == entry["id"]
    assert lab.results["transfer"]["event_id"] == event


@pytest.mark.parametrize(
    "case", ["member", "member_wake", "private", "group", "fragment", "old", "finish", "cancel"]
)
async def test_rejected_input(lab, case):
    origin = scene._private if case == "group" else scene._group
    inbound = scene._private if case == "private" else scene._group
    original = await park(lab, origin, case if case in {"finish", "cancel"} else "timer")
    target = original["id"]
    message = inbound(lab.env, AMENDMENT, "change")
    if case.startswith("member"):
        async with lab.db.immediate_session() as writer:
            other = await ensure_person(writer, "10002")
        message = replace(
            message, sender=SenderIdentity("10002", nickname="Other"), person_id=other
        )
    if case == "old":
        old = await scene._event_id(lab.db, "A")
        lab.script.append(task("resume", "transfer", id=target, event_id=old))
    elif case == "member_wake":
        lab.script.append(task("resume", "transfer", id=target))
    elif case == "fragment":
        lab.script.append(lambda _: handoff(target, text="只给 A"))
    else:
        lab.script.append(lambda _: handoff(target))
    await lab.handle(message)
    roots, _, _ = await facts(lab, lab.db, await scene._event_id(lab.db, "change"))
    result = lab.results["transfer"]
    assert "input_id" not in result and result.get("status") != "queued"
    assert roots[target]["state"] == original["state"]
    assert not await scene._rows(lab.db, inputs, inputs.c.work_id == target)


@pytest.mark.parametrize("other_owner", [False, True], ids=["same-member", "other-member"])
async def test_group_wake_then_clarify_a(lab, other_owner):
    a = (await park(lab, scene._group, "timer"))["id"]
    async with lab.db.immediate_session() as writer:
        other = await ensure_person(writer, "10002")

    def owner(env, text, key):
        message = scene._group(env, text, key)
        if other_owner:
            return replace(
                message, sender=SenderIdentity("10002", nickname="Other"), person_id=other
            )
        return message

    b = (await park(lab, owner, "timer", "B"))["id"]
    lab.script.extend(
        [
            task("resume", "wake", id=b),
            scene._call("send", {"text": "请单独发一下 A 的修改要求。"}, "clarify"),
        ]
    )
    await lab.handle(scene._group(lab.env, "删 A 的附录，顺便唤醒 B。", "mixed"))
    mixed = await scene._event_id(lab.db, "mixed")
    roots, rows, _ = await facts(lab, lab.db, mixed)
    assert not rows and roots[a]["state"] == "waiting_external"
    clarification = scene._tool_results(lab.provider.entered[-1])["clarify"]["event_id"]
    if other_owner:
        assert lab.results["wake"]["ok"] is False
        assert roots[b]["state"] == "waiting_external"
    else:
        assert lab.results["wake"]["input_delivered"] is False
        assert roots[b]["state"] == "queued"
    lab.evidence["before_clarification"] = {
        "event": mixed,
        "roots": lab.evidence["roots"],
        "question_event": clarification,
    }
    lab.script.append(lambda _: handoff(a))
    await lab.handle(scene._group(lab.env, "删 A 的附录", "single"))
    event = await scene._event_id(lab.db, "single")
    roots, rows, _ = await facts(lab, lab.db, event)
    (entry,) = rows
    assert entry["work_id"] == a and roots[a]["state"] == "queued"
    assert json.loads(entry["payload_json"])["text"] == "删 A 的附录"
    assert not await scene._rows(lab.db, inputs, inputs.c.work_id == b)


@pytest.mark.parametrize("moment", ["before", "after"])
async def test_cold_replay(lab, monkeypatch, moment):
    target = (await park(lab, scene._private, "timer"))["id"]
    lab.script.append(
        lambda _: batch(scene._call("read_chat", {"limit": 1}, "read"), handoff(target))
    )
    execute = lab.runner._execute_control_call

    async def interrupt(call, *args, **kwargs):
        if call.id == "transfer" and moment == "before":
            raise LLMUnavailableError("lost before handoff")
        result = await execute(call, *args, **kwargs)
        if call.id == "transfer":
            raise LLMUnavailableError("lost after handoff")
        return result

    monkeypatch.setattr(lab.runner, "_execute_control_call", interrupt)
    await lab.handle(scene._private(lab.env, AMENDMENT, "amend"))
    event = await scene._event_id(lab.db, "amend")
    _, rows, owners = await facts(lab, lab.db, event)
    (query_owner,) = owners
    (read_key,) = [key for key, value in lab.evidence["effects"].items() if value[0] == "read"]
    lab.evidence["before_restart"] = {
        "effects": lab.evidence["effects"],
        "inputs": lab.evidence["inputs"],
    }
    assert len(rows) == int(moment == "after")
    await lab.db.close()
    db = Database(lab.db.url)
    try:
        await retry_due_now(db)
        harness, router = _reopen(db, lab.settings, lab.provider, lab.env)
        await _drain(db, harness, router)
        await _drain(db, harness, router)
        roots, rows, owners = await facts(lab, db, event)
    finally:
        await db.close()
    assert owners == [query_owner] and query_owner != target
    assert lab.evidence["effects"][read_key] == ["read", query_owner, "accepted"]
    (entry,) = rows
    assert entry["work_id"] == target and entry["state"] == "consumed"
    assert roots[target]["state"] == "completed"
    assert AMENDMENT in json.loads(entry["payload_json"])["text"]


@pytest.mark.parametrize("restart", [False, True], ids=["live", "saved-response"])
@pytest.mark.parametrize("count", [1, 9], ids=["single", "across-batches"])
async def test_target_sees_unread_instruction_after_public_compaction(
    lab, monkeypatch, restart, count
):
    target = (await park(lab, scene._private, "timer"))["id"]
    expected = [f"第{i}项，{AMENDMENT}" for i in range(1, count + 1)]
    receipts = []
    for i, text in enumerate(expected, 1):
        if i == count:
            lab.script.append(scene._call("read_chat", {"limit": 1}, "read"))
        lab.script.append(lambda _: handoff(target))
        if i == count:
            lab.script.append(scene._call("send", {"text": "Other material. " * 1600}, "report"))
        await lab.handle(scene._private(lab.env, text, f"amend-{i}"))
        receipts.append(lab.results["transfer"])
    receipt = receipts[0]
    # Exercise a real public compact on wake. A lossy summary cannot stand in
    # for the original instruction the target has never read.
    settings = lab.settings.model_copy(update={"context_compact_trigger_tokens": 22500})
    provider = scene.ScriptedProvider(
        lambda req: "Earlier discussion." if oracle(req) == "public_compact" else "done"
    )
    if restart:

        async def interrupt(self):
            raise asyncio.CancelledError("lost before public compact publication")

        harness, _ = _reopen(lab.db, settings, provider, lab.env)
        with monkeypatch.context() as crash:
            crash.setattr(WorkSession, "finish_context_compaction", interrupt)
            scheduler = original_scheduler(
                WorkRepository(lab.db), lab.env, harness, harness.processor._chat
            )
            await scheduler.drain_once()
        (saved,) = await scene._rows(lab.db, journal, journal.c.work_id == target)
        record = await ProtocolStore(lab.db).hydrate(json.loads(saved["payload_json"]))
        compact = record["metadata"]["progress"]["context_compaction"]
        (pending,) = await scene._rows(lab.db, inputs, inputs.c.id == receipt["input_id"])
        lab.evidence["before_restart"] = {
            "phase": saved["phase"],
            "coverage": compact["public"]["coverage"],
            "summary": compact["response"],
            "input": pending["state"],
        }
        assert saved["phase"] == "response" and pending["state"] == "staged"
        assert compact["public"]["coverage"] >= receipt["event_id"]
        assert compact["response"] == "Earlier discussion."
        await lab.db.close()
    db = Database(lab.db.url) if restart else lab.db
    try:
        if restart:
            await retry_due_now(db)
        harness, router = _reopen(db, settings, provider, lab.env)
        await _drain(db, harness, router)
        roots, _, _ = await facts(lab, db, receipt["event_id"])
        rows = await scene._rows(db, inputs, inputs.c.work_id == target)
    finally:
        if restart:
            await db.close()
    requests = [
        {"kind": oracle(req), "seen": [text for text in expected if text in scene._plain(req)]}
        for owner, req in zip(provider.ownership, provider.entered, strict=True)
        if owner == target
    ]
    lab.evidence["target_requests"] = requests
    assert {row["id"]: row["state"] for row in rows} == {
        item["input_id"]: "consumed" for item in receipts
    }
    assert roots[target]["state"] == "completed"
    assert sum(r["kind"] == "public_compact" for r in requests) == 1
    main = [r["seen"] for r in requests if r["kind"] == "main"]
    assert expected[0] in main[0], requests
    assert set().union(*main) == set(expected), requests


@pytest.mark.parametrize("action", ["update", "finish"])
@pytest.mark.parametrize("selection", ["other", "current", "implicit"])
async def test_current_only_control_cannot_write_to_the_wrong_root(lab, action, selection):
    """A model named A after a lookup. Don't change or close the active B instead."""
    a = (await park(lab, scene._group, "timer"))["id"]
    lab.script.append(task("start", "start-b", goal="B"))
    args = {"goal": "revision"} if action == "update" else {"result": "final"}

    def decide(_):
        current = current_work_control.get().current["id"]
        if selection != "implicit":
            args["id"] = a if selection == "other" else current
        return task(action, "attempt", **args)

    lab.script.extend([decide, scene._call("wait", {"for": [{"seconds": 600}]}, "hold")])
    await lab.handle(scene._group(lab.env, "整理 B 的附件", "new-b"))
    roots, _, _ = await facts(lab, lab.db, await scene._event_id(lab.db, "new-b"))
    (b,) = [row for identity, row in roots.items() if identity != a]
    assert roots[a]["goal"] == "A" and roots[a]["state"] == "waiting_external"
    attempt = lab.results["attempt"]
    lab.evidence["attempt"] = attempt
    if selection == "other":
        assert attempt.get("ok") is False
        assert b["goal"] == "B" and b["state"] == "waiting_external"
    elif action == "update":
        assert b["goal"] == "revision" and b["state"] == "waiting_external"
    else:
        assert b["goal"] == "B" and b["state"] == "completed"
