"""Published prefix vs. immediate reads, including no prior Dream and late delivery."""

from hashlib import sha256

from tests.support.memory_episode_scene import EpisodeScene
from tests.support.memory_resident_scene import system_text

from yuki.memory.dream.repository import DreamRepository
from yuki.memory.enums import MemoryAuthority, MemoryInvalidationReason, MemorySourceType
from yuki.memory.resident import ResidentMemory


def digest(turn):
    return sha256(system_text(turn.requests[0]).encode()).hexdigest()


async def test_daytime_save_search_then_dream_across_activations(database, tmp_path):
    scene = await EpisodeScene(database, tmp_path).build()
    first = await scene.turn("A", "选校的表格发你了")
    target = {"person_id": scene.persons["A"]}
    content = "评估表只看秋季入学的项目"
    replies, saving = await scene.tool_turn(
        "A",
        "记一下，秋季入学就行",
        [("save_memory", {"content": content, "target": target, "user_requested": True})],
    )
    assert replies[0]["applied"]
    fact = replies[0]["fact_id"]
    assert all(system_text(req) == system_text(first.requests[0]) for req in saving.requests)
    follow = await scene.turn("A", "是的")
    reads, lookup = await scene.tool_turn(
        "A", "我说的是哪个学期？", [("search_memory", {"fact_id": fact})]
    )
    assert reads[0]["memories"][0]["content"] == content
    assert all(digest(t) == digest(first) for t in (saving, follow, lookup))
    assert content not in follow.current
    active = await scene.stuck_run()
    running = await scene.turn("A", "先不用整理")
    assert digest(running) == digest(first)
    await scene.dream().worker._drain_active()
    after = await scene.turn("A", "睡醒了？")
    assert fact in after.fact_ids and content in after.segment
    assert digest(after) != digest(first)
    assert (
        await ResidentMemory(database).render_conversation(scene.conversations["private:A"])
    ).text == after.segment
    other = await scene.turn("B", "聊聊")
    assert fact not in other.fact_ids
    later = await scene.turn("A", "还记得吧")
    assert digest(later) == digest(after)

    # A duplicate finalizer must not publish a later write. Its evidence predates the Dream.
    second = await scene.fact(
        "later",
        "A",
        "旧表格里还有春季项目",
        authority=MemoryAuthority.EXPLICIT,
        source_type=MemorySourceType.EXPLICIT,
    )
    repository = DreamRepository(database)
    await repository.finalize_run(active.public_id)
    repeated = await scene.turn("A", "收到了")
    assert digest(repeated) == digest(after)
    await scene.advance()
    published = await scene.turn("A", "再确认一次")
    assert {fact, second} <= set(published.fact_ids)
    assert await scene.chat._memories.invalidate_fact(
        fact, reason=MemoryInvalidationReason.USER_RETRACTED, actor_user_id="10001"
    )
    revoked = await scene.turn("A", "忘掉第一条")
    assert fact not in revoked.fact_ids and second in revoked.fact_ids
    scene.write(
        "publication",
        {
            "prefixes": [
                digest(t)
                for t in (
                    first,
                    saving,
                    follow,
                    lookup,
                    running,
                    after,
                    later,
                    repeated,
                    published,
                    revoked,
                )
            ],
            "searched_before_dream": fact,
            "after_dream": published.fact_ids,
            "after_retraction": revoked.fact_ids,
        },
    )


async def test_cancelled_dream_cannot_publish_and_early_event_is_not_a_publication(
    database, tmp_path
):
    scene = await EpisodeScene(database, tmp_path).build()
    seed = await scene.event("private:A", "A", "记住我坐靠窗的位置", key="seed")
    await scene.advance()
    before = await scene.turn("A", "订票")
    repo = scene.dream().repository
    unfinished = await scene.stuck_run()
    # A write from an old event arriving after planning cannot use the event time as a cutoff.
    result, _ = await scene.tool_turn(
        "A",
        "刚才那条请你记住",
        [
            (
                "save_memory",
                {
                    "content": "坐靠窗的位置",
                    "target": {"person_id": scene.persons["A"]},
                    "evidence": seed,
                    "user_requested": True,
                },
            )
        ],
    )
    fact = result[0]["fact_id"]
    assert await repo.cancel(unfinished.public_id)
    stopped = await repo.finalize_run(unfinished.public_id)
    assert stopped.status.value == "cancelled"
    cancelled = await scene.turn("A", "取消了")
    assert digest(before) == digest(cancelled)
    assert await repo.start_run(unfinished.public_id)
    await scene.dream().worker._drain_active()
    after = await scene.turn("A", "恢复后")
    assert fact in after.fact_ids and digest(before) != digest(after)
    scene.write(
        "cancelled",
        {
            "prefixes": [digest(t) for t in (before, cancelled, after)],
            "published_after_resume": after.fact_ids,
        },
    )


