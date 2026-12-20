"""Main may save several facts from one message with different reasons for each."""

import pytest
from sqlalchemy import select
from tests.support.memory_episode_scene import EpisodeScene

from yuki.persistence.models import ChatEventModel, MemoryEvidenceModel, MemoryFactModel


async def test_main_distinguishes_an_observation_from_a_request_to_remember(database, tmp_path):
    scene = await EpisodeScene(database, tmp_path).build()
    person = {"person_id": scene.persons["A"]}
    other = {"person_id": scene.persons["B"]}
    text = "我在杭州工作，周末去爬山。请记住我喝茶不加糖。"
    group_text = "请记住小林喜欢画画。"
    saves = [
        {"target": person, "content": "在杭州工作"},
        {"target": person, "content": "周末去爬山", "user_requested": False},
        {"target": person, "content": "喝茶不加糖", "user_requested": True},
        {"target": other, "content": "小林喜欢画画", "user_requested": True},
    ]
    replies, turn = await scene.tool_turn("A", text, [("save_memory", args) for args in saves[:3]])
    # A group event is admissible evidence for another person. A's private event is not.
    third_party, _ = await scene.tool_turn("A", group_text, [("save_memory", saves[3])], group="G")
    # Check persisted provenance, including the actual inbound event behind every claim.
    expected = [
        ("automatic", "self_report", "self_statement"),
        ("automatic", "self_report", "self_statement"),
        ("explicit", "explicit", "explicit_command"),
        ("automatic", "third_party", "third_party_statement"),
    ]
    observed = []
    async with database.read_session() as reader:
        for reply, provenance in zip(replies + third_party, expected, strict=True):
            assert reply.get("outcome") == "committed", reply
            fact = await reader.get(MemoryFactModel, reply["fact_id"])
            evidence = await reader.scalar(
                select(MemoryEvidenceModel).where(MemoryEvidenceModel.fact_id == fact.id)
            )
            source = await reader.get(ChatEventModel, evidence.event_id)
            assert source.content == (
                text if fact.canonical_subject_person_id == scene.persons["A"] else group_text
            )
            assert source.author_person_id == scene.persons["A"]
            actual = (fact.source_type, fact.authority, evidence.relation)
            assert actual == provenance
            observed.append(actual)

    tool = next(tool for tool in turn.requests[0].tools if tool.name == "save_memory")
    assert tool.parameters["properties"]["user_requested"]["type"] == "boolean"
    assert "user_requested" not in tool.parameters["required"]
    scene.write("save-memory-basis", {"calls": saves, "provenance": observed})


@pytest.mark.parametrize(
    ("update", "options", "source_type", "authority"),
    [
        ("我已经搬回上海了。", {}, "automatic", "self_report"),
        ("请把我的住址改为上海。", {"user_requested": True}, "explicit", "explicit"),
    ],
)
async def test_correction_uses_its_own_request_and_preserves_evidence(
    database, tmp_path, update, options, source_type, authority
):
    scene = await EpisodeScene(database, tmp_path).build()
    # The same fact can change from requested to observed or vice versa.
    initial = {
        "target": {"person_id": scene.persons["A"]},
        "content": "住杭州",
        "user_requested": not options,
    }
    original = "请记住我住杭州。" if initial["user_requested"] else "我住杭州。"
    (created,), _ = await scene.tool_turn("A", original, [("save_memory", initial)])
    old_id = created["fact_id"]
    edit = {"action": "correct", "fact_id": old_id, "content": "住上海", **options}
    (reply,), turn = await scene.tool_turn("A", update, [("edit_memory", edit)])
    assert reply.get("applied") == "correct", reply
    async with database.read_session() as reader:
        new = await reader.get(MemoryFactModel, reply["fact_id"])
        assert new.supersedes_id == old_id
        assert (new.source_type, new.authority) == (source_type, authority)
        sources = dict(
            (
                await reader.execute(
                    select(ChatEventModel.content, MemoryEvidenceModel.authority)
                    .join(MemoryEvidenceModel, MemoryEvidenceModel.event_id == ChatEventModel.id)
                    .where(MemoryEvidenceModel.fact_id == new.id)
                )
            ).all()
        )
        old = await reader.get(MemoryFactModel, old_id)
        assert old.status == "superseded"
        assert sources == {original: old.authority, update: authority}

    tool = next(tool for tool in turn.requests[0].tools if tool.name == "edit_memory")
    assert tool.parameters["properties"]["user_requested"]["type"] == "boolean"
    assert "user_requested" not in tool.parameters["required"]
    (retracted,), _ = await scene.tool_turn(
        "A", "请忘了我的住址。", [("edit_memory", {"fact_id": new.id, "action": "invalidate"})]
    )
    assert retracted.get("applied") == "invalidate", retracted
    async with database.read_session() as reader:
        withdrawn = await reader.get(MemoryFactModel, new.id)
        assert withdrawn.invalidated_reason == "user_retracted"
    scene.write(
        f"correct-memory-{source_type}",
        {"edit": edit, "evidence": sources, "retraction": withdrawn.invalidated_reason},
    )
