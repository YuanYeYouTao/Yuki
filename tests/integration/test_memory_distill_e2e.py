"""E2E: Dream distils long-term facts and preferences from one conversation's new episodes.

It replaces the hourly extraction of fragments: that never saw what was already
remembered, and most of what it wrote was already in the chat history.

Real SQLite, real chat turns, the real self-reflection where it matters, the real
incremental plan, worker loop, mutation service, retrieval and rollback. Only the model
replies and the embedding vectors are stand-ins. All fixture text is invented.

Failure cases, written before the implementation:
  D1  a fact distilled from a private chat shows up in a group: in a turn there, in the
      person's public profile, or in the request about that group's episodes;
  D2  a second night pays for the same episodes again, or writes a known meaning again
      because the model was not shown what is already remembered;
  D3  a changed preference becomes a second active fact instead of a new version of the
      old one; the old version's chain, evidence or receipt is lost; or the write cannot
      be rolled back like any other Dream operation;
  D4  something another person said is stored as this person's own fact;
  D5  an invented event, person or memory alias is written, sinks the other results of the
      request, or costs a second paid request;
  D6  a fact the person asked to remember, one the owner pinned in a core set, or a public
      fact seen from a private chat is rewritten;
  D7  a new fact has to wait for the next night's consolidation, or everything needs an
      embedding connection (every other case here runs without one);
  D8  a failed request, or a crash before or after the commit, loses the episodes, pays
      twice for one output or writes it twice;
  D9  a conversation beyond the night's budget is dropped instead of deferred;
  D10 a request grows with the number and length of the episodes, or the episodes that
      did not fit are lost;
  D11 episodes in which no person spoke cost a request, or stay pending for ever;
  D12 a fact about the character or about one group is visible elsewhere;
  D13 a corrected episode is distilled from its old text, or a retracted one at all;
  D14 consolidation puts the least similar facts first, or spends a request on a fact that
      nothing resembles;
  D15 a merge throws away the fuller text because it was written later;
  D16 without the extraction, an ordinary chat no longer reaches long-term memory at all,
      or a chat turn still queues extraction work;
  D17 planning or building a request scans the whole fact table;
  D18 forgetting a person leaves their unread episodes, or what a paid output said about
      them, behind;
  D19 consolidation names a memory that was not in the request: the group's valid results
      are lost, a second request is paid for, or the stored output fails again after every
      restart;
  D20 an unforeseen error in one group leaves it half open, so the night never ends, nothing
      it wrote is published and no later night starts;
  D21 a busy conversation gets one request a night, so what did not fit waits although the
      night has requests left, and the queue grows for ever; or the next request of the same
      night does not see what the one before it wrote;
  D22 reading on takes the night past its limit, or a busy conversation is read to the end
      before another one is read at all;
  D23 a conversation whose request fails is asked again all night, or keeps the night open;
  D24 a restart between two requests of one conversation loses the rest or repeats what was
      read.

Each case writes normalized JSON to ``test-results/memory-distill/<case>.json``;
identical input gives byte-identical artifacts.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select, text
from tests.integration.test_memory_stock_cleanup_e2e import _keep_all, _refs, _scheduled_dream
from tests.support.event_seed import seed_scoped_event
from tests.support.memory_episode_scene import EpisodeScene
from tests.support.memory_profile_scene import ProfileScene, profile_reply
from tests.support.memory_resident_scene import BOT, QQ, normalize, request_text
from tests.support.person_forget import NO_NATIVE_TASKS

from yuki.domain.conversations import ConversationScope
from yuki.memory.dream.db_models import MemoryDreamOperationModel
from yuki.memory.enums import (
    MemoryAuthority,
    MemoryInvalidationReason,
    MemoryKind,
    MemorySourceType,
)
from yuki.persistence.models import (
    MemoryEvidenceModel,
    MemoryFactModel,
    MemoryMutationReceiptModel,
)
from yuki.persistence.people_repository import PeopleRepository

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "memory-distill"
EXPLICIT = {"source_type": MemorySourceType.EXPLICIT, "authority": MemoryAuthority.EXPLICIT}
PREFERENCE = {"kind": MemoryKind.PREFERENCE}
NOTHING = json.dumps({"memories": []})


@pytest.fixture
async def scene(database, tmp_path):
    return await _build(database, tmp_path)


class DistillScene(ProfileScene, EpisodeScene):
    """Persons, groups and episodes, with the nightly profiles written from every fact offered."""


async def _build(database, tmp_path, **settings: Any) -> DistillScene:
    scene = await DistillScene(database, tmp_path).build(**settings)
    scene.selection_responder = lambda request: json.dumps({"selected": []})
    scene.dream_responder = lambda request: json.dumps({"actions": []})
    scene.profile_responder = lambda payload, request: profile_reply(
        [(None, row["content"], [row["ref"]]) for row in payload["facts"]]
    )
    return scene


# ---------------------------------------------------------------------- helpers
def _artifact(scene: DistillScene, case: str, payload: dict[str, Any]) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{case}.json").write_text(
        normalize(payload, scene.labels()) + "\n", encoding="utf-8"
    )


def _payload(request) -> dict[str, Any]:
    return json.loads(request.messages[-1].content)


def _event_ref(payload: dict[str, Any], quote: str) -> str:
    (ref,) = [item["ref"] for item in payload["messages"] if quote in item["text"]]
    return ref


def _memory_ref(payload: dict[str, Any], content: str) -> str:
    (ref,) = [item["ref"] for item in payload["memories"] if item["content"] == content]
    return ref


def _person_ref(payload: dict[str, Any], name: str) -> str:
    (ref,) = [item["ref"] for item in payload["people"] if item["name"] == name]
    return ref


def _said_by(payload: dict[str, Any], quote: str) -> str:
    (speaker,) = [item["speaker"] for item in payload["messages"] if quote in item["text"]]
    return speaker


def _writes(*items: Callable[[dict[str, Any]], dict[str, Any]]):
    """A reply built from the aliases of the request it answers."""

    def respond(request) -> str:
        payload = _payload(request)
        return json.dumps({"memories": [item(payload) for item in items]}, ensure_ascii=False)

    return respond


def _preference(quote: str, content: str, *, updates: str | None = None):
    """``content`` about whoever said ``quote``; ``updates`` names a memory by its text."""

    def build(payload: dict[str, Any]) -> dict[str, Any]:
        item = {
            "subject": _said_by(payload, quote),
            "kind": "preference",
            "content": content,
            "evidence": [_event_ref(payload, quote)],
        }
        if updates is not None:
            item["updates"] = _memory_ref(payload, updates)
        return item

    return build


async def _night(scene: DistillScene, slot: str, dream: Any = None):
    """One scheduled night: the incremental plan and the real worker loop body."""
    dream = dream or scene.dream()
    run = await dream.service.plan_incremental(scheduled_slot=slot)
    await dream.worker._drain_active()
    finished = await dream.repository.get_run(run.public_id)
    return finished, await dream.repository.run_page(run.public_id, page_size=50)


async def _written(scene: DistillScene, after: int = 0) -> list[dict[str, Any]]:
    """Every fact and preference with an ID above ``after``, episodes left out."""
    async with scene.database.read_session() as reader:
        rows = (
            await reader.scalars(
                select(MemoryFactModel)
                .where(MemoryFactModel.id > after, MemoryFactModel.kind != "episode")
                .order_by(MemoryFactModel.id)
            )
        ).all()
        evidence: dict[int, list[int]] = {}
        for fact_id, event_id in await reader.execute(
            select(MemoryEvidenceModel.fact_id, MemoryEvidenceModel.event_id).order_by(
                MemoryEvidenceModel.event_id
            )
        ):
            evidence.setdefault(fact_id, []).append(event_id)
    return [
        {
            "id": row.id,
            "scope": row.scope_type,
            "person": row.canonical_subject_person_id,
            "space": row.canonical_subject_space_id,
            "visibility": row.visibility_type,
            "visible_to_person": row.canonical_visibility_person_id,
            "visible_in_space": row.canonical_visibility_space_id,
            "kind": row.kind,
            "content": row.content,
            "source": row.source_type,
            "authority": row.authority,
            "status": row.status,
            "supersedes": row.supersedes_id,
            "evidence": evidence.get(row.id, []),
        }
        for row in rows
    ]


async def _pending(scene: DistillScene) -> list[int]:
    async with scene.database.read_session() as reader:
        return list(
            await reader.scalars(
                text("SELECT fact_id FROM memory_distill_pending ORDER BY fact_id")
            )
        )


async def _private_episode(scene: DistillScene, who: str, said: str, content: str) -> int:
    event = await scene.event(f"private:{who}", who, said)
    return await scene.episode(
        f"episode-{event}", "self", content, visibility=f"private:{who}", evidence=(event,)
    )


async def _group_episode(
    scene: DistillScene, group: str, lines: list[tuple[str, str]], content: str
) -> int:
    events = [await scene.event(f"space:{group}", who, said) for who, said in lines]
    return await scene.episode(
        f"episode-{events[0]}", "self", content, visibility=f"space:{group}", evidence=tuple(events)
    )


async def _found(scene: DistillScene, who: str, query: str, group: str | None = None) -> str:
    replies, _turn = await scene.tool_turn(
        who, f"帮我找找 {query}", [("search_memory", {"query": query})], group=group
    )
    return json.dumps(replies[0], ensure_ascii=False)


RULE = "以后回我消息不要超过三句话"
SHORT = "要求回复他的消息不超过三句话"


# ------------------------------------------------------------------ D1 / D2 / D3
async def test_d1_private_rule_is_remembered_there_and_unseen_in_a_group(scene):
    await _private_episode(scene, "A", RULE, "他嫌我话多，定下以后每次回他不超过三句话。")
    scene.distill_responder = _writes(_preference(RULE, SHORT))
    run, page = await _night(scene, "d1-1")
    facts = await _written(scene)
    private = _payload(scene.distill_requests[0])

    # The same person speaks in a group the next day; that conversation has its own request.
    await _group_episode(scene, "G", [("A", "周末我们去爬山吧")], "他在群里约大家周末爬山。")
    scene.distill_responder = lambda request: NOTHING
    await _night(scene, "d1-2")
    group = _payload(scene.distill_requests[1])
    private_turn = await scene.turn("A", "早上好")
    group_turn = await scene.turn("A", "大家早上好", group="G")
    # Looking a person up on purpose follows the read contract; the private words stay hidden.
    in_private = await _found(scene, "A", "回复 三句话")
    in_group = await _found(scene, "B", "回复 三句话", group="G")

    assert run.status.value == "completed" and run.model_calls == 1
    assert private["conversation"] == "private" and group["conversation"] == "group"
    assert [(f["scope"], f["person"], f["kind"], f["content"]) for f in facts] == [
        ("person", scene.persons["A"], "preference", SHORT)
    ]
    assert (facts[0]["source"], facts[0]["authority"]) == ("automatic", "self_report")
    assert len(facts[0]["evidence"]) == 1
    assert SHORT in request_text(private_turn.requests[0]) and SHORT in in_private
    assert "三句话" not in request_text(group_turn.requests[0])
    assert "三句话" not in json.dumps(group, ensure_ascii=False)
    assert RULE not in in_group
    _artifact(
        scene,
        "D1",
        {
            "private_request": private,
            "group_request": group,
            "facts": facts,
            "clusters": [item.step for item in page.clusters],
            "shown_in_private_turn": True,
            "shown_in_group_turn": False,
        },
    )


async def test_d2_known_meaning_is_shown_and_no_episode_is_sent_twice(scene):
    await _private_episode(scene, "A", RULE, "他定下以后每次回他不超过三句话。")
    scene.distill_responder = _writes(_preference(RULE, SHORT))
    await _night(scene, "d2-1")
    second, second_page = await _night(scene, "d2-2")
    after_second = len(scene.distill_requests)

    again = "再说一遍，回我最多三句话"
    await _private_episode(scene, "A", again, "他又提醒我回他最多三句话。")

    def write_unless_known(request) -> str:
        payload = _payload(request)
        if any("三句话" in item["content"] for item in payload["memories"]):
            return NOTHING
        return _writes(_preference(again, "要求回他最多三句话"))(request)

    scene.distill_responder = write_unless_known
    await _night(scene, "d2-3")
    third = _payload(scene.distill_requests[-1])
    facts = await _written(scene)

    assert after_second == 1 and second.model_calls == 0 and second_page.clusters == ()
    assert len(scene.distill_requests) == 2
    assert [item["content"] for item in third["memories"]] == [SHORT]
    assert [item["content"] for item in third["earlier_episodes"]] == [
        "他定下以后每次回他不超过三句话。"
    ]
    assert len(third["new_episodes"]) == len(third["messages"]) == 1
    assert [(f["content"], f["status"]) for f in facts] == [(SHORT, "active")]
    assert await _pending(scene) == []
    _artifact(scene, "D2", {"third_request": third, "facts": facts})


async def test_d3_changed_rule_becomes_a_new_version_and_can_be_rolled_back(scene):
    service = scene.dream().service
    # A result that only added a fact is undone like any other Dream operation.
    await _private_episode(scene, "B", "我对芒果过敏", "他说自己芒果过敏。")
    scene.distill_responder = _writes(_preference("芒果过敏", "对芒果过敏"))
    added, _page = await _night(scene, "d3-0")
    assert await service.rollback_run(added.public_id) == 1
    (removed,) = await _written(scene)
    assert (removed["content"], removed["status"]) == ("对芒果过敏", "invalidated")

    await _private_episode(scene, "A", RULE, "他定下以后每次回他不超过三句话。")
    scene.distill_responder = _writes(_preference(RULE, SHORT))
    await _night(scene, "d3-1")
    changed = "三句话太少了，改成五句话以内"
    longer = "要求回复他的消息不超过五句话"
    await _private_episode(scene, "A", changed, "他把限制放宽到五句话。")
    scene.distill_responder = _writes(_preference(changed, longer, updates=SHORT))
    run, page = await _night(scene, "d3-2")
    facts = await _written(scene, after=removed["id"])
    async with scene.database.read_session() as reader:
        receipts = [
            dict(row)
            for row in (
                await reader.execute(
                    select(
                        MemoryMutationReceiptModel.applied_operation,
                        MemoryMutationReceiptModel.old_fact_id,
                        MemoryMutationReceiptModel.new_fact_id,
                        MemoryMutationReceiptModel.decision_actor_type,
                    )
                    .where(MemoryMutationReceiptModel.new_fact_id.in_([f["id"] for f in facts]))
                    .order_by(MemoryMutationReceiptModel.id)
                )
            ).mappings()
        ]

    assert [(f["content"], f["status"]) for f in facts] == [
        (SHORT, "superseded"),
        (longer, "active"),
    ]
    old, new = facts
    assert new["supersedes"] == old["id"]
    assert set(old["evidence"]) < set(new["evidence"]) and len(new["evidence"]) == 2
    (operation,) = page.operations
    assert operation.source_fact_ids == (old["id"],) and operation.output_fact_id == new["id"]
    assert [(r["old_fact_id"], r["new_fact_id"]) for r in receipts] == [
        (None, old["id"]),
        (old["id"], new["id"]),
    ]

    assert await service.rollback_run(run.public_id) == 1
    undone = await _written(scene, after=removed["id"])
    assert [(f["content"], f["status"]) for f in undone] == [
        (SHORT, "active"),
        (longer, "invalidated"),
    ]
    assert await _pending(scene) == []
    _artifact(
        scene,
        "D3",
        {"facts": facts, "receipts": receipts, "after_rollback": undone, "added": removed},
    )


# ------------------------------------------------------------------ D4 / D5 / D6
async def test_d4_only_a_persons_own_words_become_their_fact(scene):
    lines = [("A", "我下个月搬去苏州"), ("B", "A 特别怕猫，我是素食者")]
    await _group_episode(scene, "G", lines, "聊到搬家，B 说 A 怕猫，还说自己吃素。")

    def respond(request) -> str:
        payload = _payload(request)
        a, b = _said_by(payload, "搬去苏州"), _said_by(payload, "特别怕猫")
        his, hers = _event_ref(payload, "搬去苏州"), _event_ref(payload, "特别怕猫")

        def fact(subject: str, content: str, *evidence: str) -> dict[str, Any]:
            return {
                "subject": subject,
                "kind": "fact",
                "content": content,
                "evidence": list(evidence),
            }

        return json.dumps(
            {
                "memories": [
                    fact(a, "怕猫", hers),
                    fact(b, "下个月搬去苏州", his),
                    fact(b, "是素食者", hers),
                    fact(a, "下个月搬去苏州", his, hers),
                ]
            },
            ensure_ascii=False,
        )

    scene.distill_responder = respond
    await _night(scene, "d4")
    payload = _payload(scene.distill_requests[0])
    facts = await _written(scene)

    assert [item["name"] for item in payload["people"]] == ["person-A", "person-B"] or len(
        payload["people"]
    ) == 2
    assert sorted((f["person"], f["content"]) for f in facts) == sorted(
        [(scene.persons["B"], "是素食者"), (scene.persons["A"], "下个月搬去苏州")]
    )
    # The other person's message does not even remain as evidence.
    assert all(len(f["evidence"]) == 1 and f["authority"] == "self_report" for f in facts)
    _artifact(scene, "D4", {"request": payload, "facts": facts})


async def test_d5_invented_aliases_drop_only_their_own_result(scene):
    await _private_episode(scene, "A", RULE, "他定下以后每次回他不超过三句话。")

    def respond(request) -> str:
        payload = _payload(request)
        good = _preference(RULE, SHORT)(payload)
        return json.dumps(
            {
                "memories": [
                    {**good, "content": "编出来的事件", "evidence": ["event_9"]},
                    {**good, "content": "编出来的人", "subject": "person_9"},
                    {**good, "content": "编出来的记忆", "updates": "memory_9"},
                    {**good, "content": "没有出处", "evidence": []},
                    good,
                ]
            },
            ensure_ascii=False,
        )

    scene.distill_responder = respond
    run, page = await _night(scene, "d5")
    facts = await _written(scene)

    assert run.status.value == "completed" and run.model_calls == 1
    assert [f["content"] for f in facts] == [SHORT]
    assert len(page.operations) == 1 and await _pending(scene) == []
    _artifact(scene, "D5", {"facts": facts, "model_calls": run.model_calls})


async def test_d6_explicit_pinned_and_public_facts_are_not_rewritten(scene):
    asked = await scene.event("private:A", "A", "记住，我对花生过敏")
    explicit = await scene.fact("allergy", "A", "对花生过敏", evidence=(asked,), **EXPLICIT)
    met = await scene.event("space:G", "A", "本群周五聚餐，我住在杭州")
    pinned = await scene.fact("dinner", "G", "每周五聚餐", evidence=(met,))
    public = await scene.fact("city", "A", "住在杭州", evidence=(met,))
    await scene.write_set("G", [pinned], source="owner")
    before = await _written(scene)

    said = "花生其实能吃，我已经搬去苏州了"
    await _private_episode(scene, "A", said, "他说花生能吃，也搬了家。")
    await _group_episode(scene, "G", [("B", "以后改成周六聚餐")], "群里说聚餐改到周六。")

    def respond(request) -> str:
        payload = _payload(request)
        quote = said if payload["conversation"] == "private" else "周六聚餐"
        return json.dumps(
            {
                "memories": [
                    {
                        "subject": item["subject"],
                        "kind": item["kind"],
                        "content": f"改写：{item['content']}",
                        "evidence": [_event_ref(payload, quote)],
                        "updates": item["ref"],
                    }
                    for item in payload["memories"]
                ]
            },
            ensure_ascii=False,
        )

    scene.distill_responder = respond
    run, _page = await _night(scene, "d6")
    after = await _written(scene)
    shown = {
        _payload(request)["conversation"]: {
            item["content"]: item.get("locked", False) for item in _payload(request)["memories"]
        }
        for request in scene.distill_requests
    }

    assert run.status.value == "completed"
    assert shown["private"] == {"对花生过敏": True, "住在杭州": True}
    assert shown["group"] == {"每周五聚餐": True}
    assert after == before and {f["id"] for f in after} == {explicit, pinned, public}
    _artifact(scene, "D6", {"shown_locked": shown, "facts": after})


# ------------------------------------------------------------------------- D7 / D14
class _Topics:
    """Fake embedding: texts that share a listed topic word are close, others are not."""

    # (word, topic axis, distance inside the topic)
    WORDS = (
        ("乌龙", 0, 0.0),
        ("绿茶", 0, 0.8),
        ("跑步", 1, 0.0),
        ("慢跑", 1, 0.2),
        ("三句话", 2, 0.0),
        ("三句", 2, 0.1),
        ("吉他", 3, 0.0),
    )

    def __new__(cls):
        from yuki.memory.embedding.fake import FakeEmbeddingProvider
        from yuki.memory.embedding.models import EmbeddingVector

        class Provider(FakeEmbeddingProvider):
            def _vector(self, text: str) -> EmbeddingVector:
                values = [0.0] * 256
                for word, axis, distance in cls.WORDS:
                    if word in text:
                        values[axis] = 1.0
                        values[axis + 100] = distance
                        break
                else:
                    values[200] = 1.0
                return EmbeddingVector(values=tuple(values), dimensions=256)

        return Provider(dimensions=256)


async def _with_vectors(scene: DistillScene):
    from types import SimpleNamespace

    from yuki.memory.embedding.worker import MemoryEmbeddingWorker

    provider = _Topics()
    repository, service, worker = await _scheduled_dream(scene, provider)
    # The container runs this worker beside Dream; here Dream drains it when it needs to.
    service._embeddings.worker = MemoryEmbeddingWorker(
        provider=provider,
        jobs=service._embeddings.jobs,
        interval_seconds=1,
        claim_limit=20,
        retry_initial_seconds=1,
    )
    return SimpleNamespace(repository=repository, service=service, worker=worker)


async def test_d7_new_fact_joins_the_same_nights_consolidation(scene):
    earlier = await scene.event("private:A", "A", "回我三句就好")
    known = await scene.fact("known", "A", "希望回复三句以内", evidence=(earlier,), **PREFERENCE)
    await _private_episode(scene, "A", RULE, "他定下以后每次回他不超过三句话。")
    scene.distill_responder = _writes(_preference(RULE, SHORT))

    def merge(request) -> str:
        rows = {row["content"]: row["ref"] for row in _refs(_payload(request))}
        if SHORT not in rows:
            return _keep_all(request)
        return json.dumps(
            {
                "actions": [
                    {
                        "operation": "merge",
                        "source_refs": sorted(rows.values()),
                        "anchor_ref": rows[SHORT],
                    }
                ]
            }
        )

    scene.dream_responder = merge
    run, page = await _night(scene, "d7", await _with_vectors(scene))
    facts = await _written(scene)

    assert [item.step for item in page.clusters] == ["distill", "organize"]
    assert run.status.value == "completed" and run.model_calls == 2
    assert {f["content"]: f["status"] for f in facts} == {
        "希望回复三句以内": "superseded",
        SHORT: "active",
    }
    _artifact(
        scene,
        "D7",
        {
            "facts": facts,
            "clusters": [
                {"step": item.step, "facts": len(item.fact_ids), "known": known in item.fact_ids}
                for item in page.clusters
            ],
        },
    )


async def test_d14_most_similar_facts_come_first_and_lone_facts_cost_nothing(scene):
    texts = ["爱喝乌龙茶", "爱喝绿茶", "学吉他", "每天早上跑步", "坚持慢跑"]
    ids = {}
    for content in texts:
        event = await scene.event("private:A", "A", content)
        ids[content] = await scene.fact(content, "A", content, evidence=(event,))
    dream = await _with_vectors(scene)
    scene.dream_responder = _keep_all
    health = (await dream.worker.health()).unreviewed_facts
    run, page = await _night(scene, "d14-1", dream)
    again, _page = await _night(scene, "d14-2", dream)

    labels = {fact_id: content for content, fact_id in ids.items()}
    clusters = [[labels[i] for i in item.fact_ids] for item in page.clusters]
    assert clusters == [["每天早上跑步", "坚持慢跑"], ["爱喝乌龙茶", "爱喝绿茶"]]
    assert run.statistics.isolated_facts == 1 and run.model_calls == 2
    # The lone fact was compared with everything; it is reviewed until something resembles it.
    assert health == 5 and (await dream.worker.health()).unreviewed_facts == 0
    assert again.model_calls == 0
    _artifact(scene, "D14", {"clusters": clusters, "isolated": 1, "model_calls": 2})


# ------------------------------------------------------------------------------ D8
async def test_d8_failure_and_crash_neither_lose_nor_repeat(scene, monkeypatch):
    episode = await _private_episode(scene, "A", RULE, "他定下以后每次回他不超过三句话。")
    dream = scene.dream()

    def broken(request) -> str:
        raise RuntimeError("provider unavailable")

    scene.distill_responder = broken
    failed, _page = await _night(scene, "d8-1")
    assert failed.status.value == "partial_failed"
    assert await _pending(scene) == [episode] and await _written(scene) == []

    # The process dies after the output was paid for and stored, before it was written.
    scene.distill_responder = _writes(_preference(RULE, SHORT))
    distiller = dream.service._distiller
    commit = distiller.commit

    async def killed(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(distiller, "commit", killed)
    paid_before = len(scene.distill_requests)
    run = await dream.service.plan_incremental(scheduled_slot="d8-2")
    with pytest.raises(asyncio.CancelledError):
        await dream.worker._drain_active()
    assert len(scene.distill_requests) == paid_before + 1 and await _written(scene) == []

    # It dies again right after the write, before the cluster is marked done.
    monkeypatch.setattr(distiller, "commit", commit)
    finish = dream.repository.finish_cluster
    monkeypatch.setattr(dream.repository, "finish_cluster", killed)
    await dream.repository.reset_processing_after_restart()
    with pytest.raises(asyncio.CancelledError):
        await dream.worker._drain_active()
    written = await _written(scene)
    assert [f["content"] for f in written] == [SHORT]

    monkeypatch.setattr(dream.repository, "finish_cluster", finish)
    await dream.repository.reset_processing_after_restart()
    await dream.worker._drain_active()
    recovered = await dream.repository.get_run(run.public_id)
    repeated, _page = await _night(scene, "d8-3")

    assert recovered.status.value == "completed"
    assert len(scene.distill_requests) == paid_before + 1
    assert repeated.model_calls == 0 and await _written(scene) == written
    assert await _pending(scene) == []
    _artifact(
        scene,
        "D8",
        {
            "first_night": failed.status.value,
            "paid_requests_for_one_output": 1,
            "facts": written,
            "recovered": recovered.status.value,
        },
    )


# ----------------------------------------------------------------------- D9 / D10 / D11
async def test_d9_conversations_beyond_the_budget_wait_for_the_next_night(database, tmp_path):
    scene = await _build(
        database,
        tmp_path,
        memory_dream_max_clusters_per_run=2,
        memory_dream_max_model_calls_per_run=2,
    )
    first = await _private_episode(scene, "A", "我是 A 的私聊", "A 的私聊经历。")
    second = await _group_episode(scene, "G", [("B", "这里是 G 群")], "G 群的经历。")
    third = await _group_episode(scene, "H", [("C", "这里是 H 群")], "H 群的经历。")
    scene.distill_responder = lambda request: NOTHING
    night, _page = await _night(scene, "d9-1")
    waiting = await _pending(scene)
    await _night(scene, "d9-2")
    contents = [
        [item["content"] for item in _payload(request)["new_episodes"]]
        for request in scene.distill_requests
    ]

    assert night.model_calls == 2 and first < second < third
    assert waiting == [third] and await _pending(scene) == []
    assert contents == [["A 的私聊经历。"], ["G 群的经历。"], ["H 群的经历。"]]
    _artifact(scene, "D9", {"requests": contents, "waiting_after_first_night": len(waiting)})


async def test_d10_request_size_is_bounded_and_the_rest_gets_another(database, tmp_path):
    maximum = 4000
    scene = await _build(database, tmp_path, memory_dream_max_input_characters=maximum)
    for index in range(30):
        event = await scene.event("private:A", "A", f"第 {index} 件老事 " + "乌龙茶" * 20)
        await scene.fact(f"old-{index}", "A", f"老事 {index} " + "乌龙茶" * 20, evidence=(event,))
    episodes = [
        await _private_episode(
            scene, "A", f"经历 {index} " + '说"了\n很多' * 300, f"第 {index} 段经历。"
        )
        for index in range(4)
    ]
    scene.distill_responder = lambda request: NOTHING
    run, _page = await _night(scene, "d10")
    payloads = [_payload(request) for request in scene.distill_requests]
    sizes = [len(request.messages[-1].content) for request in scene.distill_requests]
    sent = [item["content"] for payload in payloads for item in payload["new_episodes"]]

    assert max(sizes) <= maximum
    assert sent == [f"第 {index} 段经历。" for index in range(4)]
    assert run.statistics.distill_clusters == len(payloads)
    assert len(episodes) == 4 and await _pending(scene) == []
    assert all(0 < len(payload["memories"]) < 30 for payload in payloads)
    _artifact(
        scene,
        "D10",
        {
            "maximum": maximum,
            "characters": sizes,
            "new_episodes": [len(payload["new_episodes"]) for payload in payloads],
            "memories": [len(payload["memories"]) for payload in payloads],
        },
    )


# ----------------------------------------------------------------- D21 / D22 / D23 / D24
ONE_AT_A_TIME = {"memory_dream_max_input_characters": 2000}


async def _busy(scene: DistillScene, who: str, count: int) -> list[int]:
    """Episodes of one private chat; ``ONE_AT_A_TIME`` leaves room for one in a request."""
    ids = []
    for index in range(count):
        said = [f"{who} 说的第 {index} 件事 {part} " + "很多" * 300 for part in range(4)]
        events = [await scene.event(f"private:{who}", who, line) for line in said]
        ids.append(
            await scene.episode(
                f"episode-{events[0]}",
                "self",
                f"{who}{index}",
                visibility=f"private:{who}",
                evidence=tuple(events),
            )
        )
    return ids


def _read(scene: DistillScene) -> list[list[str]]:
    return [
        [item["content"] for item in _payload(request)["new_episodes"]]
        for request in scene.distill_requests
    ]


async def test_d21_a_busy_conversation_is_read_to_the_end_in_one_night(database, tmp_path):
    scene = await _build(database, tmp_path, **ONE_AT_A_TIME)
    await _busy(scene, "A", 4)
    await _group_episode(scene, "G", [("B", "这里是 G 群")], "G 群的经历。")

    def respond(request) -> str:
        payload = _payload(request)
        if payload["conversation"] == "private" and not payload["memories"]:
            return _writes(_preference("第 0 件事 0", SHORT))(request)
        return NOTHING

    scene.distill_responder = respond
    run, page = await _night(scene, "d21")
    known = [[row["content"] for row in _payload(r)["memories"]] for r in scene.distill_requests]
    again, _page = await _night(scene, "d21-next")

    assert _read(scene) == [["A0"], ["G 群的经历。"], ["A1"], ["A2"], ["A3"]]
    assert known == [[], [], [SHORT], [SHORT], [SHORT]]
    reading = [item.status.value for item in page.clusters if item.step == "distill"]
    assert reading == ["completed"] * 5 and await _pending(scene) == []
    assert run.statistics.distill_clusters == 5 and run.organize_planned
    assert [f["content"] for f in await _written(scene)] == [SHORT]
    assert again.statistics.distill_clusters == 0
    _artifact(
        scene,
        "D21",
        {
            "requests": _read(scene)[:5],
            "memories_shown": known,
            "reading": reading,
        },
    )


async def test_d22_reading_on_stays_within_the_nights_limit(database, tmp_path):
    scene = await _build(
        database,
        tmp_path,
        **ONE_AT_A_TIME,
        memory_dream_max_clusters_per_run=3,
        memory_dream_max_model_calls_per_run=3,
    )
    busy = await _busy(scene, "A", 4)
    await _group_episode(scene, "G", [("B", "这里是 G 群")], "G 群的经历。")
    scene.distill_responder = lambda request: NOTHING
    first, _page = await _night(scene, "d22-1")
    waiting = await _pending(scene)
    second, _page = await _night(scene, "d22-2")

    assert first.model_calls == 3 and waiting == busy[2:]
    assert second.model_calls == 2 and await _pending(scene) == []
    assert _read(scene) == [["A0"], ["G 群的经历。"], ["A1"], ["A2"], ["A3"]]
    _artifact(scene, "D22", {"limit": 3, "requests": _read(scene), "waiting": len(waiting)})


async def test_d23_a_failing_conversation_is_asked_once_a_night(database, tmp_path):
    scene = await _build(database, tmp_path, **ONE_AT_A_TIME)
    failing = await _busy(scene, "A", 2)
    await _busy(scene, "B", 3)
    asked = []

    def respond(request) -> str:
        (episode,) = _payload(request)["new_episodes"]
        asked.append(episode["content"])
        if episode["content"].startswith("A"):
            raise RuntimeError("provider unavailable")
        return NOTHING

    scene.distill_responder = respond
    run, page = await _night(scene, "d23")

    assert asked == ["A0", "B0", "B1", "B2"]
    assert await _pending(scene) == failing and run.status.value == "partial_failed"
    _artifact(
        scene, "D23", {"asked": asked, "clusters": [item.status.value for item in page.clusters]}
    )


async def test_d24_a_restart_between_two_requests_goes_on_where_it_was(
    database, tmp_path, monkeypatch
):
    scene = await _build(database, tmp_path, **ONE_AT_A_TIME)
    await _busy(scene, "A", 3)
    scene.distill_responder, scene.dream_responder = lambda request: NOTHING, _keep_all
    dream = scene.dream()
    claim = dream.repository.claim_next_cluster
    claims = 0

    async def dies_before_the_second(public_id: str):
        nonlocal claims
        claims += 1
        if claims == 2:
            raise asyncio.CancelledError
        return await claim(public_id)

    monkeypatch.setattr(dream.repository, "claim_next_cluster", dies_before_the_second)
    run = await dream.service.plan_incremental(scheduled_slot="d24")
    with pytest.raises(asyncio.CancelledError):
        await dream.worker._drain_active()
    before = _read(scene)
    await dream.repository.reset_processing_after_restart()
    await dream.worker._drain_active()
    finished = await dream.repository.get_run(run.public_id)

    assert before == [["A0"]] and _read(scene) == [["A0"], ["A1"], ["A2"]]
    assert finished.status.value == "completed"
    assert finished.statistics.distill_clusters == 3
    assert await _pending(scene) == []
    _artifact(scene, "D24", {"before_restart": before, "requests": _read(scene)})


async def test_d11_episodes_without_a_persons_words_close_without_a_request(scene):
    row = (
        await seed_scoped_event(
            scene.harness.scoped_events,
            scope=ConversationScope.private(BOT, QQ["A"]),
            origin_key="d11-own",
            sender_user_id=BOT,
            direction="outbound",
            content="我自己整理了一下笔记",
        )
    ).event
    await scene.episode("own", "self", "我整理了笔记。", visibility="private:A", evidence=(row.id,))
    run, page = await _night(scene, "d11")

    assert run.status.value == "completed" and run.model_calls == 0
    assert scene.distill_requests == [] and await _pending(scene) == []
    _artifact(
        scene,
        "D11",
        {"clusters": [item.status.value for item in page.clusters], "model_calls": 0},
    )


# ----------------------------------------------------------------------------- D12 / D13
async def test_d12_group_and_character_facts_stay_where_they_were_learned(scene):
    lines = [("B", "我是这个群的管理员，群里不许发广告"), ("A", "Yuki 你总是先讲笑话")]
    await _group_episode(scene, "G", lines, "群里定规矩，也说我爱讲笑话。")
    await _private_episode(scene, "A", "你每次都先问我睡得好不好", "他说我总先问他睡得好不好。")

    def respond(request) -> str:
        payload = _payload(request)
        if payload["conversation"] == "private":
            items = [("self", "我总会先问他睡得好不好", "睡得好不好", {})]
        else:
            items = [
                ("group", "群里不许发广告", "不许发广告", {}),
                (_said_by(payload, "管理员"), "是群管理员", "管理员", {"this_group_only": True}),
                ("self", "我习惯先讲笑话", "先讲笑话", {}),
            ]
        return json.dumps(
            {
                "memories": [
                    {
                        "subject": subject,
                        "kind": "fact",
                        "content": content,
                        "evidence": [_event_ref(payload, quote)],
                        **extra,
                    }
                    for subject, content, quote, extra in items
                ]
            },
            ensure_ascii=False,
        )

    scene.distill_responder = respond
    await _night(scene, "d12")
    facts = {f["content"]: f for f in await _written(scene)}
    # H and B's private chat; what is known about G itself follows the shared-group contract.
    elsewhere = (
        await _found(scene, "C", "我习惯先讲笑话 睡得好不好", group="H"),
        await _found(scene, "B", "我习惯先讲笑话 睡得好不好"),
    )

    assert {
        content: (
            f["scope"],
            f["person"],
            f["space"],
            f["visible_to_person"],
            f["visible_in_space"],
        )
        for content, f in facts.items()
    } == {
        "群里不许发广告": ("group", None, scene.spaces["G"], None, None),
        "是群管理员": ("person_group", scene.persons["B"], scene.spaces["G"], None, None),
        "我习惯先讲笑话": ("self", None, None, None, scene.spaces["G"]),
        "我总会先问他睡得好不好": ("self", None, None, scene.persons["A"], None),
    }
    own = [content for content, f in facts.items() if f["scope"] == "self"]
    assert not [content for content in own if any(content in reply for reply in elsewhere)]
    _artifact(scene, "D12", {"facts": sorted(facts.values(), key=lambda f: f["content"])})


async def test_d13_corrected_episode_uses_its_new_text_and_retracted_one_is_skipped(scene):
    corrected = await _private_episode(scene, "A", "我在学吉他", "他在学钢琴。")
    retracted = await _private_episode(scene, "A", "刚才那段别记", "他说了件不该记的事。")
    memories = scene.chat._memories
    version = await memories.correct_fact(corrected, content="他在学吉他。", actor_user_id=QQ["A"])
    assert await memories.invalidate_fact(
        retracted, reason=MemoryInvalidationReason.USER_RETRACTED, actor_user_id=QQ["A"]
    )
    scene.distill_responder = lambda request: NOTHING
    await _night(scene, "d13")
    (request,) = scene.distill_requests
    shown = [item["content"] for item in _payload(request)["new_episodes"]]

    assert version is not None and shown == ["他在学吉他。"]
    _artifact(scene, "D13", {"new_episodes": shown})


# ------------------------------------------------------------------------------ D15
async def test_d15_merge_keeps_the_fuller_text_the_model_chose(scene):
    short, full = "喜欢乌龙茶", "喜欢乌龙茶，尤其是下午泡一壶热的，不加糖"
    first = await scene.event("private:A", "A", "我喜欢乌龙茶", key="first")
    second = await scene.event("private:A", "A", "下午泡一壶热乌龙，不加糖", key="second")
    older = await scene.fact("older", "A", short, evidence=(first,), **PREFERENCE)
    newer = await scene.fact("newer", "A", full, evidence=(second,), **PREFERENCE)

    def merge(request) -> str:
        rows = {row["content"]: row["ref"] for row in _refs(_payload(request))}
        return json.dumps(
            {
                "actions": [
                    {
                        "operation": "merge",
                        "source_refs": [rows[short], rows[full]],
                        "anchor_ref": rows[full],
                    }
                ]
            }
        )

    scene.dream_responder = merge
    await scene.dream_run(clusters=(("older", "newer"),))
    facts = await _written(scene)

    assert [(f["id"], f["status"]) for f in facts] == [(older, "superseded"), (newer, "active")]
    assert facts[1]["content"] == full and facts[1]["evidence"] == [first, second]
    _artifact(scene, "D15", {"facts": facts})


# ------------------------------------------------------------------------------ D16
async def test_d16_chat_reflection_and_dream_carry_a_rule_into_memory(scene):
    turn = await scene.turn("A", RULE)
    episodes = await scene.reflect(
        {
            "private:A": [
                {"title": "定下回复长度", "content": "他定下回他不超过三句话。", "cites": [RULE]}
            ]
        }
    )
    pending = await _pending(scene)
    scene.distill_responder = _writes(_preference(RULE, SHORT))
    run, _page = await _night(scene, "d16")
    found = await _found(scene, "A", "回复 三句话")
    async with scene.database.read_session() as reader:
        tables = set(await reader.scalars(text("SELECT name FROM sqlite_master")))

    assert len(turn.requests) == 1 and pending == episodes["private:A"]
    assert run.status.value == "completed" and SHORT in found
    assert "memory_jobs" not in tables
    _artifact(
        scene,
        "D16",
        {"facts": await _written(scene), "requests_per_turn": len(turn.requests), "found": True},
    )


# ------------------------------------------------------------------------------ D17
async def test_d17_planning_and_input_use_indexes(scene):
    await _group_episode(scene, "G", [("A", RULE), ("B", "收到")], "他在群里定下规矩。")
    scene.distill_responder = _writes(_preference(RULE, SHORT))
    statements: list[tuple[str, Any]] = []

    def record(_conn, _cursor, statement, parameters, _context, _many) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append((statement, parameters))

    engine = scene.database.engine.sync_engine
    dream = scene.dream()
    cluster_input = dream.service._distiller.input
    seen: list[tuple[str, Any]] = []

    async def recorded(cluster):
        sa_event.listen(engine, "before_cursor_execute", record)
        try:
            return await cluster_input(cluster)
        finally:
            sa_event.remove(engine, "before_cursor_execute", record)
            seen.extend(statements)

    dream.service._distiller.input = recorded
    await _night(scene, "d17")
    plans = {}
    async with scene.database.read_session() as reader:
        connection = await reader.connection()
        for statement, parameters in seen:
            rows = await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
            plans[" ".join(statement.split())[:120]] = [row[-1] for row in rows]
    scans = sorted(
        {
            step
            for steps in plans.values()
            for step in steps
            if step.startswith("SCAN")
            and any(name in step for name in ("memory_facts", "chat_events", "memory_evidence"))
        }
    )

    assert len(seen) < 25 and scans == []
    _artifact(scene, "D17", {"queries": len(seen), "scans": scans})
    async with scene.database.read_session() as reader:
        operations = await reader.scalars(select(MemoryDreamOperationModel.operation_type))
        assert list(operations) == ["synthesize"]


# ------------------------------------------------------------------------------ D18
async def test_d18_forgetting_a_person_removes_queue_and_paid_output(scene):
    await _group_episode(scene, "G", [("B", "我对芒果过敏")], "聊到过敏。")
    scene.distill_responder = _writes(_preference("芒果过敏", "对芒果过敏"))
    await _night(scene, "d18")
    unread = await _private_episode(scene, "B", "我下个月搬家", "他说下个月搬家。")

    async def left() -> dict[str, int]:
        async with scene.database.read_session() as reader:
            return {
                "facts": await reader.scalar(
                    text("SELECT count(*) FROM memory_facts WHERE content = '对芒果过敏'")
                ),
                "paid_outputs": await reader.scalar(
                    text(
                        "SELECT count(*) FROM memory_dream_cluster_previews "
                        "WHERE proposal_json LIKE '%对芒果过敏%'"
                    )
                ),
                "unread": len(await _pending(scene)),
            }

    before = await left()
    people = PeopleRepository(scene.database)
    assert await people.delete_person_id(scene.persons["B"], NO_NATIVE_TASKS)
    after = await left()

    assert before == {"facts": 1, "paid_outputs": 1, "unread": 1} and unread
    assert after == {"facts": 0, "paid_outputs": 0, "unread": 0}
    _artifact(scene, "D18", {"before": before, "after": after})


# ----------------------------------------------------------------------- D19 / D20
TEAS = ["爱喝乌龙茶", "爱喝绿茶", "乌龙茶要热的"]
RUNS = ["每天早上跑步", "坚持慢跑"]


async def _two_groups(scene: DistillScene):
    ids = {}
    for content in (*TEAS, *RUNS):
        event = await scene.event("private:A", "A", content)
        ids[content] = await scene.fact(content, "A", content, evidence=(event,))
    return ids, await _with_vectors(scene)


def _with_invented_alias(request) -> str:
    """Merges two of the three and keeps the last together with a memory that does not exist."""
    rows = {row["content"]: row["ref"] for row in _refs(_payload(request))}
    if TEAS[0] not in rows:
        return _keep_all(request)
    oolong, green, hot = (rows[content] for content in TEAS)
    return json.dumps(
        {
            "actions": [
                {"operation": "keep", "source_refs": [hot, "memory3_placeholder"]},
                {"operation": "merge", "source_refs": [oolong, green], "anchor_ref": oolong},
            ]
        }
    )


async def test_d19_an_invented_alias_drops_only_its_own_action(scene, monkeypatch):
    ids, dream = await _two_groups(scene)
    scene.dream_responder = _with_invented_alias

    # The process dies once the first output is stored, before anything is written.
    async def killed(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError

    prepare_write = dream.service._facts.prepare_write
    monkeypatch.setattr(dream.service._facts, "prepare_write", killed)
    run = await dream.service.plan_incremental(scheduled_slot="d19-1")
    with pytest.raises(asyncio.CancelledError):
        await dream.worker._drain_active()
    monkeypatch.setattr(dream.service._facts, "prepare_write", prepare_write)
    await dream.repository.reset_processing_after_restart()
    await dream.worker._drain_active()

    finished = await dream.repository.get_run(run.public_id)
    page = await dream.repository.run_page(run.public_id, page_size=50)
    status = {fact["content"]: fact["status"] for fact in await _written(scene)}

    assert finished.status.value == "completed"
    assert finished.model_calls == len(scene.dream_requests) == 2
    assert [(item.status.value, item.operation_count) for item in page.clusters] == [
        ("completed", 1),
        ("completed", 1),
    ]
    assert status == {
        TEAS[0]: "active",
        TEAS[1]: "superseded",
        TEAS[2]: "active",
        RUNS[0]: "active",
        RUNS[1]: "active",
    }
    assert not await dream.repository.slot_unavailable("d19-2")
    _artifact(scene, "D19", {"facts": status, "model_calls": 2, "groups": len(ids) - 3})


async def test_d20_an_unforeseen_error_ends_with_its_own_group(scene, monkeypatch):
    _ids, dream = await _two_groups(scene)
    scene.dream_responder = _keep_all
    prepare = dream.service._mutations.prepare_dream_evidence
    failures = iter([KeyError("unforeseen")])

    async def fails_once(*args: Any, **kwargs: Any) -> Any:
        if (error := next(failures, None)) is not None:
            raise error
        return await prepare(*args, **kwargs)

    monkeypatch.setattr(dream.service._mutations, "prepare_dream_evidence", fails_once)
    first, page = await _night(scene, "d20-1", dream)
    second, retried = await _night(scene, "d20-2", dream)

    async with scene.database.read_session() as reader:
        published = await reader.scalar(
            text("SELECT published_at FROM memory_dream_runs WHERE public_id = :run"),
            {"run": first.public_id},
        )

    assert first.status.value == "partial_failed" and published is not None
    assert [(item.status.value, item.error_category) for item in page.clusters] == [
        ("failed", "KeyError"),
        ("completed", None),
    ]
    # Only the failed group is looked at again.
    assert second.status.value == "completed"
    assert [item.fact_ids for item in retried.clusters] == [page.clusters[0].fact_ids]
    _artifact(
        scene,
        "D20",
        {
            "first_night": [item.status.value for item in page.clusters],
            "second_night": [item.status.value for item in retried.clusters],
        },
    )


@pytest.mark.parametrize("length", [20, 1000, 1600, 2100])
async def test_d25_only_complete_episodes_are_settled(database, tmp_path, length):
    """A partial first row must not consume B's room, hide evidence or lose its own mark."""
    scene = await _build(database, tmp_path, **ONE_AT_A_TIME)
    events = [await scene.event("private:A", "A", str(index) * 300) for index in range(3)]
    old = await scene.event("private:A", "A", "之前讨论的安排")
    await scene.fact("old", "A", "老" * 700, evidence=(old,))
    first = await scene.episode(
        "first", "self", "甲" * length, visibility="private:A", evidence=tuple(events)
    )
    second = await _private_episode(scene, "A", "之后的一次", "乙")
    scene.distill_responder = lambda _: NOTHING
    await _night(scene, "d25")
    bodies = [_payload(request) for request in scene.distill_requests]
    for request, body in zip(scene.distill_requests, bodies, strict=True):
        assert len(request.messages[-1].content) <= 2000
        assert body["new_episodes"]
        for item in body["new_episodes"]:
            assert len(item["messages"]) == (1 if item["content"] == "乙" else 3)
    waiting = await _pending(scene)
    assert waiting == ([] if length == 20 else [first])
    assert second not in waiting
    if waiting:
        assert _read(scene) == [["乙"]]
        await _night(scene, "d25-unchanged")
        assert _read(scene) == [["乙"]]
        scene.dream().service._distiller._settings = scene.settings.model_copy(
            update={"memory_dream_max_input_characters": 5000}
        )
        await _night(scene, "d25-large")
        assert _read(scene) == [["乙"], ["甲" * length]]
        assert len(_payload(scene.distill_requests[-1])["messages"]) == 3
        assert await _pending(scene) == []
    _artifact(
        scene, f"D25-{length}", {"initial": bodies, "pending": waiting, "final": _read(scene)}
    )
