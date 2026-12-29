"""#911. Personal streams against committed Work, its original effects and deliveries.

Before changing the writers:
* The current Work or conversation can be absent from the reader's first snapshot.
  Admission, a step without a Work revision and termination must still converge.
  A private journal or budget must not wake unrelated devices or trigger authority reads.
* A caller and private owner can be different people. Merging after dispatch must
  notify both families, never reassign the paid operation or require a new lease.
  A repeated receipt or failed write must not wake anyone. A child consumes the root
  budget even if the active roots snapshot has no new revision. Checkpoint
  replacement can also set, retain or remove a move ID without a new revision.
  A child admission or handoff updates a different original actor's card too.
* Real local HTTP, diagnostic writes and many paid invocations may expose a
  broadcast missed by isolated calls. The original owner consumes the whole run,
  while fifteen other real subscribers must not even queue a single wake.
* Staging and consuming an already admitted input cannot change its disposition.
  Registering a wait updates its Work only. Binding and refusing a direct answer
  changes both the output step and the original message receipt.
* A late ACK, a request receipt and a new message may share a commit. A receipt for
  the source must not leak to a different recipient; the target sees its own event.
  No generic frame or even a queued wake for the unrelated reader. Recheck original
  Work, event and physical admission independently from the frames.
"""

import asyncio
import json
from collections import Counter
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from tests.conftest import MemorySender
from tests.integration import test_chatgpt_plan_e2e as plan
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_personal_notifications_e2e import capture
from tests.integration.test_shared_local_agent_e2e import (
    _conversation,
    _pair_desktop,
    _person,
    _work,
    merge_persons,
)
from tests.support.client_identity import client_identity_service
from tests.unit.test_client_views import decode

from yuki.capabilities.invocation import direct_invocations
from yuki.client_api.views import ClientViews
from yuki.client_api.works import ClientWorks
from yuki.execution_trace.recorder import TraceRecorder
from yuki.persistence.diagnostic_writer import DiagnosticWriter
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.social.db_models import SocialOperationModel


def evidence(case, **records):
    destination = Path("test-results/scoped-client-sync/work")
    destination.mkdir(parents=True, exist_ok=True)
    (destination / f"{case}.json").write_text(json.dumps(records, indent=2) + "\n")


async def readers(database, env, *, extra=0):
    identity = client_identity_service(database, env.router)
    case = SimpleNamespace(
        database=database,
        env=env,
        chat=identity,
        service=None,
        views=ClientViews(identity, ClientWorks(identity, {}, external_agents=None)),
    )
    case.people = {
        name: await _person(case, str(10001 + i), private=True)
        for i, name in enumerate(
            ("owner", "actor", "current", "idle", *(f"observer{i}" for i in range(extra)))
        )
    }
    assert case.people["owner"] == env.person
    case.tokens = {name: await _pair_desktop(case, p) for name, p in case.people.items()}
    case.readers = {name: await identity.authenticate(token) for name, token in case.tokens.items()}
    case.entry = await _conversation(case, "inbound-10001-private")
    return case


