"""Work writes and per-turn reads touch only the rows they decide on (#815).

Failure cases written before the changes:

* hard boundary (``/ai new``, ``/ai stop``): an open Work of the Conversation, in any
  generation, stays open; a finished Work, its worker row or a consumed input is rewritten;
  an open worker keeps its owner or lease; a pending or staged input of an older generation
  stays pending; the Work update walks every finished Work of the Conversation instead of
  the open-Work index;
* privacy purge: a blob only the purged Conversation's Work referenced survives; a blob
  another Conversation's Work still references is deleted; the purge reads the whole media
  table instead of the purged Work's references;
* domain receipt binding: an open current Work's dispatched intent is not bound; a finished
  Work's intent is bound; the binding builds the list of every open Work in the database
  instead of reading its own Work row;
* effect evidence: the unresolved read misses a fact of the tree that is pending, queued,
  uncertain, unknown, dispatched but unreceipted, a legacy prepared intent, or malformed
  or absent, or returns a resolved fact, an undispatched intent, an observation, an exact
  final transport receipt or another tree's fact; it loses or repeats a fact across its
  128-row pages or changes their order; the recent read returns other facts or another
  order than the newest by (updated, key); the unresolved read evaluates every historical
  receipt instead of the unresolved index, and the recent read sorts whole receipts
  instead of ranking keys on the covering index.

Plans come from the statements the real calls issue, explained on the same database.
"""

import json
import sqlite3
from contextlib import closing, contextmanager

import pytest
from sqlalchemy import event, insert, select, update
from tests.support.canonical_identity import ensure_space
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.hydrate import ensure_canonical_conversation
from yuki.runtime.subagent_schema import children, media, media_refs
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, work


def _work(identity, conversation, generation, state, parent=None):
    return dict(
        id=identity,
        parent_work_id=parent,
        conversation_id=conversation,
        generation=generation,
        source_key=f"source:{identity}",
        source_json='{"origin":"user_message"}',
        goal="original task",
        state=state,
        created=1.0,
        updated=1.0,
    )


@contextmanager
def _issued(database):
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append((statement, parameters))

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


def _plan(database, statements, prefix):
    sql, params = next((s, p) for s, p in statements if s.startswith(prefix))
    path = database.url.removeprefix("sqlite+aiosqlite:///")
    with closing(sqlite3.connect(path)) as connection:
        return [row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}", params)]


async def _rows(database, table, order):
    async with database.read_session() as reader:
        return {
            row[order]: dict(row) for row in (await reader.execute(select(table))).mappings().all()
        }


async def test_hard_boundary_rewrites_only_the_open_work_it_cancels(database, tmp_path):
    env = await social_env(database, tmp_path)
    conversation = env.context.conversation_id
    async with database.immediate_session() as writer:
        await writer.execute(
            update(CanonicalConversationModel)
            .where(CanonicalConversationModel.id == conversation)
            .values(generation=3)
        )
        await writer.execute(
            insert(work),
            [
                _work("finished", conversation, 1, "completed"),
                _work("finished-worker", conversation, 1, "failed", "finished"),
                _work("older-open", conversation, 2, "waiting_user"),
                _work("open", conversation, 3, "running"),
                _work("open-worker", conversation, 3, "waiting_external", "open"),
                *(_work(f"history-{n}", conversation, 1, "cancelled") for n in range(20)),
            ],
        )
        await writer.execute(
            insert(children),
            [
                dict(
                    work_id="finished-worker",
                    source_key="w1",
                    brief_json="{}",
                    owner="old",
                    lease_until=5.0,
                ),
                dict(
                    work_id="open-worker",
                    source_key="w2",
                    brief_json="{}",
                    owner="live",
                    lease_until=9e9,
                ),
            ],
        )
        await writer.execute(
            insert(inputs),
            [
                dict(
                    conversation_id=conversation,
                    generation=generation,
                    source_key=key,
                    work_id=owner,
                    kind="message",
                    state=state,
                    created=1.0,
                )
                for key, generation, owner, state in (
                    ("consumed", 1, "finished", "consumed"),
                    ("older-pending", 2, "older-open", "pending"),
                    ("staged", 3, "open", "staged"),
                    ("pending", 3, "open", "pending"),
                )
            ],
        )
    before = {
        "work": await _rows(database, work, "id"),
        "children": await _rows(database, children, "work_id"),
        "inputs": await _rows(database, inputs, "source_key"),
    }

    with _issued(database) as statements:
        await WorkRepository(database).cancel(conversation, generation=4)

    after = {
        "work": await _rows(database, work, "id"),
        "children": await _rows(database, children, "work_id"),
        "inputs": await _rows(database, inputs, "source_key"),
    }
    cancelled = {"older-open", "open", "open-worker"}
    for identity, row in after["work"].items():
        if identity in cancelled:
            previous = before["work"][identity]
            assert (row["state"], row["reason"], row["revision"]) == (
                "cancelled",
                "hard_boundary",
                previous["revision"] + 1,
            )
        else:
            assert row == before["work"][identity]
    assert after["children"]["finished-worker"] == before["children"]["finished-worker"]
    worker = after["children"]["open-worker"]
    assert (worker["owner"], worker["lease_until"], worker["cancel_epoch"]) == (None, 0, 1)
    assert {key: row["state"] for key, row in after["inputs"].items()} == {
        "consumed": "consumed",
        "older-pending": "cancelled",
        "staged": "cancelled",
        "pending": "cancelled",
    }
    plan = _plan(database, statements, "UPDATE runtime_work SET")
    assert any("ix_runtime_work_open_scope" in step for step in plan), plan