async def test_group_core_does_not_substitute_a_daytime_correction(database, tmp_path):
    scene = await EpisodeScene(database, tmp_path).build()
    event = await scene.event("space:G", "A", "周五下午读书", key="group")
    old = await scene.fact("old", "G", "周五下午读书", evidence=(event,))
    await scene.write_set("G", [old])
    await scene.advance()
    before = await scene.turn("B", "几点碰头？", group="G")
    assert old in before.fact_ids
    corrected = await scene.chat._memories.correct_fact(
        old, content="周六下午读书", actor_user_id="10001"
    )
    assert corrected is not None
    waiting = await scene.turn("B", "日程改过了", group="G")
    assert old not in waiting.fact_ids and corrected.id not in waiting.fact_ids
    await scene.advance()
    after = await scene.turn("B", "明天见", group="G")
    assert corrected.id in after.fact_ids and old not in after.fact_ids
    scene.write(
        "group-publication", {"published_ids": [t.fact_ids for t in (before, waiting, after)]}
    )


async def test_owner_edits_remain_searchable_but_only_release_together(database, tmp_path):
    scene = await EpisodeScene(database, tmp_path).build()
    original = await scene.fact("original", "self", "先分清事实和猜测")
    later = await scene.fact("later", "self", "有原始资料就先看")
    last = await scene.fact("last", "self", "遇到分歧查原始记录")
    await scene.write_set("self", [original])
    empty = await scene.turn("A", "第一次来")
    assert not empty.fact_ids
    await scene.advance()
    before = await scene.turn("A", "第一次整理后")
    assert before.fact_ids == [original]
    await scene.write_set("self", [later])
    await scene.write_set("self", [last])
    assert (await scene.resident.load_set(scene.owner("self"))).fact_ids == (last,)
    waiting = await scene.turn("A", "第二次整理前")
    assert digest(waiting) == digest(before)
    await scene.advance()
    released = await scene.turn("A", "第二次整理后")
    assert released.fact_ids == [last]
    scene.write(
        "owner-publication", {"visible": [t.fact_ids for t in (empty, before, waiting, released)]}
    )


async def test_publication_between_reads_never_mixes_two_dreams(database, tmp_path, monkeypatch):
    import asyncio

    scene = await EpisodeScene(database, tmp_path).build()
    event = await scene.event("private:A", "A", "昨天寄出了申请", key="app")
    await scene.advance()
    before = await scene.episode_turn("A", "之前")
    rule = await scene.fact(
        "rule",
        "A",
        "提醒我看邮件",
        source_type=MemorySourceType.EXPLICIT,
        authority=MemoryAuthority.EXPLICIT,
        evidence=(event,),
    )
    episode = await scene.episode("app", "A", "寄出了申请", title="寄出申请", evidence=(event,))
    arrived = asyncio.Event()

    async def publish_in_parallel():
        await arrived.wait()
        await scene.advance()

    publisher = asyncio.create_task(publish_in_parallel())
    render = ResidentMemory.render_conversation

    async def race(self, *args, **kwargs):
        read = await render(self, *args, **kwargs)
        arrived.set()
        await asyncio.wait_for(publisher, timeout=20)
        return read

    with monkeypatch.context() as patched:
        patched.setattr(ResidentMemory, "render_conversation", race)
        crossed = await scene.episode_turn("A", "期间")
    after = await scene.episode_turn("A", "醒了")
    assert crossed.system == before.system
    assert episode in after.index_ids and f"fact:{rule}" in after.resident
    scene.write("atomic-publication", {"prefixes": [digest(t) for t in (before, crossed, after)]})


async def test_restore_and_conflict_resolution_wait_but_confirmation_is_stable(database, tmp_path):
    from yuki.memory.enums import MemoryEvidenceRelation
    from yuki.memory.models import MemoryEvidenceCreate

    scene = await EpisodeScene(database, tmp_path).build()
    memories = scene.chat._memories
    seed = await scene.event("private:A", "A", "记住只看秋季入学", key="fall")
    rule = await scene.fact(
        "fall",
        "A",
        "只看秋季入学",
        source_type=MemorySourceType.EXPLICIT,
        authority=MemoryAuthority.EXPLICIT,
        evidence=(seed,),
    )
    await scene.advance()
    before = await scene.turn("A", "看下学校")
    assert before.fact_ids == [rule]
    note = await scene.event("private:A", "A", "记住只看秋季入学，没错", key="confirmed")
    await memories.confirm_fact(
        rule,
        MemoryEvidenceCreate(
            event_id=note,
            source_speaker_user_id="10001",
            authority=MemoryAuthority.EXPLICIT,
            relation=MemoryEvidenceRelation.EXPLICIT_COMMAND,
            excerpt="记住只看秋季入学",
        ),
    )
    confirmed = await scene.turn("A", "继续")
    assert digest(confirmed) == digest(before)
    assert await memories.contest_fact(rule, reason_code="e2e")
    await scene.advance()
    hidden = await scene.turn("A", "先搁置")
    assert not hidden.fact_ids
    await memories.resolve_conflicts(rule, (), actor_user_id="10001")
    resolved = await scene.turn("A", "消除了歧义")
    assert digest(resolved) == digest(hidden)
    await scene.advance()
    again = await scene.turn("A", "重新整理")
    assert again.fact_ids == [rule]
    assert await memories.invalidate_fact(
        rule, reason=MemoryInvalidationReason.USER_RETRACTED, actor_user_id="10001"
    )
    assert await memories.restore_fact(rule, actor_user_id="10001")
    restored = await scene.turn("A", "刚刚恢复")
    assert not restored.fact_ids
    await scene.advance()
    after = await scene.turn("A", "睡醒了吗")
    assert after.fact_ids == [rule]
    scene.write(
        "restore",
        {
            "facts": [
                t.fact_ids for t in (before, confirmed, hidden, resolved, again, restored, after)
            ]
        },
    )