async def test_private_admission_then_send_and_finish(database, tmp_path):
    def answer(_):
        if len(provider.requests) == 1:
            return scene._call("set_short_note", {"slot": 1, "text": "first"}, "note")
        if len(provider.requests) == 2:
            return scene._call("send", {"text": "delivered once"}, "say")
        return "done"

    provider = scene.ScriptedProvider(answer, pauses=(2,))
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    case = await readers(database, env)
    async with capture(case) as admitted:
        task = asyncio.create_task(
            harness.processor.handle(scene._private(env, "go", "start"), MemorySender())
        )
        await provider.wait(2)
    async with capture(case) as finished:
        provider.release[2].set()
        result = await asyncio.wait_for(task, 10)
    assert result.reason == "chat"
    (root,) = await scene._rows(database, work)
    (budget,) = await scene._rows(database, budgets)
    (delivery,) = await scene._rows(database, deliveries)
    (receipt,) = await scene._rows(database, SocialOperationModel.__table__)
    original = json.loads(delivery["receipt_json"])
    assert delivery["work_id"] == root["id"] == budget["root_id"]
    assert root["state"] == "completed" and delivery["state"] == "accepted"
    assert original["operation_id"] == receipt["id"] == delivery["id"]
    assert receipt["original_event_id"] == original["event_id"] == receipt["event_id"]
    assert original["original_conversation_id"] == case.entry[0]
    assert len(scene._private_sends(env)) == 1
    assert (budget["models"], budget["tools"]) == (3, 2)
    evidence(
        "private",
        admitted=admitted,
        finished=finished,
        models=budget["models"],
        tools=budget["tools"],
        sends=len(scene._private_sends(env)),
        state=root["state"],
    )
    assert {"conversation", "work", "delivery"} <= set(admitted["owner"]["frames"])
    assert {"conversation", "sync", "delivery"} <= set(finished["owner"]["frames"])
    for batch in (admitted, finished):
        assert not any(batch[n]["wakes"] for n in ("actor", "current", "idle"))


async def test_both_work_readers_recover_a_late_tool_receipt_after_merge(database, tmp_path):
    env, _, _, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    case = await readers(database, env)
    async with _work(case, case.people["actor"], case.entry) as control:
        repository = control.repository
        identity = control.current["id"]
        call = scene.ToolCall("first", scene.ToolFunction("set_short_note", "{}"))
        invocation = direct_invocations(
            (call,), SimpleNamespace(work_control=control), manifest_revision="tools"
        )[0]
        key = invocation.identity.operation_id

        async def verify_active_step(batch):
            for name in ("owner", "actor"):
                snapshot = await case.views.sync(case.readers[name])
                assert batch[name]["works"] == snapshot["works"]
                assert "delivery" not in batch[name]["frames"]

        async with capture(case) as prepared:
            assert await repository.prepare_effect(
                control.lease, identity, key, "tool", invocation=invocation.durable_metadata()
            )
        await verify_active_step(prepared)
        async with capture(case) as dispatched:
            assert await repository.admit_dispatch(control.lease, identity, key)
        await verify_active_step(dispatched)
        async with capture(case) as recorded:
            await repository.record_effect(key, "unknown", {})
        await verify_active_step(recorded)
        async with capture(case) as budget_change:
            await repository.checkpoint(control.lease, identity, None, models=1)
        async with capture(case) as moved:
            await repository.checkpoint(control.lease, identity, {"move_id": "transfer"})
        async with capture(case) as retained:
            await repository.checkpoint(control.lease, identity, {"move_id": "transfer"})
        async with capture(case) as removed:
            await repository.checkpoint(control.lease, identity, {})
        async with capture(case) as ended:
            await repository.transition(
                control.lease, identity, control.current["revision"], "completed"
            )
    async with database.immediate_session() as writer:
        await merge_persons(writer, case.people["actor"], case.people["current"])
    case.readers = {
        name: await case.chat.authenticate(token) for name, token in case.tokens.items()
    }
    async with capture(case) as late:
        await repository.record_effect(key, "accepted", {})
    async with capture(case) as replay:
        await repository.record_effect(key, "accepted", {})
    (row,) = await scene._rows(database, effects)
    assert row["work_id"] == identity and row["state"] == "accepted"
    assert json.loads(row["receipt_json"])["invocation"]["owner_execution_id"] == identity
    (budget,) = await scene._rows(database, budgets)
    assert (budget["models"], budget["tools"]) == (1, 1)
    evidence(
        "late",
        prepared=prepared,
        dispatched=dispatched,
        recorded=recorded,
        budget=budget_change,
        moved=moved,
        retained=retained,
        removed=removed,
        ended=ended,
        late=late,
        replay=replay,
    )
    assert all(not replay[n]["wakes"] for n in case.readers)
    for name in ("owner", "actor"):
        assert "work-refresh" in budget_change[name]["frames"]
        assert "work" in moved[name]["frames"]
        assert "work-refresh" in retained[name]["frames"]
        assert "work" in removed[name]["frames"]
        assert "sync" in ended[name]["frames"]
    assert all("work-refresh" in late[n]["frames"] for n in ("owner", "actor", "current"))
    assert not late["idle"]["wakes"]
    for batch in (prepared, dispatched, recorded, budget_change, moved, retained, removed, ended):
        assert not batch["idle"]["wakes"] and not batch["current"]["wakes"]


