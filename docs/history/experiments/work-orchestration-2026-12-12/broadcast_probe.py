"""Probe two root Works waiting for the same Conversation's next message.

Scenarios and failures to catch, specified before the probe:

* An ordinary QQ or Telegram input reaches only one waiter, or is admitted twice.
* An unrelated QQ quote silently picks one Work. A successful quote misses W1.
* A second QQ message during preparation or after ready misses an active wait.
* Quoting W1 again after its first reply is ready still looks targeted even though
  W1 has already left waiting_user. This case sends a distinct second input.
* A mixed message + child wait (any/all) consumes a quote as a targeted reply,
  loses its partial match, or prevents W2's independent signal.
* Another group member's QQ message is filtered as if this were a private reply.
* Unquoted App / ACP messages broadcast instead of selecting the newer waiter.

Scope: current SQLite test schema, synthetic identities and canonical ledger events,
real Work start/wait/settlement, match_input, ordinary admission and ready publication.
The successful outbound receipt is seeded. Both roots are parked before matching.
An internal child is registered but never runs. No gateway, transport quote parsing,
Main loop, external agent, provider calls, user data or production configuration.
The probe stops at committed mailboxes, not model observation or delivery.
This records observed behavior, not a requirement to retain it.

From the repository root, with the project environment active:
probe=docs/architecture/experiments/work-orchestration-2026-12-12/broadcast_probe.py
PYTHONPATH=.:src python -B "$probe"
Add --write to regenerate broadcast.json after checking the results.
"""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from tests.support.canonical_identity import ensure_space
from tests.support.event_seed import seed_scoped_event
from tests.support.work_sources import message_source

from yuki.conversation.ordinary_admission import OrdinaryAdmissionRepository
from yuki.domain.conversations import ConversationScope
from yuki.identity.canonical_repository import create_person_binding, create_presence
from yuki.persistence.database import Database
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits
from yuki.social.db_models import SocialOperationModel

ARTIFACT = Path(__file__).with_name("broadcast.json")
BOT, AUTHOR, OTHER = "80001", "10001", "10002"


async def seed(db, platform, group):
    now = datetime.now(UTC)
    async with db.immediate_session() as session:
        await create_presence(session, external_account_id=BOT, now=now, platform=platform)
        for actor in (AUTHOR, OTHER) if group else (AUTHOR,):
            await create_person_binding(
                session, external_account_id=actor, display_name=actor, now=now, platform=platform
            )
        if group:
            await ensure_space(session, "20001")
    if group:
        return ConversationScope.group(BOT, "20001")
    return ConversationScope.private(BOT, AUTHOR, platform=platform)


async def event(db, scope, name, author=AUTHOR, quote=None):
    return (
        await seed_scoped_event(
            ScopedEventLedgerUnitOfWork(db),
            scope=scope,
            origin_key=name,
            sender_user_id=author,
            direction="outbound" if author == BOT else "inbound",
            content=name,
            reply_to_event_id=quote,
        )
    ).event


async def question(db, scope, trigger):
    question = await event(db, scope, "question", BOT)
    cid = trigger.canonical_conversation_id
    assert question.canonical_conversation_id == cid
    now = datetime.now(UTC)
    async with db.immediate_session() as session:
        session.add(
            SocialOperationModel(
                id=str(uuid4()),
                source_turn_id=f"{cid}:event:{trigger.id}",
                source_conversation_id=cid,
                tool_call_id="synthetic-call",
                action="send_message",
                payload_hash="a" * 64,
                target_kind="person",
                target_id=trigger.author_person_id,
                status="succeeded",
                event_id=question.id,
                created_at=now,
                updated_at=now,
            )
        )
    return question.id


async def park(repo, original, label, mixed=None):
    cid = original.canonical_conversation_id
    lease = await repo.acquire(cid, 1)
    assert lease is not None

    async def validate():
        assert await repo.valid(lease)

    try:
        source = message_source(
            actor_person_id=original.author_person_id,
            actor_user_id=AUTHOR,
            principal_kind="person",
            trigger_event_id=original.id,
            presence_id=original.ingress_presence_id,
            bot_user_id=BOT,
        )
        control = WorkControl(
            repo,
            lease,
            f"event:{cid}:{original.id}",
            source,
            validate,
            deployment=WorkDeployment(subagents_enabled=True),
        )
        await control.admit_goal(label)
        conditions = [{"message": True}]
        if mixed:
            child = json.loads(
                await control.execute(
                    "start_subtask", {"goal": "inspect", "acceptance": "result"}, "child"
                )
            )
            conditions.append({"run": child["id"]})
        result = json.loads(
            await control.execute(
                "wait", {"for": conditions, "all": mixed == "all"}, "arm-" + label
            )
        )
        assert result["status"] == "waiting"
        await control.settle(pending_inputs=False)
        assert control.current["state"] == ("waiting_external" if mixed else "waiting_user")
        return control.current["id"]
    finally:
        await repo.release(lease)


