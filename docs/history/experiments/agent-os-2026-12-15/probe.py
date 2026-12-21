"""Offline Work re-entry. See plan.md for the predeclared failures and limits.

Run only through replay.py, which copies this file into tests/integration and deletes the copy.
"""

import hashlib
import json
import time
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_execution_continuity_e2e import _group, _private
from tests.integration.test_model_invocation_request_kind_e2e import Wire, tool
from tests.integration.test_work_foreground_e2e import _drain, _outbound, _reopen
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.database import Database
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

OLD, NEW, OTHER = "A_CHECK_CONFLICT", "A_PATCHES_COMPATIBLE", "B_DIFFERENT_BRANCH"
PROTOCOLS = ("responses", "deepseek", "anthropic", "gemini", "chat")
CASES = ("reject", "replace", "omit", "none")


def start(name):
    return tool("manage_task", {"action": "start", "goal": name}, f"begin-{name}")


def pause(call, seconds, marker=None, *, reject=False):
    wait = tool("wait", {"for": [{"seconds": seconds}]}, call)
    if not marker:
        return wait
    refs = ["child:missing"] if reject else ["goal"]
    args = {"action": "update", "note": {"next_steps": [{"text": marker, "refs": refs}]}}
    put = tool("manage_task", args, "write-" + call)
    return ChatResponse("", 0, tool_calls=put.tool_calls + wait.tool_calls)


async def snapshot(database):
    async with database.read_session() as session:
        jobs = {r["goal"]: dict(r) for r in (await session.execute(select(work))).mappings()}
        ledger = {
            r["effect_key"]: dict(r) for r in (await session.execute(select(effects))).mappings()
        }
    return jobs, ledger


def blocks(item, kind):
    return [
        json.loads(m.content)
        for m in item["request"].messages
        if (m.content or "").lstrip().startswith('{"kind": "' + kind + '"')
    ]