async def test_privacy_purge_deletes_only_media_its_work_last_referenced(database, tmp_path):
    env = await social_env(database, tmp_path)
    purged = env.context.conversation_id
    async with database.immediate_session() as writer:
        space = await ensure_space(writer, "20002")
        kept = (
            await ensure_canonical_conversation(
                writer, kind="space", primary_scope_key="bot:80001:group:20002", space_id=space
            )
        ).conversation_id
        await writer.execute(
            insert(work),
            [
                _work("purged-1", purged, 1, "completed"),
                _work("purged-2", purged, 1, "running"),
                _work("kept", kept, 1, "running"),
            ],
        )
        blobs = ("only-purged", "both-purged", "shared", "only-kept")
        await writer.execute(
            insert(media), [dict(sha256=name.ljust(64, "0"), content=b"pixels") for name in blobs]
        )
        await writer.execute(
            insert(media_refs),
            [
                dict(work_id=owner, sha256=name.ljust(64, "0"))
                for owner, name in (
                    ("purged-1", "only-purged"),
                    ("purged-1", "both-purged"),
                    ("purged-2", "both-purged"),
                    ("purged-2", "shared"),
                    ("kept", "shared"),
                    ("kept", "only-kept"),
                )
            ],
        )

    with _issued(database) as statements:
        async with database.immediate_session() as session:
            await WorkRepository.purge_scope(session, purged)

    async with database.read_session() as reader:
        remaining = set(await reader.scalars(select(media.c.sha256)))
    assert remaining == {"shared".ljust(64, "0"), "only-kept".ljust(64, "0")}
    plan = _plan(database, statements, "DELETE FROM runtime_work_media ")
    assert not any(step.startswith("SCAN runtime_work_media") for step in plan), plan


async def test_domain_receipt_binds_through_its_own_work_row(database, tmp_path):
    env = await social_env(database, tmp_path)
    repo = WorkRepository(database)
    lease = await repo.acquire(env.context.conversation_id, 1)
    assert lease is not None
    root = await repo.accept(lease, source_key="bind", source=message_source(), goal="send")
    async with database.immediate_session() as writer:
        await writer.execute(
            insert(work),
            [_work(f"other-{n}", env.context.conversation_id, 1, "running") for n in range(20)],
        )
    for key in ("call", "late-call"):
        await repo.prepare_effect(
            lease, root["id"], key, "tool", invocation={"version": 1, "revision": 0}
        )
        assert await repo.admit_dispatch(lease, root["id"], key, charge=False)

    with _issued(database) as statements:
        async with database.immediate_session() as writer:
            await WorkRepository.bind_domain_receipt(writer, root["id"], "call", "social:sent")
    async with database.read_session() as reader:
        receipt = json.loads(
            await reader.scalar(
                select(effects.c.receipt_json).where(effects.c.effect_key == "call")
            )
        )
    assert receipt["invocation"]["original_domain_ref"] == "social:sent"
    plan = _plan(database, statements, "UPDATE runtime_work_effects SET")
    assert not any(step.startswith("SCAN runtime_work") for step in plan), plan

    async with database.immediate_session() as writer:
        await writer.execute(update(work).where(work.c.id == root["id"]).values(state="completed"))
    with pytest.raises(WorkConflict, match="effect_domain_reference_conflict"):
        async with database.immediate_session() as writer:
            await WorkRepository.bind_domain_receipt(writer, root["id"], "late-call", "social:x")