async def snapshot(db, labels, arrivals):
    async with db.read_session() as session:
        saved = (
            await session.execute(
                select(work.c.id, work.c.state, waits.c.status, waits.c.conditions_json).join(
                    waits, waits.c.work_id == work.c.id
                )
            )
        ).all()
        mail = (
            await session.execute(
                select(
                    inputs.c.id, inputs.c.event_id, inputs.c.work_id, inputs.c.kind, inputs.c.ready
                )
                .where(inputs.c.event_id.in_(arrivals))
                .order_by(inputs.c.id)
            )
        ).all()
    facts = {}
    for identity, state, status, conditions in saved:
        matches = [c["matched"] for c in json.loads(conditions) if c["matched"] is not None]
        facts[labels[identity]] = {
            "state": state,
            "wait": status,
            "matched": [arrivals[m["event_id"]] for m in matches],
        }
    admissions = {}
    for identity, name in arrivals.items():
        accepted = await OrdinaryAdmissionRepository(db).get(identity)
        if accepted:
            item = next(row for row in mail if row.id == accepted.input_id)
            assert item.event_id == identity and item.work_id == accepted.work_id
            admissions[name] = labels[accepted.work_id]
    return {
        "roots": facts,
        "admitted": admissions,
        "mail": [[arrivals[r.event_id], labels[r.work_id], r.kind, r.ready] for r in mail],
    }


async def scenario(*, platform="qq", quote=None, mixed=None, follow=None, group=False):
    db = Database("sqlite+aiosqlite:///:memory:")
    try:
        await db.create_schema()
        repo = WorkRepository(db)
        matcher = WorkWaitRepository(repo)
        admission = OrdinaryAdmissionRepository(db)
        scope = await seed(db, platform, group)
        first = await event(db, scope, "first")
        second = await event(db, scope, "second")
        target = None
        if quote == "W1":
            target = await question(db, scope, first)
        elif quote == "unrelated":
            target = second.id
        labels = {
            await park(repo, first, "W1", mixed): "W1",
            await park(repo, second, "W2"): "W2",
        }
        arrivals = {}

        async def offer(name, reply=None):
            message = await event(db, scope, name, OTHER if group else AUTHOR, reply)
            arrivals[message.id] = name
            publish = admission.publisher(admission.prepare(message, 1, len(arrivals)))
            match = await matcher.match_input(message.id, on_delivery=publish)
            assert match is not None
            return match, publish

        match, publish = await offer("A", target)
        observed = {"kind": match.kind, "matched": await snapshot(db, labels, arrivals)}
        if match.kind == "reply":
            if follow == "preparing":
                next_match, _ = await offer("B")
                observed["follow_kind"] = next_match.kind
                observed["between"] = await snapshot(db, labels, arrivals)
            ready = await repo.prepare_input(match.input_id, {"text": "A"}, before_publish=publish)
            assert ready
            if follow in {"ready", "repeat_quote"}:
                observed["between"] = await snapshot(db, labels, arrivals)
                next_match, _ = await offer("B", target if follow == "repeat_quote" else None)
                observed["follow_kind"] = next_match.kind
            observed["published"] = await snapshot(db, labels, arrivals)
        return observed
    finally:
        await db.close()


async def run():
    cases = {
        "qq_plain": {},
        "telegram_plain": {"platform": "telegram"},
        "qq_other_group_member": {"group": True},
        "qq_unrelated_quote": {"quote": "unrelated"},
        "qq_quote": {"quote": "W1"},
        "qq_quote_follow_preparing": {"quote": "W1", "follow": "preparing"},
        "qq_quote_follow_ready": {"quote": "W1", "follow": "ready"},
        "qq_quote_follow_repeat_quote": {"quote": "W1", "follow": "repeat_quote"},
        "qq_quote_mixed_any": {"quote": "W1", "mixed": "any"},
        "qq_quote_mixed_all": {"quote": "W1", "mixed": "all"},
        "app_plain": {"platform": "app"},
        "acp_plain": {"platform": "acp"},
    }
    results = {key: await scenario(**options) for key, options in cases.items()}
    for key, case in results.items():
        if key in ("app_plain", "acp_plain") or (key.startswith("qq_quote") and "mixed" not in key):
            target = "W2" if key in ("app_plain", "acp_plain") else "W1"
            assert case["kind"] == "reply"
            assert case["matched"]["mail"] == [["A", target, "message", False]]
            final = case["published"]
            assert final["admitted"]["A"] == target
            assert final["mail"][0] == ["A", target, "message", True]
            if "follow" in key:
                assert case["follow_kind"] == "wait"
                assert final["admitted"]["B"] == "W2"
                assert final["mail"][1:] == [["B", name, "control", True] for name in ("W1", "W2")]
            else:
                assert len(final["mail"]) == 1
                assert all(r["wait"] == "active" for r in final["roots"].values())
        else:
            assert case["kind"] == "wait"
            found = case["matched"]
            assert found["admitted"] == {"A": "W2"}
            roots = ("W2",) if key.endswith("_all") else ("W1", "W2")
            assert found["mail"] == [["A", name, "control", True] for name in roots]
            assert all(r["matched"] == ["A"] for r in found["roots"].values())
            assert all(found["roots"][name]["state"] == "queued" for name in roots)
            if key.endswith("_all"):
                assert found["roots"]["W1"]["state"] == "waiting_external"
                assert found["roots"]["W1"]["wait"] == "active"
    return {"cases": results, "mail_fields": ["event", "work", "kind", "ready"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    results = asyncio.run(run())
    evidence = json.dumps(results, sort_keys=True, indent=2) + "\n"
    if args.write:
        ARTIFACT.write_text(evidence, encoding="utf-8")
    elif evidence != ARTIFACT.read_text(encoding="utf-8"):
        raise SystemExit("Broadcast evidence changed")
    print(f"Verified {len(results['cases'])} offline Work wait scenarios")


if __name__ == "__main__":
    main()
