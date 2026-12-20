"""Forgetting someone must also erase references from both SELF selections."""

import json

import pytest
from sqlalchemy import select
from tests.support.memory_resident_scene import ResidentScene

from yuki.persistence.models import MemoryResidentSetModel


@pytest.mark.parametrize("case", ["published", "pending", "empty_previous", "previous_only"])
async def test_forget_cannot_reselect_a_new_self_fact_with_a_recycled_id(database, tmp_path, case):
    scene = await ResidentScene(database, tmp_path).build()
    kept = await scene.fact("kept", "self", "回答前先查证")
    pending = await scene.fact("pending", "self", "遇到分歧时提供原始资料")
    private = await scene.fact("private", "self", "只在和 B 私聊时提醒", visibility="private:B")
    visible = [] if case == "empty_previous" else [kept]
    await scene.write_set("self", [private, *visible])
    await scene.dream_run()
    assert (await scene.turn("B", "今天有什么安排？")).fact_ids == [private, *visible]
    if case == "previous_only":
        await scene.write_set("self", [pending])
    elif case != "published":
        await scene.write_set("self", [pending, private])
    current = visible if case == "published" else [pending]
    before = await scene.resident.load_set(scene.owner("self"))
    assert (private in before.fact_ids) == (case != "previous_only")

    reply = await scene.command("B", "/ai forgetme")
    assert reply and "删除" in reply[0]
    # The highest memory_facts rowid is reusable. A new public principle
    # has no owner selection, even when its integer ID matches the deleted one.
    new = await scene.fact("new", "self", "每周一整理资料")
    assert new == private
    waiting = await scene.turn("A", "这周做什么？")
    async with database.read_session() as reader:
        row = await reader.scalar(
            select(MemoryResidentSetModel).where(MemoryResidentSetModel.owner_kind == "self")
        )
        saved = None if row.prompt_before_json is None else json.loads(row.prompt_before_json)
        working = json.loads(row.fact_ids_json)
        revision = row.revision
    await scene.dream_run()
    after = await scene.turn("A", "整理完了吗？")
    assert waiting.fact_ids == visible
    assert after.fact_ids == current
    assert saved == (None if case == "published" else visible)
    assert working == current
    assert revision == before.revision + int(private in before.fact_ids)
    scene.write(
        f"forget-self-{case}",
        {
            "reused_id": new,
            "published_selection": saved,
            "working_selection": working,
            "before_dream": waiting.fact_ids,
            "after_dream": after.fact_ids,
        },
    )
