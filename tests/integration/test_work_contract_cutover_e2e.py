"""I12/I13/I25/I29. Recover original execution facts across a contract change.

Failure matrix recorded before implementation:

Window                  Failure to expose
Dispatched Main         A changed declaration buys a lost answer without any
                        new input, or a new requirement replays private state.
Legacy mixed batch      A missing pre-admission effect is replayed, reported as
                        unsent, or steals a later operation's original key.
Direct send then start  Losing the result of an already delivered direct send
                        causes another delivery or hides an exact Social
                        receipt. A later Work cannot claim the direct send.
                        The tail keeps its own T1 both before and after upgrade.
Never dispatched        A distinct tail disappears, executes twice, or restarts
                        from a different owner, sequence or manifest.
Legacy resume           A missing text once made a handoff invalid. It must not
                        acquire a new meaning on upgrade, nor block a separate
                        valid wake in the same paid response.
Prepared T1             A compatible edit conflicts with the stored revision,
                        bypasses live authorization or changes arguments.
                        A documentation-only edit to the selected tool blocks
                        its execution, or a different plugin silently takes it.
T2/T3                   Unknown is replayed, a finished action loses its result,
                        or a refused operation is charged as another dispatch.
Paired before replay    A successfully paired result which no model has yet
                        seen disappears when the next deployment changes.
Legacy read alias       Original short or hashed keys fail on a new chain, a
                        bad signature aliases another read, or a read repeats.
Acknowledged handoff    A finished B forces A to yield a second time. A new
                        unacknowledged handoff is accidentally ignored.
Paid compact or pause   An existing response is discarded or repurchased,
                        incompatible opaque state is replayed, or an invalidated
                        source returns to the prompt. A contract change resets
                        the preparation time of an existing execution summary.
Root and worker         New material leaks into the old public prefix, a child
                        loses its private observations or a receipt is assigned
                        to its parent, and the shared budget is reset.

Use real SQLite and the existing processor, scheduler and journal fixtures.
External models, sending and search are local substitutes. Historical rows
unreachable from a new build are reconstructed with the original repository.
The artifact records observed identities as stable labels, never raw prompts.
"""

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_lost_response_work_material_e2e as lost
from tests.support.agent_backend import StubAgentBackend
from tests.support.work_compaction_capacity_helpers import _runtime
from tests.support.work_session import WorkSession, invoke_tool
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_work_journal_source_retry import _session
from tests.unit.test_work_owner_recovery import original_scheduler
from tests.unit.test_work_protocol_continuity import _control

from yuki.capabilities.invocation import direct_invocations
from yuki.domain.messages import (
    ChatMessage,
    ChatResponse,
    ChatTool,
    ProviderContinuation,
    ToolCall,
    ToolFunction,
)
from yuki.llm.base import LLMUnavailableError
from yuki.llm.fake import FakeLLMProvider
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_journal import JournalUnavailable
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, journal, work
from yuki.services import main_agent_contract as manifest
from yuki.services.main_agent_backend import MainAgentBackend
from yuki.services.turn_transcript import TurnTranscript

OUTPUT = Path("test-results/work-rewrite/contract-cutover.json")