async def test_different_private_target_sees_only_its_own_message(database, tmp_path):
    env, _, _, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    case = await readers(database, env)
    assert await env.router.cas_takeover_person(case.people["actor"]) == "taken"
    context = replace(
        env.context,
        conversation_id=case.entry[0],
        space_id=None,
        person_refs={"current_speaker": env.person},
    )
    async with capture(case) as sent:
        result = await env.service.execute(
            "send",
            {"target": {"person_id": case.people["actor"]}, "text": "different entry"},
            context,
        )
    (receipt,) = await scene._rows(database, SocialOperationModel.__table__)
    assert result["event_id"] == receipt["original_event_id"]
    assert receipt["original_conversation_id"] != receipt["source_conversation_id"] == case.entry[0]
    assert len(scene._private_sends(env)) == 1
    evidence("other_entry", sent=sent, sends=len(scene._private_sends(env)))
    assert "delivery" in sent["owner"]["frames"]
    assert "conversation" in sent["actor"]["frames"] and "delivery" not in sent["actor"]["frames"]
    assert not sent["idle"]["wakes"] and not sent["current"]["wakes"]


async def test_child_budget_changes_cards_outside_active_roots(database, tmp_path):
    env, _, _, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    case = await readers(database, env)
    async with _work(case, case.people["actor"], case.entry) as control:
        repo = control.repository
        source = control.source.model_copy(update={"actor_person_id": case.people["current"]})
        async with capture(case) as admitted:
            child = await repo.accept(
                control.lease,
                source_key="separate",
                source=source,
                goal="child",
                parent_work_id=control.current["id"],
            )
        async with capture(case) as charged:
            await repo.checkpoint(control.lease, child["id"], None, models=1)
        (budget,) = await scene._rows(database, budgets)
        assert budget["root_id"] == control.current["id"] and budget["models"] == 1
        async with capture(case) as handed:
            successor = await repo.accept(
                control.lease,
                source_key="follow-on",
                source=source,
                goal="continue",
                handoff_from=control.current["id"],
            )
        original = await repo.get(control.current["id"])
        assert json.loads(original["checkpoint_json"])["handoff_work_id"] == successor["id"]
        evidence("child", admitted=admitted, charged=charged, handed=handed)
        assert "delivery" not in admitted["owner"]["frames"]
        assert "delivery" in handed["owner"]["frames"]
        for batch in (admitted, handed):
            assert "work-refresh" in batch["actor"]["frames"]
            assert batch["current"]["wakes"] and batch["owner"]["wakes"]
            assert not batch["idle"]["wakes"]
        assert all(
            "work-refresh" in charged[name]["frames"] for name in ("owner", "actor", "current")
        )
        assert not charged["idle"]["wakes"]