async def test_restored_core_fact_waits_for_dream(database, tmp_path):
    scene = await EpisodeScene(database, tmp_path).build()
    event = await scene.event("space:G", "A", "每月聚餐", key="meet")
    item = await scene.fact("meet", "G", "每月聚餐", evidence=(event,))
    await scene.write_set("G", [item])
    await scene.advance()
    before = await scene.turn("B", "哪天", group="G")
    assert before.fact_ids == [item]
    assert await scene.chat._memories.contest_fact(item, reason_code="e2e")
    hidden = await scene.turn("B", "时间不确定", group="G")
    await scene.chat._memories.resolve_conflicts(item, (), actor_user_id="10001")
    pending = await scene.turn("B", "每月哪天", group="G")
    assert not hidden.fact_ids and not pending.fact_ids
    await scene.advance()
    after = await scene.turn("B", "就这么定了", group="G")
    assert after.fact_ids == [item]
    scene.write("restore-group", {"facts": [t.fact_ids for t in (before, hidden, pending, after)]})


async def test_merge_into_an_existing_fact_waits_for_finalization(database, tmp_path, monkeypatch):
    import json

    scene = await EpisodeScene(database, tmp_path).build()
    event = await scene.event("space:G", "A", "周六聚餐", key="meet")
    anchor = await scene.fact("anchor", "G", "周六聚会", evidence=(event,))
    listed = await scene.fact("listed", "G", "周六大家聚餐", evidence=(event,))
    await scene.write_set("G", [listed])
    await scene.advance()
    before = await scene.turn("A", "聚餐", group="G")
    assert before.fact_ids == [listed]
    scene.dream_responder = lambda request: json.dumps(
        {
            "actions": [
                {
                    "operation": "merge",
                    "source_refs": ["memory_1", "memory_2"],
                    "anchor_ref": "memory_1",
                }
            ]
        }
    )
    repository = scene.dream().repository
    finalize = repository.finalize_run
    during = []

    async def observe(public_id):
        during.append(list((await scene.resident.render(scene.audience("G"))).fact_ids))
        return await finalize(public_id)

    monkeypatch.setattr(repository, "finalize_run", observe)
    run = await scene.dream_run((("anchor", "listed"),))
    assert run.status.value == "completed"
    after = await scene.turn("A", "再确认", group="G")
    assert after.fact_ids == [anchor]
    assert during == [[]]
    scene.write(
        "group-merge", {"before": before.fact_ids, "during": during, "after": after.fact_ids}
    )


async def test_unavailable_memory_snapshot_does_not_abort_chat(database, tmp_path, monkeypatch):
    from yuki.services.context_assembler import ContextAssembler

    scene = await EpisodeScene(database, tmp_path).build()
    event = await scene.event("private:A", "A", "提醒我看邮件", key="mail")
    await scene.fact(
        "rule",
        "A",
        "提醒我看邮件",
        source_type=MemorySourceType.EXPLICIT,
        authority=MemoryAuthority.EXPLICIT,
        evidence=(event,),
    )
    await scene.episode("sent", "A", "寄出了申请", title="寄出申请", evidence=(event,))
    await scene.advance()
    before = await scene.episode_turn("A", "发出去了吗")
    assert before.resident and before.index
    assemble = ContextAssembler._with_memory_segments

    def unavailable():
        raise RuntimeError("memory snapshot unavailable")

    async def interrupted(self, *args, **kwargs):
        with monkeypatch.context() as patched:
            patched.setattr(database, "read_session", unavailable)
            return await assemble(self, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(ContextAssembler, "_with_memory_segments", interrupted)
        during = await scene.episode_turn("A", "这条仍要收到")
    assert "这条仍要收到" in during.current
    assert not during.resident and not during.index
    after = await scene.episode_turn("A", "再确认一次")
    assert after.system == before.system
    scene.write("unavailable", {"prefixes": [digest(t) for t in (before, during, after)]})
