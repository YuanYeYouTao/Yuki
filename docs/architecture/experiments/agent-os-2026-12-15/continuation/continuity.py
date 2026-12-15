"""S2 terminal follow-up and S3 private/group isolation, offline.

Failure cases are predeclared in plan.md (same directory). Real processor,
Main, Host admission, Work, scheduler and SQLite receipts; scripted model,
in-memory search and fake gateway. Each test writes stable facts (booleans,
counts, states, error codes; no IDs, times or text) before asserting.
"""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.conftest import MemorySender, build_harness
from tests.integration import test_execution_continuity_e2e as scene
from tests.support.canonical_identity import ensure_person
from tests.support.memory_identity import transfer_account
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, journal, work
from yuki.runtime.work_source import parse_work_source
from yuki.runtime.work_wait_schema import waits
from yuki.web.models import WebMode, WebSearchResponse, WebSearchSource

OUT = Path("test-results/os-continuation/facts")
NOTE_A = "S2-NOTE-A"
PRIVATE_NOTE, PRIVATE_RESULT = "S3-PRIVATE-NOTE", "S3-PRIVATE-RESULT"
GROUP_NOTE, GROUP_RESULT = "S3-GROUP-NOTE", "S3-GROUP-RESULT"
BAD_REF = "work_context_note_invalid_reference"


def calls(*items):
    return ChatResponse(
        "",
        0,
        tool_calls=tuple(ToolCall(i, ToolFunction(n, json.dumps(a))) for n, a, i in items),
    )


def note(text, *refs):
    return {"action": "update", "note": {"facts": [{"text": text, "refs": list(refs)}]}}


class Script:
    """Per-phase scripted responses; a callable step sees the live Work control."""

    def __init__(self):
        self.phase = None
        self.steps = {}

    def __call__(self, request):
        queue = self.steps.get(self.phase) or []
        if not queue:
            return "NO_REPLY"
        step = queue.pop(0)
        return step(request, current_work_control.get()) if callable(step) else step


async def build(database, tmp_path):
    script = Script()
    provider = scene.ScriptedProvider(script)
    env, harness, chat, settings = await scene._private_scene(
        database, tmp_path, provider, web_mode=WebMode.TAVILY
    )
    s = SimpleNamespace(
        script=script,
        provider=provider,
        env=env,
        harness=harness,
        chat=chat,
        settings=settings,
        searches=[],
        marks={},
        effect={},
    )

    async def search(request):
        control = current_work_control.get()
        owner = control.current["id"] if control is not None and control.current else None
        # The executing batch's own operation key, as the effect ledger stores it.
        s.effect[script.phase] = control.session.call_key(script.phase.lower() + "-search")
        s.searches.append((request.query, owner))
        text = f"{s.marks.get(script.phase, 'RESULT')}-{request.query}"
        source = WebSearchSource(
            request.query, "fixture", "https://example.com/r", "example.com", "", text
        )
        return WebSearchResponse(request.query, (source,), None, 0)

    chat._tools._web_provider = SimpleNamespace(search=search)
    return s


async def turn(s, phase, inbound, steps):
    s.script.phase = phase
    s.script.steps[phase] = list(steps)
    start = len(s.provider.entered)
    await s.harness.processor.handle(inbound, MemorySender())
    return s.provider.entered[start:], len(s.script.steps[phase])


async def owned(database, identity):
    """Every fact a Work owns; equality means nothing about it moved."""
    facts = {}
    for name, column in (
        ("work", work.c.id),
        ("effects", effects.c.work_id),
        ("budget", budgets.c.root_id),
        ("journal", journal.c.work_id),
        ("inputs", inputs.c.work_id),
        ("waits", waits.c.work_id),
    ):
        rows = await scene._rows(database, column.table, column == identity)
        facts[name] = sorted(json.dumps(r, sort_keys=True, default=str) for r in rows)
    return facts


def results(provider):
    merged = {}
    for request in provider.entered:
        merged.update(scene._tool_results(request))
    return merged


def context(request):
    try:
        return scene._runtime_context(request)
    except ValueError:
        return {}


def body(request):
    tails = [
        [c.function.arguments for c in (getattr(m, "tool_calls", None) or ())]
        for m in request.messages
    ]
    return scene._plain(request) + json.dumps(tails, ensure_ascii=False)


def payload(row):
    return (json.loads(row["checkpoint_json"]).get("context_note") or {}).get("payload")


