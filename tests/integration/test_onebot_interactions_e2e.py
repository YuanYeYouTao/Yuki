"""SnowLuma notice -> OneBot -> admission -> Main -> Social -> next history."""

import json
import time
from pathlib import Path

import pytest
from nonebot.adapters.onebot.v11 import Adapter
from sqlalchemy import select
from tests.integration import test_execution_continuity_e2e as scene

from yuki.adapters.onebot import normalizer
from yuki.adapters.onebot.sender import OneBotSender
from yuki.identity.canonical_uow import CanonicalIngressUnitOfWork
from yuki.identity.db_models import CanonicalSpaceModel
from yuki.identity.ingress import CanonicalIngressResolver
from yuki.persistence.models import ChatEventModel


@pytest.fixture
def folder():
    path = Path("test-results/interactions")
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.parametrize(
    "case",
    ["private", "group", "observed", "self_group", "self_private", "disabled", "respond", "again"],
)
async def test_poke_notice(database, tmp_path, case, folder):
    def respond(request):
        if case == "respond" and len(provider.entered) == 1:
            return scene._call("interact", {"action": "poke"}, "chosen")
        return "NO_REPLY"

    provider = scene.ScriptedProvider(respond)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    processor = harness.processor
    processor._canonical_ingress = CanonicalIngressResolver(database, env.registry, env.router)
    processor._canonical_uow = CanonicalIngressUnitOfWork(database, env.router)
    if case == "disabled":
        async with database.immediate_session() as session:
            (await session.get(CanonicalSpaceModel, env.space)).enabled = False
    private = case in {"private", "self_private", "respond"}
    actor = 80001 if case.startswith("self_") else 10001
    target = 10001 if actor == 80001 else 10002 if case == "observed" else 80001
    raw = {
        "time": int(time.time()),
        "self_id": 80001,
        "post_type": "notice",
        "notice_type": "notify",
        "sub_type": "poke",
        "user_id": 10001 if private else actor,
        "target_id": target,
        "action": "拍了拍",
        "suffix": "的肩膀",
        **({"sender_id": actor} if private else {"group_id": 20001}),
    }
    outcomes = []
    for _ in range(2 if case == "again" else 1):
        event = Adapter.json_to_event(dict(raw))
        inbound = normalizer.normalize_poke(event)
        if inbound is not None:
            assert not inbound.mentions_bot and not inbound.reply_to_message_id
            assert not inbound.text and inbound.native_message_id is None
            sender = OneBotSender(env.bot, event)
            outcomes.append((await processor.handle(inbound, sender)).reason)
            if case == "again":
                assert (await processor.handle(inbound, sender)).reason == "duplicate_delivery"
    async with database.read_session() as session:
        events = list(
            await session.scalars(
                select(ChatEventModel)
                .where(ChatEventModel.native_message_id.is_(None))
                .order_by(ChatEventModel.id)
            )
        )
    calls = [
        name
        for name, _ in env.bot.calls
        if name in {"send_poke", "send_group_msg", "send_private_msg"}
    ]
    snapshots = [
        next(s["data"] for s in json.loads(event.segments_json) if s["type"] == "interaction")
        for event in events
    ]
    proof = {
        "case": case,
        "events": [e.id for e in events],
        "outcomes": outcomes,
        "requests": len(provider.entered),
        "interactions": snapshots,
        "executed": calls,
    }
    (folder / f"notice-{case}.json").write_text(json.dumps(proof, ensure_ascii=False, indent=2))
    assert not any(e.content or e.reply_to_event_id or e.reply_to_message_id for e in events)
    if actor == 80001 or case == "disabled":
        assert not events and not provider.entered and not calls
        return
    assert len(events) == (2 if case in {"again", "respond"} else 1)
    assert (
        events[0].author_person_id == env.person and events[0].ingress_presence_id == env.presence
    )
    assert snapshots[0]["action"] == "poke" and snapshots[0]["target_user_id"] == str(target)
    if case == "observed":
        assert not provider.entered and not calls
        return
    assert len(provider.entered) == (2 if case in {"respond", "again"} else 1)
    assert "拍了拍" in scene._plain(provider.entered[0]) and "的肩膀" in scene._plain(
        provider.entered[0]
    )
    assert calls == (["send_poke"] if case == "respond" else [])
    if case == "respond":
        assert events[1].direction == "outbound"
        follow = scene._private(env, "what happened", "follow")
        await processor.handle(follow, sender)
        assert "poke" in scene._plain(provider.entered[-1])
        assert "拍了拍" in scene._plain(provider.entered[-1])