@pytest.mark.parametrize("scope", ["group", "private"])
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.asyncio
async def test_reentry(database, tmp_path, scope, case, protocol):
    first = OLD if case != "none" else None
    update = NEW if case in {"replace", "reject"} else None
    expected = NEW if case == "replace" else first
    script = {
        "A": [start("A"), pause("a1", 300, first)],
        "B": [start("B"), pause("b1", 1800, OTHER)],
        "chat": [ChatResponse("NO_REPLY", 0)],
        "A1": [pause("a2", 7200, update, reject=case == "reject")],
        "B1": [ChatResponse("NO_REPLY", 0)],
        "A2": [ChatResponse("NO_REPLY", 0)],
    }
    phases = []

    def respond(_):
        phases.append(phase)
        if script[phase]:
            return script[phase].pop(0)
        return ChatResponse("NO_REPLY", 0)

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    repo = WorkRepository(database)
    waiter = WorkWaitRepository(repo)
    incoming = _private if scope == "private" else _group
    frames = {}
    deliveries = []
    async with Wire(database, provider, protocol) as wire:
        chat.runtime.runner._models = wire.executor
        try:
            for phase, text in [
                ("A", "Check project A."),
                ("B", "Separately check project B."),
                ("chat", "Nice weather."),
            ]:
                await harness.processor.handle(
                    incoming(env, text, "event-" + phase), MemorySender()
                )
                frames[phase] = await snapshot(database)
            for phase, offset in [("A1", 600), ("B1", 2100), ("A2", 7500)]:
                now = time.time() + offset
                deliveries.append(
                    [await waiter.deliver_due(now=now), await waiter.deliver_due(now=now)]
                )
                await original_scheduler(repo, env, harness, chat).drain_once()
                frames[phase] = await snapshot(database)
        finally:
            await wire.writer.close()

    assert not any(script.values()), (phases, {k: len(v) for k, v in script.items()})
    assert deliveries == [[1, 0]] * 3
    assert set(frames["A"][0]) == {"A"}
    jobs = frames["chat"][0]
    assert set(jobs) == {"A", "B"}
    assert len({j["conversation_id"] for j in jobs.values()}) == 1
    triggers = [json.loads(j["source_json"])["trigger_event_id"] for j in jobs.values()]
    assert all(isinstance(i, int) and i > 0 for i in triggers) and len(set(triggers)) == 2
    prior = {}
    counts = {}
    for rows, ledger in frames.values():
        for key, original in prior.items():
            assert ledger[key]["work_id"] == original["work_id"]
            assert ledger[key]["receipt_json"] == original["receipt_json"]
        prior = ledger
        for name, row in rows.items():
            assert row["id"] == jobs[name]["id"]
            assert row["source_json"] == jobs[name]["source_json"]
            assert row["model_requests"] >= counts.get(name, 0)
            counts[name] = row["model_requests"]
    assert all(row["state"] == "completed" for row in frames["A2"][0].values())
    assert all(row["state"] == "waiting_external" for row in jobs.values())
    tools = wire.sent[0]["request"].tools
    for stage, item in zip(phases, wire.sent, strict=True):
        assert item["request"].tools == tools
        body = json.dumps(item["body"])
        if stage in ("B", "B1", "chat"):
            assert OLD not in body and NEW not in body
        if stage not in ("B", "B1"):
            assert OTHER not in body

    results = []
    delivered = set()
    for wake, before, mark, revision in [
        ("A1", "chat", first, int(bool(first))),
        ("B1", "A1", OTHER, 1),
        ("A2", "B1", expected, int(bool(first)) + int(case == "replace")),
    ]:
        job = frames[before][0][wake[0]]
        saved = json.loads(job["checkpoint_json"]).get("context_note")
        assert (saved or {}).get("revision", 0) == revision
        item = wire.sent[phases.index(wake)]
        (material,) = blocks(item, "work_current_material")
        assert material["work_id"] == job["id"]
        restored = material["context_note"]
        assert restored == (saved or {}).get("payload")
        assert [r["text"] for r in (restored or {}).get("next_steps", [])] == (
            [mark] if mark else []
        )
        (unseen,) = blocks(item, "work_unobserved_tool_round")
        calls, echoes = [], []
        for c in unseen["calls"]:
            key = c["effect_key"]
            assert key not in delivered
            delivered.add(key)
            effect = frames[before][1][key]
            assert effect["work_id"] == job["id"]
            receipt = json.loads(effect["receipt_json"])
            assert receipt["invocation"]["tool_id"] == c["tool"]
            outcome = receipt["outcome"]
            rejected = wake == "A2" and case == "reject" and c["tool"] == "manage_task"
            assert outcome["ok"] == (not rejected)
            if rejected:
                assert outcome["error_code"] == "work_context_note_invalid_reference"
                assert outcome["error_code"] in str(c["result"])
            calls.append([c["tool"], outcome["ok"]])
            echoes.append(echo(c, effect))
        assert sum(t == "wait" and ok for t, ok in calls) == 1
        # An echo is optional; when present it is the original call of that key, not a new note.
        has_proposal = any(NEW in e["note_steps"] for e in echoes)
        assert not has_proposal or (wake == "A2" and update is not None)
        results.append(
            {
                "wake": wake,
                "revision": revision,
                "accepted": mark,
                "receipts": calls,
                "unobserved_echo": echoes,
                "new_in_unobserved_arguments": has_proposal,
            }
        )
    invocations = [json.loads(e["receipt_json"]) for e in prior.values()]
    assert sum("invocation" in r for r in invocations) == len(delivered) + 2
    assert counts == {name: sum(p.startswith(name) for p in phases) for name in jobs}
    result = dict(
        protocol=protocol,
        scope=scope,
        case=case,
        wakes=results,
        models=counts,
        chat_requests=phases.count("chat"),
        delivered_effect_keys=len(delivered),
        deliveries=deliveries,
        tool_count=len(tools),
        terminal=True,
    )
    save_result(f"{scope}-{case}-{protocol}", result)


def save_result(name, result):
    dest = Path("test-results/os-p0/cases")
    dest.mkdir(exist_ok=True, parents=True)
    (dest / f"{name}.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")