@pytest.fixture(scope="module")
def evidence():
    records = {}
    yield records
    OUTPUT.parent.mkdir(exist_ok=True, parents=True)
    OUTPUT.write_text(json.dumps(records, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def upgrade(chat, monkeypatch):
    """Recompute the actual manifest revision, leaving the pending tool unchanged."""
    controls = manifest.work_control_tools

    def declarations():
        return tuple(
            replace(tool, description=tool.description + " Updated help.")
            if tool.name == "manage_task"
            else tool
            for tool in controls()
        )

    monkeypatch.setattr(manifest, "work_control_tools", declarations)
    runner = chat.runtime.runner
    runner.main_contract = manifest.MainAgentContract(chat, runner.main_contract.state)


@pytest.mark.parametrize("scenario", ["input", "no_input"])
async def test_changed_declaration_cannot_buy_a_lost_response(
    database, tmp_path, monkeypatch, scenario, evidence
):
    previous = []

    def scheduler(repository, env, harness, chat):
        if previous:
            upgrade(chat, monkeypatch)
        previous.append(chat.runtime.runner.main_contract)
        return original_scheduler(repository, env, harness, chat)

    monkeypatch.setattr(lost, "original_scheduler", scheduler)
    facts = await lost._run(database, tmp_path, scenario)
    assert previous[0].revision and previous[-1].revision != previous[0].revision
    recovered = facts["requests"][facts["recovered_from"] :]
    final = facts["final"]
    evidence[f"lost-{scenario}"] = {
        "recovered": [request["kind"] for request in recovered],
        "journal": final["journal_phase"],
        "failure": final["failure_code"],
    }
    assert facts["after_shutdown"]["journal_phase"] == "dispatched"
    assert final["model_requests"] == len(facts["requests"])
    if scenario == "no_input":
        assert not recovered
        assert final["failure_code"] == "work_response_not_persisted"
        assert final["journal_phase"] == "dispatched"
    else:
        (request,) = [r for r in recovered if r["kind"] == "main"]
        assert not request["continuation"] and not request["lost_reply_mentions"]
        assert request["late_input_mentions"] == 1
        assert facts["after_turn"]["dated_before_response"]
        assert request["task_material"] == facts["after_turn"]["task_material"]


@pytest.mark.parametrize(
    "stage", ["before_T1", "T1", "T2", "T3", "paired", "help", "incompatible", "rebound"]
)
async def test_recover_original_intent_after_manifest_edit(
    database, tmp_path, monkeypatch, stage, evidence
):
    call = ToolCall("original", ToolFunction("set_short_note", '{"slot":1,"text":"done"}'))
    script = iter([ChatResponse("", 0, tool_calls=(call,))])
    provider = scene.ScriptedProvider(lambda _: next(script, "finished"))
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    runner = chat.runtime.runner
    coordinator = runner._tool_coordinator
    execute = coordinator.execute_batch
    actual = MainAgentBackend.execute_call
    dispatched = []
    intents = []

    async def observe(self, invocation):
        dispatched.append(invocation.identity)
        return await actual(self, invocation)

    async def stop(steps, backend, runtime, **kwargs):
        if intents:
            return await execute(steps, backend, runtime, **kwargs)
        (intent,) = direct_invocations(
            steps, runtime, manifest_revision=kwargs["manifest_revision"]
        )
        intents.append(intent)
        key = intent.identity.operation_id
        control = runtime.work_control
        repo = control.repository
        owner = control.current["id"]
        if stage == "paired":
            return await execute(steps, backend, runtime, **kwargs)
        if stage == "T3":
            await execute(steps, backend, runtime, **kwargs)
        elif stage != "before_T1":
            assert await repo.prepare_effect(
                control.lease,
                owner,
                key,
                "tool",
                invocation=intent.durable_metadata(),
                outcome={"tool": call.function.name, "side_effecting": True},
            )
            if stage == "T2":
                assert await repo.admit_dispatch(control.lease, owner, key)
        raise LLMUnavailableError("fixture interruption before pairing")

    monkeypatch.setattr(MainAgentBackend, "execute_call", observe)
    monkeypatch.setattr(coordinator, "execute_batch", stop)
    if stage == "paired":
        save = WorkSession.save
        armed = True

        async def stop_after_pairing(self, phase, *args, **kwargs):
            nonlocal armed
            await save(self, phase, *args, **kwargs)
            if armed and phase == "paired":
                armed = False
                raise LLMUnavailableError("interrupted before next model request")

        monkeypatch.setattr(WorkSession, "save", stop_after_pairing)
    await harness.processor.handle(scene._private(env, "save a note", "once"), MemorySender())
    (intent,) = intents
    (saved,) = await scene._rows(database, journal)
    assert saved["phase"] == ("paired" if stage == "paired" else "response")
    upgrade(chat, monkeypatch)
    if stage == "incompatible":
        monkeypatch.setattr(
            manifest,
            "STATE_TOOL",
            replace(manifest.STATE_TOOL, parameters={"type": "object", "required": ["new_slot"]}),
        )
    elif stage == "help":
        monkeypatch.setattr(
            manifest,
            "STATE_TOOL",
            replace(manifest.STATE_TOOL, description=manifest.STATE_TOOL.description + " Updated."),
        )
    elif stage == "rebound":
        # Simulate a plugin-provided declaration replacing the same operation
        # without changing its visible schema. The manifest itself is real.
        monkeypatch.setattr(
            chat,
            "_plugin_tools",
            SimpleNamespace(
                definitions=lambda _: (),
                is_read_only=lambda _: False,
                contract_fingerprint=lambda name: (
                    "replacement" if name == "set_short_note" else None
                ),
            ),
        )
    await retry_due_now(database)
    await original_scheduler(WorkRepository(database), env, harness, chat).drain_once()
    assert runner.main_contract.revision != intent.context.manifest_revision
    (owner,) = await scene._rows(database, work)
    (budget,) = await scene._rows(database, budgets)
    stored = await scene._rows(database, effects)
    evidence[f"intent-{stage}"] = {
        "handler_calls": len(dispatched),
        "tools": budget["tools"],
        "models": budget["models"],
        "original_identity": all(identity == intent.identity for identity in dispatched),
        "receipts": [row["state"] for row in stored],
    }
    assert owner["model_requests"] == budget["models"] == len(provider.requests) == 2
    assert scene._plain(provider.entered[-1]).count("work_unobserved_tool_round") == 1
    if stage in {"incompatible", "rebound"}:
        assert not dispatched and budget["tools"] == 0
        assert "not_dispatched" in scene._plain(provider.entered[-1])
        return
    assert owner["tool_calls"] == budget["tools"] == 1
    assert dispatched == ([] if stage == "T2" else [intent.identity])
    (effect,) = stored
    assert effect["effect_key"] == intent.identity.operation_id
    assert effect["work_id"] == intent.identity.owner_execution_id == owner["id"]
    receipt = json.loads(effect["receipt_json"])
    assert receipt["invocation"]["manifest_revision"] == intent.context.manifest_revision
    assert receipt["invocation"]["dispatch_started"]
    if stage == "T2":
        assert "unknown" in scene._plain(provider.entered[-1])
    else:
        assert receipt["outcome"]["ok"]


@pytest.mark.parametrize(
    ("legacy", "fragment"),
    [(True, False), (True, True), (False, False)],
    ids=["old-invalid", "old-fragment", "new-valid"],
)
async def test_old_pending_resume_cannot_gain_an_input(
    database, tmp_path, monkeypatch, evidence, legacy, fragment
):
    """A paid read admitted this execution before either control was dispatched."""
    call = scene._call
    script = []

    def respond(_):
        if script:
            step = script.pop(0)
            return step() if callable(step) else step
        return "done"

    provider = scene.ScriptedProvider(respond)
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    handle = harness.processor.handle
    for goal in ("A", "B"):
        script.extend(
            [
                call("manage_task", {"action": "start", "goal": goal}, f"start-{goal}"),
                call("wait", {"for": [{"seconds": 600}]}, f"wait-{goal}"),
            ]
        )
        await handle(scene._private(env, f"Prepare {goal}", goal), MemorySender())
    targets = {r["goal"]: r["id"] for r in await scene._rows(database, work)}

    def old_response():
        event = current_work_control.get().source.trigger_event_id
        missing = {"action": "resume", "id": targets["A"], "event_id": event}
        if fragment:
            missing["text"] = "Change A"
        wake = {"action": "resume", "id": targets["B"]}
        return ChatResponse(
            "",
            0,
            tool_calls=(
                *call("read_chat", {"limit": 1}, "read").tool_calls,
                *call("manage_task", missing, "missing-text").tool_calls,
                *call("manage_task", wake, "wake").tool_calls,
            ),
        )

    def legacy_hashes(self, calls):
        # eeffc460 saved one hash per tool, ignoring help-only changes.
        names = {c.function.name for c in calls}
        return {
            tool.name: hashlib.sha256(
                repr((replace(tool, description=""), self.plugin_contracts.get(tool.name))).encode()
            ).hexdigest()
            for tool in self.definitions
            if tool.name in names
        }

    async def interrupt(call, *args, **kwargs):
        assert call.id == "missing-text"
        raise LLMUnavailableError("before either control dispatch")

    with monkeypatch.context() as old:
        if legacy:
            from yuki.runtime.work_journal import WorkJournal

            save = WorkJournal.save

            async def legacy_save(self, *args, **kwargs):
                kwargs["metadata"].pop("foreground_event_id", None)
                return await save(self, *args, **kwargs)

            old.setattr(WorkJournal, "save", legacy_save)
            old.setattr(WorkSession, "declaration_hashes", legacy_hashes)
        old.setattr(chat.runtime.runner, "_execute_control_call", interrupt)
        script.append(old_response)
        await handle(scene._private(env, "Change A, wake B", "amend"), MemorySender())
    (saved,) = await scene._rows(database, journal, journal.c.phase == "response")
    prior = await ProtocolStore(database).hydrate(json.loads(saved["payload_json"]))
    assert "manage_task" in prior["metadata"]["pending_manifest"]["declarations"]
    assert [item["id"] for item in prior["pending"]] == ["read", "missing-text", "wake"]
    upgrade(chat, monkeypatch)
    await retry_due_now(database)
    await original_scheduler(WorkRepository(database), env, harness, chat).drain_once()
    states = {r["goal"]: r["state"] for r in await scene._rows(database, work)}
    event = await scene._event_id(database, "amend")
    rows = await scene._rows(database, inputs, inputs.c.event_id == event)
    seen = scene._plain(provider.entered[-1])
    evidence[f"legacy-resume-{legacy}-{fragment}"] = {
        "A": states["A"],
        "B": states["B"],
        "inputs": len(rows),
        "not_dispatched": "not_dispatched" in seen,
    }
    assert states["B"] == "queued"
    if legacy and not fragment:
        assert states["A"] == "waiting_external"
        assert not rows
        assert "not_dispatched" in seen
    else:
        assert states["A"] == "queued"
        (entry,) = rows
        assert entry["work_id"] == targets["A"]
        if fragment:
            assert json.loads(entry["payload_json"])["text"] == "Change A"
        assert "not_dispatched" not in seen


@pytest.mark.parametrize("changed", [False, True])
async def test_direct_send_before_start_survives_interruption(
    database, tmp_path, monkeypatch, changed, evidence
):
    from yuki.social.db_models import SocialOperationModel

    calls = (
        ToolCall("sent", ToolFunction("send", '{"text":"direct-once"}')),
        ToolCall("start", ToolFunction("manage_task", '{"action":"start","goal":"keep note"}')),
        ToolCall("tail", ToolFunction("set_short_note", '{"slot":1,"text":"done"}')),
    )
    script = iter([ChatResponse("", 0, tool_calls=calls)])
    provider = scene.ScriptedProvider(lambda _: next(script, "finished"))
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    coordinator = chat.runtime.runner._tool_coordinator
    execute = coordinator.execute_batch
    attempted = []

    async def interrupt(steps, *args, **kwargs):
        if steps[0].id == "tail" and "tail" not in attempted:
            attempted.append("tail")
            raise LLMUnavailableError("interrupt after the direct send and admission")
        attempted.extend(step.id for step in steps)
        return await execute(steps, *args, **kwargs)

    monkeypatch.setattr(coordinator, "execute_batch", interrupt)
    await harness.processor.handle(scene._private(env, "send once", "once"), MemorySender())
    (saved,) = await scene._rows(database, journal)
    assert saved["phase"] == "response"
    direct = await scene._rows(database, SocialOperationModel.__table__)
    assert len(scene._private_sends(env)) == 1 and direct
    if changed:
        upgrade(chat, monkeypatch)
    await retry_due_now(database)
    await original_scheduler(WorkRepository(database), env, harness, chat).drain_once()
    text = scene._plain(provider.entered[-1])
    held = await scene._rows(database, effects)
    evidence[f"direct-{changed}"] = {
        "steps": attempted,
        "sent": len(scene._private_sends(env)),
        "receipt_visible": direct[0]["id"] in text,
    }
    assert attempted == ["sent", "tail", "tail"]
    assert len(scene._private_sends(env)) == 1
    assert direct[0]["id"] in text
    assert all(row["effect_key"] != direct[0]["tool_call_id"] for row in held)


@pytest.mark.parametrize("changed", [False, True])
async def test_legacy_pre_admission_gap_is_not_proof_of_non_dispatch(
    database, monkeypatch, changed, evidence
):
    control, session, _, _ = await _session(database)
    owner = control.current["id"]
    calls = (
        ToolCall("early", ToolFunction("web_search", '{"query":"already ran"}')),
        ToolCall("start", ToolFunction("manage_task", '{"action":"start","goal":"lookup"}')),
        ToolCall("tail", ToolFunction("web_search", '{"query":"remaining"}')),
    )
    session.transcript.append(ChatMessage("assistant", "", tool_calls=calls))
    # The retired admission path stored a successful start, with no T1 for
    # earlier direct calls. No Work result is available for the first search.
    (start,) = direct_invocations((calls[1],), SimpleNamespace(work_control=control))
    key = start.identity.operation_id
    assert await control.repository.prepare_effect(
        control.lease, owner, key, "tool", invocation=start.durable_metadata()
    )
    assert await control.repository.admit_dispatch(control.lease, owner, key, charge=False)
    await control.repository.record_effect(
        key, "accepted", {"result": json.dumps({"id": owner, "status": "running"})}
    )
    await session.save("response", calls)
    provider = FakeLLMProvider(lambda _: "finished")
    initial = (ChatMessage("user", "continue"),)
    runner, runtime = await _runtime(database, control, initial, provider)
    fixed = tuple(ChatTool(name, "fixture", {}) for name in ("web_search", "manage_task"))
    runtime = replace(runtime, fixed_tools=fixed)
    contract = "changed" if changed else session.contract
    monkeypatch.setattr(runner, "work_contract", lambda *_, **__: contract)
    sent = []

    async def external(invocation):
        sent.append(invocation.call.id)
        return '{"ok":true}'

    await runner.run(
        initial,
        runtime,
        StubAgentBackend(execute_call=external, finalize=lambda content, _: content),
    )
    (request,) = provider.requests
    text = scene._plain(request)
    evidence[f"historical-{changed}"] = {"called": sent, "unknown": "unknown" in text}
    assert "early" not in sent
    if changed:
        block = next(
            m.content for m in request.messages if "旧模型链未配对调用" in (m.content or "")
        )
        audit = json.loads(block.strip().split("\n", 1)[1])
        assert audit[0]["status"] == "unknown"
        assert audit[1]["status"] == "recorded"
        assert sent == ["tail"] or audit[2]["status"] == "not_dispatched"
    else:
        assert sent == ["tail"]
        assert "execution_outcome_unknown" in text


@pytest.mark.parametrize("hashed", [False, True])
@pytest.mark.parametrize("bad_signature", [False, True])
async def test_old_readonly_alias_uses_original_chain(database, hashed, bad_signature, evidence):
    control, session, _, _ = await _session(database)
    session.sequence = 3
    call = ToolCall("read" + ("x" * 256 if hashed else ""), ToolFunction("fixture", "{}"))
    session.transcript.append(ChatMessage("assistant", "", tool_calls=(call,)))
    external = AsyncMock(return_value='{"ok":true,"data":{"value":"original-result"}}')
    result = await invoke_tool(session, call, external, side_effecting=False)
    key = session.call_key(call.id)
    session.transcript.append_result(call.id, result)
    await session.save("paired")
    session.sequence += 1
    alias = ToolCall(
        "alias", ToolFunction("fixture", '{"changed":true}') if bad_signature else call.function
    )
    session.transcript.append(ChatMessage("assistant", "", tool_calls=(alias,)))
    session.pending_readonly_keys[alias.id] = key
    await session.save("response", (alias,))
    resumed = WorkSession(control, "other")
    fresh = TurnTranscript((ChatMessage("user", "fresh"),))
    if bad_signature:
        with pytest.raises(JournalUnavailable, match="work_readonly_reuse_corrupt"):
            await resumed.restore(fresh)
    else:
        transcript = await resumed.restore(fresh)
        assert key in repr(transcript.request())
        assert not resumed.pending
    external.assert_awaited_once()
    evidence[f"alias-{hashed}-{bad_signature}"] = {
        "handler_calls": external.await_count,
        "refused": bad_signature,
    }


@pytest.mark.parametrize("acknowledged", [False, True])
async def test_old_handoff_ack_survives_contract_change(database, tmp_path, acknowledged, evidence):
    control = await _control(database, tmp_path)
    repo, lease = control.repository, control.lease
    source = control.current["id"]
    target = await repo.accept(
        lease, source_key="second", source=control.source, goal="B", handoff_from=source
    )
    control.current = await repo.get(source)
    session = WorkSession(control, "original")
    control.session = session
    session.transcript = TurnTranscript((ChatMessage("user", "A"),))
    if acknowledged:
        control.handoff_work_id = target["id"]
    await session.save("paired")
    await repo.transition(lease, target["id"], target["revision"], "completed", reason="finished")
    resumed = WorkControl(
        repo,
        lease,
        control.source_key,
        control.source,
        control.validate,
        deployment=WorkDeployment(),
    )
    resumed.current = await repo.get(source)
    restored = WorkSession(resumed, "new")
    resumed.session = restored
    await restored.restore(TurnTranscript((ChatMessage("user", "A continues"),)))
    evidence[f"handoff-{acknowledged}"] = {"yield": resumed.handoff_work_id is not None}
    assert resumed.handoff_work_id == (None if acknowledged else target["id"])


async def test_paid_private_pause_cannot_be_resubmitted_on_another_contract(
    database, tmp_path, evidence
):
    control = await _control(database, tmp_path, worker=True)
    session = WorkSession(control, "old-provider")
    control.session = session
    await session.restore(TurnTranscript((ChatMessage("user", "private worker"),)))
    session.transcript.accept(
        ProviderContinuation("anthropic", "messages", {"id": "paid-private-pause"})
    )
    session.progress["provider_pause_replay"] = True
    await session.save("paired")
    fresh = TurnTranscript((ChatMessage("user", "fresh worker"),))
    replacement = WorkSession(control, "other-provider")
    with pytest.raises(JournalUnavailable, match="pause"):
        await replacement.restore(fresh)
    original = WorkSession(control, session.contract)
    restored = await original.restore(fresh)
    assert restored.request().continuation == session.transcript.request().continuation
    assert original.progress["provider_pause_replay"]
    evidence["private-pause"] = {"preserved_until_compatible": True}
