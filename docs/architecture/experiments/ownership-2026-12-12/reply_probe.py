"""Trace the Work that receives an exact private QQ quote.

Failure cases identified before writing this probe:

* Two sibling roots collapse to the same row, have different actors, generations
  or conversations, or fail to reach two active message waits.
* The two actual outbound event IDs, call keys or successful Social receipts
  collide. The quoted event cannot be traced to exactly one Work effect.
* Different triggers misroute an exact quote when the other Work is newer.
* With a shared trigger, the newer Work wins even when the quote names the
  older Work's question. Swapping the update order changes the recipient.
* The matcher falls through to broadcast, publishes before preparation, creates
  multiple inputs, or the durable admission disagrees with the selected mailbox.

Only the shared-trigger cases simulate a future split. The second root gets a
synthetic admission key. Today's ordinary start does not produce that pair.
SQLite uses the current schema. Private identities, ledger events, send outcomes
and Social receipts are synthetic. The quote is an internal reply_to_event_id.
Use production Work admission, waits, effect binding, matching and publication.
Stop at the mailbox, with no gateway parsing, sending, model or production data.
This captures current observations, including misroutes, for comparison.

Run from the repository root:
probe=docs/architecture/experiments/ownership-2026-12-12/reply_probe.py
PYTHONPATH=.:src python -B "$probe"
Pass --write to regenerate reply.json. Without --write, verify the artifact.
"""

import argparse
import asyncio
import json
import runpy
from datetime import UTC, datetime
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import func, select
from tests.support.work_sources import message_source

from yuki.capabilities.invocation import direct_invocations
from yuki.conversation.ordinary_admission import OrdinaryAdmissionRepository
from yuki.domain.messages import ToolCall, ToolFunction
from yuki.domain.tool_actor import ToolActor
from yuki.persistence.database import Database
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.social.db_models import SocialOperationModel

ARTIFACT = Path(__file__).resolve().with_name("reply.json")
fixture = runpy.run_path(
    str(ARTIFACT.parents[1] / "work-orchestration-2026-12-12" / "broadcast_probe.py")
)
event, snapshot = fixture["event"], fixture["snapshot"]
AUTHOR, BOT = fixture["AUTHOR"], fixture["BOT"]


async def question(repo, scope, control, label):
    """Seed the outbound result. Keep its actual effect and Social owner link."""
    source = control.source
    owner = control.current["id"]
    cid = control.lease.conversation_id
    actor = ToolActor(
        AUTHOR,
        BOT,
        None,
        source.origin,
        label,
        event_id=source.trigger_event_id,
        execution_id=owner,
        person_id=source.actor_person_id,
        conversation_id=cid,
    )
    text = f"Approve {label}?"
    call = ToolCall(f"ask-{label}", ToolFunction("send", json.dumps({"text": text})))
    (invocation,) = direct_invocations(
        (call,), SimpleNamespace(execution_id=owner), request_sequence=1
    )
    key = invocation.identity.operation_id
    assert await repo.prepare_effect(
        control.lease, owner, key, "tool", invocation=invocation.durable_metadata()
    )
    assert await repo.admit_dispatch(control.lease, owner, key)
    sent = await event(repo.database, scope, text, BOT)
    assert sent.canonical_conversation_id == cid
    now = datetime.now(UTC)
    receipt = str(uuid4())
    async with repo.database.immediate_session() as writer:
        writer.add(
            SocialOperationModel(
                id=receipt,
                source_turn_id=f"{cid}:{actor.source_key}",
                source_conversation_id=cid,
                tool_call_id=key,
                action="send_message",
                payload_hash=invocation.durable_metadata()["arguments_digest"],
                target_kind="person",
                target_id=source.actor_person_id,
                status="succeeded",
                event_id=sent.id,
                created_at=now,
                updated_at=now,
            )
        )
        await repo.bind_domain_receipt(writer, owner, key, f"social:{receipt}")
    await repo.record_effect(
        key, "accepted", {"outcome": {"tool": "send", "ok": True, "delivered": True}}
    )
    return sent.id


async def park(repo, scope, lease, original, label, *, split):
    async def validate():
        assert await repo.valid(lease)

    source = message_source(
        actor_person_id=original.author_person_id,
        actor_user_id=AUTHOR,
        principal_kind="person",
        trigger_event_id=original.id,
        presence_id=original.ingress_presence_id,
        bot_user_id=BOT,
        conversation_id=lease.conversation_id,
        generation=lease.generation,
    )
    key = f"event:{lease.conversation_id}:{original.id}"
    if split:
        key = f"fixture:split:{key}:{label}"
    control = WorkControl(repo, lease, key, source, validate, deployment=WorkDeployment())
    await control.admit_goal(label)
    quote = await question(repo, scope, control, label)
    result = await control.execute("wait", {"for": [{"message": True}]}, f"arm-{label}")
    assert json.loads(result)["status"] == "waiting"
    await control.settle(pending_inputs=False)
    return control.current["id"], quote