_SETTLED = {
    "ok": True,
    "pending": False,
    "uncertain": False,
    "status": "succeeded",
    "side_effecting": True,
    "executed": True,
    "mutation_committed": True,
}
# name: (kind, state, receipt, unresolved)
EFFECT_CASES = {
    "settled": ("tool", "accepted", {"outcome": _SETTLED}, False),
    "observation": ("tool", "accepted", {"outcome": {**_SETTLED, "side_effecting": False}}, False),
    "pending": (
        "tool",
        "accepted",
        {"outcome": {"ok": False, "pending": True, "status": "running", "side_effecting": True}},
        True,
    ),
    "queued": ("tool", "accepted", {"outcome": {"ok": False, "status": "queued"}}, True),
    "waiting": ("tool", "accepted", {"outcome": {"ok": False, "status": "waiting"}}, True),
    "uncertain": (
        "tool",
        "accepted",
        {"outcome": {"ok": False, "uncertain": True, "side_effecting": True}},
        True,
    ),
    "status-unknown": ("tool", "accepted", {"outcome": {"ok": False, "status": "unknown"}}, True),
    "observed-pending": (
        "tool",
        "accepted",
        {"outcome": {"ok": False, "pending": True, "status": "running", "side_effecting": False}},
        False,
    ),
    "dispatched": (
        "tool",
        "prepared",
        {"invocation": {"version": 1, "revision": 1, "dispatch_started": True}},
        True,
    ),
    "undispatched": (
        "tool",
        "prepared",
        {"invocation": {"version": 1, "revision": 0, "dispatch_started": False}},
        False,
    ),
    "legacy-prepared": ("tool", "prepared", {}, True),
    "unknown-state": ("tool", "unknown", {"outcome": _SETTLED}, True),
    "malformed": ("tool", "accepted", {"outcome": {"ok": "yes", "side_effecting": False}}, True),
    "absent": ("tool", "accepted", {"result": "done"}, True),
    "empty-outcome": ("tool", "accepted", {"outcome": {}}, True),
    "meaningless": ("tool", "accepted", {"outcome": {"status": "succeeded"}}, True),
    "final-transport": ("final", "accepted", {"transport_accepted": True}, False),
    "final-refused": (
        "final",
        "failed",
        {"error": "delivery_not_dispatched", "executed": False, "mutation_committed": False},
        False,
    ),
}


async def test_effect_evidence_reads_only_the_rows_each_caller_needs(database, tmp_path):
    env = await social_env(database, tmp_path)
    conversation = env.context.conversation_id
    repo = WorkRepository(database)
    lease = await repo.acquire(conversation, 1)
    assert lease is not None
    root = (await repo.accept(lease, source_key="tree", source=message_source(), goal="g"))["id"]
    rows, unresolved, updated = [], set(), {}

    def add(owner, key, case, stamp):
        kind, state, receipt, open_fact = EFFECT_CASES[case]
        rows.append(
            dict(
                effect_key=key,
                work_id=owner,
                kind=kind,
                state=state,
                receipt_json=json.dumps(receipt),
                created=1.0,
                updated=stamp,
            )
        )
        if owner != "outsider":
            updated[key] = stamp
            if open_fact:
                unresolved.add(key)

    for owner in (root, "child", "outsider"):
        for n, case in enumerate(EFFECT_CASES):
            add(owner, f"{owner}:{case}", case, float(1000 + n // 3))
    for n in range(300):
        add(root, f"{root}:history:{n:04d}", "settled", float(n // 2))
    for n in range(150):
        add("child", f"child:running:{n:04d}", "pending", float(n // 2))
    async with database.immediate_session() as writer:
        await writer.execute(
            insert(work),
            [
                _work("child", conversation, 1, "completed", root),
                _work("outsider", conversation, 1, "running"),
            ],
        )
        await writer.execute(insert(effects), rows)

    history = await repo.effect_evidence(lease, root)
    assert len(history) == len(updated)
    with _issued(database) as open_statements:
        open_facts = await repo.effect_evidence(lease, root, only_unresolved=True)
    assert [fact["effect_key"] for fact in open_facts] == sorted(unresolved)
    assert open_facts == [fact for fact in history if fact["effect_key"] in unresolved]
    newest = sorted(history, key=lambda fact: (updated[fact["effect_key"]], fact["effect_key"]))
    for limit in (1, 32, 64, 1000):
        with _issued(database) as recent_statements:
            recent = await repo.effect_evidence(lease, root, limit=limit)
        assert recent == newest[::-1][:limit]

    prefix = "WITH RECURSIVE work_descendants"
    plan = _plan(database, open_statements, prefix)
    assert any("ix_runtime_effects_work_unresolved" in step for step in plan), plan
    plan = _plan(database, recent_statements, prefix)
    assert any("COVERING INDEX" in step and "work_updated" in step for step in plan), plan