# Same-batch failure, cold reopen and simulated send. Failure list: plan.md, appended section.
NAIVE_AT = "2026-12-15T12:00:00"
DONE = "A_DONE_SYNTHETIC"
RESTART_PROTOCOLS = ("responses", "chat", "anthropic", "gemini", "deepseek")


def batch(*responses):
    return ChatResponse("", 0, tool_calls=tuple(c for r in responses for c in r.tool_calls))


def note(marker, call, *, reject=False):
    refs = ["child:missing"] if reject else ["goal"]
    args = {"action": "update", "note": {"next_steps": [{"text": marker, "refs": refs}]}}
    return tool("manage_task", args, "write-" + call)


def echo(call, effect):
    """Actual shape of unobserved arguments, checked against that key's original receipt digest."""
    raw = call["arguments"]
    parsed = json.loads(raw) if isinstance(raw, str) else raw
    canonical = json.dumps(
        parsed, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    digest = json.loads(effect["receipt_json"])["invocation"]["arguments_digest"]
    original = hashlib.sha256(canonical.encode()).hexdigest() == digest
    assert original, call["effect_key"]
    note = parsed.get("note") if isinstance(parsed, dict) else None
    return {
        "tool": call["tool"],
        "arguments_type": type(raw).__name__,
        "matches_original_digest": original,
        "note_steps": steps(note) if isinstance(note, dict) else [],
    }


def receipt(row):
    stored = json.loads(row["receipt_json"])
    outcome = stored.get("outcome", {})
    tool_id = stored.get("invocation", {}).get("tool_id")
    return [tool_id, outcome.get("ok"), outcome.get("error_code")]


async def frame(database):
    jobs, ledger = await snapshot(database)
    async with database.read_session() as session:
        budget = [dict(r) for r in (await session.execute(select(budgets))).mappings()]
        subscriptions = [dict(r) for r in (await session.execute(select(waits))).mappings()]
    return {"jobs": jobs, "ledger": ledger, "budgets": budget, "waits": subscriptions}


def bind(harness, service, tmp_path, wire):
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = service
    service.runtime_config = chat._runtime_config
    chat.runtime.runner._models = wire.executor
    return chat


async def deliver(database, now):
    waiter = WorkWaitRepository(WorkRepository(database))
    return [await waiter.deliver_due(now=now), await waiter.deliver_due(now=now)]


def note_of(stage):
    return json.loads(stage["jobs"]["A"]["checkpoint_json"]).get("context_note") or {}


def steps(payload):
    return [r["text"] for r in (payload or {}).get("next_steps", [])]


@pytest.mark.parametrize("protocol", RESTART_PROTOCOLS)
@pytest.mark.parametrize("ending", ["send", "silent"])
@pytest.mark.parametrize("case", ["wait_fail", "reject"])
@pytest.mark.parametrize("scope", ["group", "private"])
@pytest.mark.asyncio
async def test_restart(database, tmp_path, scope, case, ending, protocol):
    rejected = case == "reject"
    later = tool("wait", {"for": [{"seconds": 1800}]}, "a2")
    if rejected:
        a1 = [batch(note(NEW, "a2", reject=True), later)]
    else:
        naive = tool("wait", {"for": [{"at": NAIVE_AT}]}, "a2")
        a1 = [batch(note(NEW, "a2"), naive), tool("wait", {"for": [{"seconds": 1800}]}, "a3")]
    finish = tool("manage_task", {"action": "finish"}, "finish")
    a2 = (
        [batch(tool("send", {"text": DONE}, "done"), finish)]
        if ending == "send"
        else [ChatResponse("NO_REPLY", 0)]
    )
    script = {"A": [start("A"), pause("a1", 300, OLD)], "A1": a1, "A2": a2, "late": []}
    scripted = {}
    phases = []
    phase = "A"

    def respond(_):
        phases.append(phase)
        response = script[phase].pop(0) if script[phase] else ChatResponse("NO_REPLY", 0)
        names = [c.function.name for c in response.tool_calls] or ["final_text"]
        scripted.setdefault(phase, []).append(names)
        return response

    env = await social_env(database, tmp_path)
    assert await env.router.cas_takeover_person(env.person) == "taken"
    provider = FakeLLMProvider(respond)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    incoming = _private if scope == "private" else _group
    frames, deliveries, sent, gateway = {}, [], [], {}
    start_time = time.time()

    harness = build_harness(database, settings, provider)
    async with Wire(database, provider, protocol) as wire:
        chat = bind(harness, env.service, tmp_path, wire)
        await harness.processor.handle(incoming(env, "Check project A.", "event-A"), MemorySender())
        frames["A"] = await frame(database)
        phase = "A1"
        deliveries.append(await deliver(database, start_time + 600))
        registered = [time.time()]
        await original_scheduler(WorkRepository(database), env, harness, chat).drain_once()
        registered.append(time.time())
        frames["A1"] = await frame(database)
    sent += wire.sent
    await database.close()

    for stage in ("reopen", "reopen2"):
        db = Database(database.url)
        try:
            harness, router = _reopen(db, settings, provider, env)
            async with Wire(db, provider, protocol) as wire:
                bind(harness, harness.processor._chat._tools.social_service, tmp_path, wire)
                frames[stage] = await frame(db)
                if stage == "reopen":
                    phase = "A2"
                    deliveries.append(await deliver(db, start_time + 7500))
                    await _drain(db, harness, router)
                    frames["A2"] = await frame(db)
                    gateway["after_A2"] = _outbound(env)
                    phase = "late"
                    await _drain(db, harness, router)
                    deliveries.append(await deliver(db, start_time + 10**5))
                    await _drain(db, harness, router)
                    frames["rescan"] = await frame(db)
                else:
                    await _drain(db, harness, router)
                    deliveries.append(await deliver(db, start_time + 10**6))
                    await _drain(db, harness, router)
                    frames["after_reopen2"] = await frame(db)
            sent += wire.sent
        finally:
            await db.close()
    gateway["final"] = _outbound(env)
    order = ["A", "A1", "reopen", "A2", "rescan", "reopen2", "after_reopen2"]
    frames = {name: frames[name] for name in order}

    # Script: every scripted response consumed, nothing bought after A2, no extra wire requests.
    assert not any(script.values()), {k: len(v) for k, v in script.items()}
    assert phases == ["A", "A"] + ["A1"] * (1 if rejected else 2) + ["A2"]
    assert len(sent) == len(phases)
    tools = sent[0]["request"].tools
    assert all(item["request"].tools == tools for item in sent)
    assert deliveries == [[1, 0], [1, 0], [0, 0], [0, 0]]

    # One Work keeps its identity, source, receipts and monotone counters across both reopens.
    (work_id,) = {stage["jobs"]["A"]["id"] for stage in frames.values()}
    assert all(set(stage["jobs"]) == {"A"} for stage in frames.values())
    assert len({stage["jobs"]["A"]["source_json"] for stage in frames.values()}) == 1
    prior, models, usage = {}, [], []
    for stage in frames.values():
        for key, row in prior.items():
            now = stage["ledger"][key]
            assert (now["work_id"], now["receipt_json"]) == (row["work_id"], row["receipt_json"])
        prior = stage["ledger"]
        models.append(stage["jobs"]["A"]["model_requests"])
        usage.append([[b["models"], b["tools"]] for b in stage["budgets"]])
    assert models == sorted(models) and models[-1] == len(phases)
    assert usage == sorted(usage)
    unchanged = [("reopen", "A1"), ("rescan", "A2"), ("reopen2", "A2"), ("after_reopen2", "A2")]
    for same, base in unchanged:
        assert frames[same] == frames[base], (same, base)

    # Notes: A stays when v2 is refused; v2 replaces A whole when only the wait failed.
    assert (note_of(frames["A"])["revision"], steps(note_of(frames["A"])["payload"])) == (1, [OLD])
    accepted = (1, [OLD]) if rejected else (2, [NEW])
    for name in order[1:]:
        saved = note_of(frames[name])
        assert (saved["revision"], steps(saved["payload"])) == accepted, name

    # Actual receipts of A1, independent per call, and the active wait is the legal one.
    new_keys = frames["A1"]["ledger"].keys() - frames["A"]["ledger"].keys()
    a1_receipts = sorted(receipt(frames["A1"]["ledger"][k]) for k in new_keys)
    assert a1_receipts == (
        [["manage_task", False, "work_context_note_invalid_reference"], ["wait", True, None]]
        if rejected
        else [
            ["manage_task", True, None],
            ["wait", False, "wait_time_requires_timezone"],
            ["wait", True, None],
        ]
    )
    (active,) = [w for w in frames["A1"]["waits"] if w["status"] == "active"]
    assert active["work_id"] == work_id and len(frames["A1"]["waits"]) == 2
    assert NAIVE_AT not in json.dumps(frames["A1"]["waits"])
    (due,) = [c["due"] for c in json.loads(active["conditions_json"]) if c["kind"] == "time_due"]
    # Registration happened inside the A1 drain, so its clock lies between these two readings.
    assert registered[0] + 1800 <= due <= registered[1] + 1800

    # A2 sees the accepted note in its material; refused arguments only as unobserved calls.
    item = sent[phases.index("A2")]
    body = json.dumps(item["body"], ensure_ascii=False)
    (material,) = blocks(item, "work_current_material")
    assert material["work_id"] == work_id
    assert steps(material["context_note"]) == accepted[1]
    (unseen,) = blocks(item, "work_unobserved_tool_round")
    unobserved = []
    for call in unseen["calls"]:
        assert call["effect_key"] in new_keys
        effect = frames["A1"]["ledger"][call["effect_key"]]
        tool_id, ok, code = receipt(effect)
        assert tool_id == call["tool"]
        if code:
            assert code in str(call["result"])
        shown = echo(call, effect)
        # Recorded, not required: a refused value may be echoed only on its own failed key.
        if NEW in shown["note_steps"]:
            assert rejected and not ok
        unobserved.append({**shown, "ok": ok, "error_code": code})

    # Simulated send: one receipt, one gateway call, none after rescans; silent sends nothing.
    final = frames["after_reopen2"]
    sends = [[*receipt(r), r["work_id"] == work_id] for r in final["ledger"].values()]
    sends = [s for s in sends if s[0] == "send"]
    count = int(ending == "send")
    assert sends == [["send", True, None, True]] * count
    assert gateway == {"after_A2": count, "final": count}
    assert final["jobs"]["A"]["state"] == "completed"
    assert final["jobs"]["A"]["sent_messages"] == count

    save_result(
        f"restart-{scope}-{case}-{ending}-{protocol}",
        {
            "protocol": protocol,
            "scope": scope,
            "case": case,
            "ending": ending,
            "scripted_responses": scripted,
            "receipts_A1": a1_receipts,
            "receipts_final": sorted(receipt(r) for r in final["ledger"].values()),
            "gateway_send_calls": gateway,
            "note": {
                name: [note_of(f)["revision"], steps(note_of(f)["payload"])]
                for name, f in frames.items()
            },
            "waits": {name: sorted(w["status"] for w in f["waits"]) for name, f in frames.items()},
            "states": {name: f["jobs"]["A"]["state"] for name, f in frames.items()},
            "model_requests": dict(zip(order, models, strict=True)),
            "budget_models_tools": dict(zip(order, usage, strict=True)),
            "deliveries": deliveries,
            "paid_wire_requests": len(sent),
            "a2_request": {
                "material_next_steps": steps(material["context_note"]),
                "unobserved_calls": unobserved,
                "refused_value_echoed": any(NEW in c["note_steps"] for c in unobserved),
                "old_in_body": OLD in body,
                "new_in_body": NEW in body,
            },
            "tool_count": len(tools),
        },
    )