async def verify_setup(db, roots, questions, shared, newest):
    domain = func.json_extract(effects.c.receipt_json, "$.invocation.original_domain_ref")
    social = SocialOperationModel
    async with db.read_session() as reader:
        rows = (await reader.execute(select(work).order_by(work.c.updated))).mappings().all()
        linked = (
            await reader.execute(
                select(social.event_id, social.source_turn_id, effects.c.work_id)
                .join(effects, domain == "social:" + social.id)
                .where(social.status == "succeeded", effects.c.state == "accepted")
            )
        ).all()
    assert len(rows) == len(linked) == len(set(roots.values())) == len(set(questions.values())) == 2
    assert all(row["parent_work_id"] is None and row["state"] == "waiting_user" for row in rows)
    assert rows[0]["updated"] < rows[1]["updated"] and rows[1]["id"] == roots[newest]
    assert len({(row["conversation_id"], row["generation"]) for row in rows}) == 1
    sources = [json.loads(row["source_json"]) for row in rows]
    assert len({s["actor_person_id"] for s in sources}) == 1
    assert len({s["trigger_event_id"] for s in sources}) == len({r.source_turn_id for r in linked})
    assert len({r.source_turn_id for r in linked}) == (1 if shared else 2)
    owners = {row.event_id: row.work_id for row in linked}
    assert owners == {questions[k]: roots[k] for k in roots}
    return owners


async def scenario(shared, newest, quoted):
    db = Database("sqlite+aiosqlite:///:memory:")
    try:
        await db.create_schema()
        repo = WorkRepository(db)
        scope = await fixture["seed"](db, "qq", False)
        first = await event(db, scope, "A and B" if shared else "A")
        second = first if shared else await event(db, scope, "B")
        lease = await repo.acquire(first.canonical_conversation_id, 1)
        assert lease is not None
        roots, questions = {}, {}
        try:
            for label, trigger in (("A", first), ("B", second)):
                roots[label], questions[label] = await park(
                    repo, scope, lease, trigger, label, split=shared and label == "B"
                )
            # Vary only the updated order, keeping the send and creation order A then B.
            await repo.checkpoint(lease, roots[newest], None)
        finally:
            await repo.release(lease)
        owners = await verify_setup(db, roots, questions, shared, newest)
        labels = {wid: label for label, wid in roots.items()}
        reply = await event(db, scope, "answer", quote=questions[quoted])
        assert reply.reply_to_event_id == questions[quoted]
        owner = labels[owners[reply.reply_to_event_id]]
        arrivals = {reply.id: "answer"}
        admission = OrdinaryAdmissionRepository(db)
        publish = admission.publisher(admission.prepare(reply, 1, 1))
        match = await WorkWaitRepository(repo).match_input(reply.id, on_delivery=publish)
        assert match is not None and match.kind == "reply"
        before = await snapshot(db, labels, arrivals)
        assert (
            not before["admitted"]
            and len(before["roots"]) == 2
            and all(r["wait"] == "active" for r in before["roots"].values())
        )
        assert await repo.prepare_input(match.input_id, {"text": "answer"}, before_publish=publish)
        after = await snapshot(db, labels, arrivals)
        recipient = after["admitted"]["answer"]
        assert before["mail"] == [["answer", recipient, "message", False]]
        assert after["mail"] == [["answer", recipient, "message", True]]
        assert after["roots"][recipient]["state"] == "queued"
        return {
            "fixture": "future_split" if shared else "distinct_triggers",
            "last_updated": newest,
            "quoted_receipt_owner": owner,
            "admitted_to": recipient,
            "misrouted": owner != recipient,
            "states": {k: row["state"] for k, row in after["roots"].items()},
        }
    finally:
        await db.close()


async def run():
    cases = [await scenario(*args) for args in product((False, True), "AB", "AB")]
    return {
        "scope": "Synthetic QQ private SQLite fixture, internal quote through mailbox publication.",
        "future_split": (
            "One trigger, two admission keys. Current ordinary start cannot create this pair."
        ),
        "cases": cases,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    results = asyncio.run(run())
    evidence = json.dumps(results, indent=2, sort_keys=True) + "\n"
    if args.write:
        ARTIFACT.write_text(evidence, encoding="utf-8")
    elif ARTIFACT.read_text(encoding="utf-8") != evidence:
        raise SystemExit("Quote evidence changed")
    for kind in ("distinct_triggers", "future_split"):
        group = [c for c in results["cases"] if c["fixture"] == kind]
        print(kind, "misroutes", sum(c["misrouted"] for c in group), "/", len(group))