async def test_eight_tools_with_sixteen_subscribers(database, tmp_path, monkeypatch):
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    case = await readers(database, env, extra=12)
    assert len({p.person_id for p in case.readers.values()}) == 16
    owner = case.readers.pop("owner")
    answers = [
        plan._answer(plan._call("set_short_note", {"slot": 1, "text": str(i)}, f"note{i}"))
        for i in range(8)
    ]
    answers.extend(
        (
            plan._answer(plan._call("send", {"text": "once"}, "say")),
            plan._answer(plan._message("done")),
        )
    )
    frames = Counter()

    async def observe(stream):
        async for data in stream:
            kind, payload = decode(data)
            frames[kind] += 1
            if kind == "sync" and payload.get("replacement") and not payload["works"]:
                return

    async with plan._openai(monkeypatch, *answers) as server:
        executor = plan._executor(
            database, await plan._signed_in(server, tmp_path), plan._plan(server)
        )
        writer = DiagnosticWriter()
        await writer.start()
        try:
            chat.runtime.runner._models = executor
            executor.traces = TraceRecorder(database, writer=writer)
            executor._invocations.writer = writer
            case.views = ClientViews(
                case.chat, ClientWorks(case.chat, {}, external_agents=None), executor.traces
            )
            async with capture(case) as idle, aclosing(case.views.stream(owner)) as stream:
                assert decode(await anext(stream))[0] == "sync"
                async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
                    tasks.create_task(observe(stream))
                    result = await harness.processor.handle(
                        scene._private(env, "request", "start"), MemorySender()
                    )
                    await writer.drain()
        finally:
            await writer.close()
            await executor.close()
    (root,) = await scene._rows(database, work)
    (budget,) = await scene._rows(database, budgets)
    (delivery,) = await scene._rows(database, deliveries)
    assert root["id"] == delivery["work_id"] == budget["root_id"]
    assert result.reason == "chat" and root["state"] == "completed"
    assert delivery["state"] == "accepted" and len(scene._private_sends(env)) == 1
    assert (budget["models"], budget["tools"]) == (10, 9)
    evidence(
        "storm",
        frames=frames,
        observers=idle,
        models=budget["models"],
        tools=budget["tools"],
        delivery=delivery["state"],
        sends=len(scene._private_sends(env)),
    )
    assert frames["conversation"] and frames["work"] and frames["sync"] and frames["receipts"]
    assert all(not idle[name]["wakes"] for name in case.readers)
    assert not database.commit_hints.subscribers


async def test_wait_and_direct_answer_preserve_the_original_receipt(database, tmp_path):
    env, _, _, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    case = await readers(database, env)
    async with _work(case, env.person, case.entry) as control:
        repo, identity = control.repository, control.current["id"]
        async with capture(case) as registered:
            await WorkWaitRepository(repo).register(
                control.lease,
                work_id=identity,
                source=control.source,
                call_key="question",
                mode="any",
                conditions=[{"kind": "conversation"}],
                deadline_at=None,
            )
        conversation, event_id = case.entry
        async with capture(case) as admitted:
            mail = await repo.enqueue(
                conversation,
                1,
                "aside",
                kind="message",
                event_id=event_id,
                work_id=identity,
                foreground=True,
            )
        async with capture(case) as staged:
            await repo.stage(control.lease, [mail], "round")
            await repo.consume(control.lease, "round")
        reply = {"reply_to": event_id, "text": "reply"}
        call = scene.ToolCall("aside", scene.ToolFunction("send", json.dumps(reply)))
        invocation = direct_invocations(
            (call,), SimpleNamespace(work_control=control), manifest_revision="tools"
        )[0]
        key = invocation.identity.operation_id
        await repo.prepare_effect(
            control.lease, identity, key, "tool", invocation=invocation.durable_metadata()
        )
        async with capture(case) as sending:
            assert await repo.admit_dispatch(
                control.lease, identity, key, answer=reply, presented=(event_id,)
            )
        (bound,) = await scene._rows(database, inputs)
        async with capture(case) as refused:
            await repo.record_effect(key, "failed", {"outcome": {"status": "failed"}})
        (reopened,) = await scene._rows(database, inputs)
    assert bound["id"] == reopened["id"] == mail
    assert bound["disposition"] == "sending" and reopened["disposition"] == "open"
    assert bound["effect_key"] == reopened["effect_key"] == key
    evidence(
        "foreground",
        registered=registered,
        admitted=admitted,
        staged=staged,
        sending=sending,
        refused=refused,
        dispositions=[bound["disposition"], reopened["disposition"]],
    )
    assert "work-refresh" in registered["owner"]["frames"]
    assert all(not staged[n]["wakes"] for n in case.readers)
    for batch in (admitted, sending, refused):
        assert "delivery" in batch["owner"]["frames"]
    for batch in (registered, admitted, sending, refused):
        assert not any(batch[n]["wakes"] for n in ("actor", "current", "idle"))