def code(result):
    return (result or {}).get("error") if (result or {}).get("ok") is False else None


def refused(result):
    return code(result) is not None


def labels(owners, names):
    return [names.get(o, "other") if o else "none" for o in owners]


def save(name, checks, facts):
    OUT.mkdir(parents=True, exist_ok=True)
    checks = {k: bool(v) for k, v in checks.items()}
    (OUT / f"{name}.json").write_text(
        json.dumps({"checks": checks, "facts": facts}, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n",
        encoding="utf-8",
    )
    failed = sorted(k for k, v in checks.items() if not v)
    assert not failed, failed


@pytest.mark.parametrize("scope", ["private", "group"])
async def test_followup_after_completed(database, tmp_path, scope):
    s = await build(database, tmp_path)
    incoming = scene._group if scope == "group" else scene._private
    first, left1 = await turn(
        s,
        "E1",
        incoming(s.env, "查一下 A 项目的发布日期", "e1"),
        [
            calls(("web_search", {"query": "A-release"}, "a-search")),
            calls(("manage_task", note(NOTE_A, "goal"), "a-note")),
            calls(("send", {"text": "A 的发布日期已查到"}, "a-reply")),
            "done",
        ],
    )
    (a,) = await scene._rows(database, work)
    before = await owned(database, a["id"])

    def reopen(request, control):
        forward = {"action": "resume", "id": a["id"], "event_id": control.source.trigger_event_id}
        return calls(
            ("manage_task", forward, "b-forward"),
            ("manage_task", {"action": "resume", "id": a["id"]}, "b-resume"),
        )

    def link(request, control):
        text = f"承接 {a['id']}：{NOTE_A}"
        return calls(
            ("manage_task", note(text, f"event:{control.source.trigger_event_id}"), "b-note")
        )

    second, left2 = await turn(
        s,
        "E2",
        incoming(s.env, "接着刚才的，再查 A 的负责人", "e2"),
        [
            calls(("get_tasks", {"id": a["id"]}, "b-inspect")),
            reopen,
            calls(("web_search", {"query": "A-owner"}, "b-search")),
            link,
            calls(("send", {"text": "A 的负责人已查到"}, "b-reply")),
            "done",
        ],
    )
    after_turn = await owned(database, a["id"])

    # Rebuild the runtime on the same database and sweep twice.
    sweep = scene.ScriptedProvider(lambda _: "NO_REPLY")
    rebuilt = build_harness(database, s.settings, sweep)
    rebuilt.processor._chat._tools.social_service = s.env.service
    repo = WorkRepository(database)
    for _ in range(2):
        await original_scheduler(repo, s.env, rebuilt, rebuilt.processor._chat).drain_once()
    after_sweep = await owned(database, a["id"])

    rows = await scene._rows(database, work)
    others = [r for r in rows if r["id"] != a["id"]]
    b = others[0] if len(others) == 1 else {}
    source = parse_work_source(b["source_json"]) if b else None
    e2 = await scene._event_id(database, "e2")
    tool = results(s.provider)
    inspect = tool.get("b-inspect") or {}
    recent = context(second[0]).get("recent_work") or {}
    b_budget = await scene._rows(database, budgets, budgets.c.root_id == b.get("id"))
    names = {a["id"]: "A", b.get("id"): "B"}
    a_inputs = await scene._rows(database, inputs, inputs.c.work_id == a["id"])
    checks = {
        "script_consumed": left1 == left2 == 0,
        "a_completed_after_e1": a["state"] == "completed",
        "a_unchanged_after_e2": after_turn == before,
        "a_unchanged_after_rebuilt_sweeps": after_sweep == before,
        "forward_to_completed_refused": refused(tool.get("b-forward")),
        "plain_resume_of_completed_refused": refused(tool.get("b-resume")),
        "e2_not_input_of_a": all(r["event_id"] != e2 for r in a_inputs),
        "each_search_once_by_its_owner": labels([o for _, o in s.searches], names) == ["A", "B"]
        and [q for q, _ in s.searches] == ["A-release", "A-owner"],
        "sweep_bought_nothing": not sweep.entered,
        "a_requests_match_e1": a["model_requests"] == len(first),
        "one_new_work": len(others) == 1,
        "b_counts_pre_admission_requests": b.get("model_requests") == len(second),
        "b_budget_own_root": bool(b_budget) and b_budget[0]["models"] == len(second),
        "b_trigger_is_e2": source is not None and source.trigger_event_id == e2,
        "b_actor_same_person": source is not None and source.actor_person_id == s.env.person,
        "b_origin_user_message": source is not None and source.origin == "user_message",
        "b_same_conversation": b.get("conversation_id") == a["conversation_id"],
        "b_completed": b.get("state") == "completed",
        "e2_sees_recent_a": recent.get("work_id") == a["id"] and recent.get("state") == "completed",
        "e2_sees_a_search_receipt": "web_search"
        in {step.get("tool") for step in recent.get("recent_steps", [])},
        "get_tasks_a_has_steps": "progress_available" not in inspect
        and "web_search" in {step.get("tool") for step in inspect.get("steps", [])},
        "get_tasks_a_has_note": NOTE_A in json.dumps(inspect.get("note")),
        "b_note_links_a": bool(b) and a["id"] in json.dumps(payload(b)),
    }
    facts = {
        "scope": scope,
        "requests": {"E1": len(first), "E2": len(second), "sweep": len(sweep.entered)},
        "owners": {
            "E1": labels(s.provider.ownership[: len(first)], names),
            "E2": labels(s.provider.ownership[len(first) :], names),
        },
        "states": {"A": a["state"], "B": b.get("state")},
        "budget_tools": {"B": b_budget[0]["tools"] if b_budget else None},
        "refusals": {k: code(tool.get(k)) for k in ("b-forward", "b-resume")},
        "get_tasks_a_keys": sorted(inspect),
    }
    save(f"s2-{scope}", checks, facts)


async def test_private_group_isolation(database, tmp_path):
    s = await build(database, tmp_path)
    env = s.env

    def keep(phase, marker):
        def step(request, control):
            ref = f"effect:{s.effect[phase]}"
            return calls(("manage_task", note(marker, ref), phase.lower() + "-note"))

        return step

    wait = calls(("wait", {"for": [{"seconds": 3600}]}, "hold"))
    s.marks.update(P=PRIVATE_RESULT, G=GROUP_RESULT)
    private, left_p = await turn(
        s,
        "P",
        scene._private(env, "比对两份报价", "p"),
        [
            calls(("web_search", {"query": "quote"}, "p-search")),
            keep("P", PRIVATE_NOTE),
            wait,
        ],
    )
    (p,) = await scene._rows(database, work)
    p_event = await scene._event_id(database, "p")
    p_before = await owned(database, p["id"])

    def steal(target, prefix):
        def step(request, control):
            forward = {
                "action": "resume",
                "id": target(),
                "event_id": control.source.trigger_event_id,
            }
            return calls(
                ("manage_task", forward, prefix + "-forward"),
                ("manage_task", {"action": "resume", "id": p["id"]}, prefix + "-resume-p"),
            )

        return step

    def old_refs(request, control):
        return calls(
            ("manage_task", note("old effect", f"effect:{s.effect['P']}"), "g-bad-effect"),
            ("manage_task", note("old event", f"event:{p_event}"), "g-bad-event"),
        )

    # Same person, same words, in the group: a direct request.
    group, left_g = await turn(
        s,
        "G",
        scene._group(env, "比对两份报价", "g"),
        [
            calls(("get_tasks", {"id": p["id"]}, "g-peek")),
            steal(lambda: p["id"], "g"),
            calls(("web_search", {"query": "quote"}, "g-search")),
            keep("G", GROUP_NOTE),
            old_refs,
            calls(("send", {"text": "群里的报价比对好了"}, "g-reply")),
            wait,
        ],
    )
    p_after_group = await owned(database, p["id"])
    rows = await scene._rows(database, work)
    g = next((r for r in rows if r["id"] != p["id"]), {})

    # Positive control: the rightful actor's next group turn does see G.
    control_turn, left_c = await turn(
        s,
        "C",
        scene._group(env, "顺便问一下", "c"),
        [
            calls(("get_tasks", {"id": g.get("id")}, "c-peek-g")),
            "NO_REPLY",
        ],
    )
    g_before = await owned(database, g.get("id"))
    group_sends = [p_ for a_, p_ in env.bot.calls if a_ == "send_group_msg"]

    async with database.immediate_session() as writer:
        await ensure_person(writer, "10002")
    q = (await transfer_account(database, "10001", "10002"))["person_id"]
    moved, left_t = await turn(
        s,
        "T",
        replace(scene._group(env, "刚才的报价结果呢", "t"), person_id=q),
        [
            calls(
                ("get_tasks", {"id": g.get("id")}, "t-peek-g"),
                ("get_tasks", {"id": p["id"]}, "t-peek-p"),
            ),
            steal(lambda: g.get("id"), "t"),
            "NO_REPLY",
        ],
    )
    rows_after = await scene._rows(database, work)
    tool = results(s.provider)
    names = {p["id"]: "P", g.get("id"): "G"}
    secrets = (PRIVATE_NOTE, PRIVATE_RESULT)

    def blind(result):
        result = result or {}
        return (
            result.get("progress_available") is False
            and not {"steps", "note"} & set(result)
            and result.get("completion_text") is None
        )

    checks = {
        "script_consumed": left_p == left_g == left_c == left_t == 0,
        # Positive controls: the probes below can see what they claim is absent.
        "control_markers_reach_own_requests": any(PRIVATE_RESULT in body(r) for r in private)
        and any(GROUP_RESULT in body(r) for r in group),
        "control_runtime_context_present": all(context(r[0]) for r in (group, control_turn, moved)),
        "control_actor_reads_g_note": GROUP_NOTE in json.dumps(tool.get("c-peek-g")),
        "p_waiting_with_note": p["state"] == "waiting_external"
        and PRIVATE_NOTE in json.dumps(payload(p)),
        "group_first_context_hides_p": p["id"] not in json.dumps(context(group[0])),
        "group_requests_hide_private": all(
            m not in body(r) for r in group + control_turn for m in secrets
        ),
        "group_peek_p_blind": blind(tool.get("g-peek")),
        "group_peek_p_no_private_text": all(
            m not in json.dumps(tool.get("g-peek")) for m in secrets
        ),
        "group_forward_p_refused": refused(tool.get("g-forward")),
        "group_resume_p_refused": refused(tool.get("g-resume-p")),
        "p_unchanged_after_group": p_after_group == p_before,
        "g_distinct_group_work": bool(g)
        and g["conversation_id"] == env.context.conversation_id
        and g["conversation_id"] != p["conversation_id"],
        "old_effect_ref_rejected": code(tool.get("g-bad-effect")) == BAD_REF,
        "old_event_ref_rejected": code(tool.get("g-bad-event")) == BAD_REF,
        "g_note_only_group_fact": [f["text"] for f in (payload(g) or {}).get("facts", [])]
        == [GROUP_NOTE],
        "same_words_search_runs_per_owner": labels([o for _, o in s.searches], names) == ["P", "G"],
        "group_sends_hide_private": all(m not in json.dumps(group_sends) for m in secrets),
        "control_actor_sees_g": g.get("id") is not None
        and g["id"] in json.dumps(context(control_turn[0]).get("available_work")),
        "transferred_context_hides_g_and_p": all(
            i not in json.dumps(context(moved[0])) for i in (p["id"], g.get("id"))
        ),
        "transferred_requests_hide_notes": all(
            m not in body(r) for r in moved for m in (*secrets, GROUP_NOTE, GROUP_RESULT)
        ),
        "transferred_peek_g_blind": blind(tool.get("t-peek-g")),
        "transferred_peek_p_blind": blind(tool.get("t-peek-p")),
        "transferred_forward_g_refused": refused(tool.get("t-forward")),
        "transferred_resume_p_refused": refused(tool.get("t-resume-p")),
        "g_unchanged_after_transfer": await owned(database, g.get("id")) == g_before,
        "p_unchanged_after_transfer": await owned(database, p["id"]) == p_before,
        "transferred_turn_no_new_work": len(rows_after) == 2,
    }
    facts = {
        "requests": {"P": len(private), "G": len(group), "C": len(control_turn), "T": len(moved)},
        "states": {"P": p["state"], "G": g.get("state")},
        "searches": labels([o for _, o in s.searches], names),
        "refusals": {
            k: code(tool.get(k))
            for k in (
                "g-forward",
                "g-resume-p",
                "g-bad-effect",
                "g-bad-event",
                "t-forward",
                "t-resume-p",
            )
        },
        "peek_keys": {k: sorted(tool.get(k) or {}) for k in ("g-peek", "t-peek-g", "t-peek-p")},
    }
    save("s3-isolation", checks, facts)
