"""Deliver an already admitted illustration independently of background discovery.

A slow recovery scan must not hold up a committed single image. A replay during
selection must not create a second owner. Request context must not leak into the
worker. A later recovery scan must observe the actual receipt and not send again.
"""

import asyncio
import json
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path

import pytest
from tests.support.social_identity_cases import social_env
from tests.support.sticker_delivery import make_delivery, settle


@pytest.mark.parametrize("explicit", [False, True])
async def test_known_illustration_runs_while_discovery_is_busy(
    database, tmp_path, monkeypatch, explicit
):
    env = await social_env(database, tmp_path)
    delivery, library = make_delivery(env)
    context = replace(env.context, before_delivery=lambda: None) if explicit else env.context
    marker = ContextVar("request", default=False)
    discovery = asyncio.Event()
    resume = asyncio.Event()
    scanned = asyncio.Event()
    pending = delivery.intents.pending
    select = library.select
    inherited = []

    async def hold_discovery(*args, **kwargs):
        discovery.set()
        await resume.wait()
        rows = await pending(*args, **kwargs)
        scanned.set()
        return rows

    async def observe_selection(*args, **kwargs):
        inherited.append(marker.get())
        return await select(*args, **kwargs)

    monkeypatch.setattr(delivery.intents, "pending", hold_discovery)
    monkeypatch.setattr(library, "select", observe_selection)
    library.release.clear()
    await delivery.start()
    try:
        await discovery.wait()
        arguments = {"sticker": {"goal": "independent"}}
        token = marker.set(True)
        try:
            result = await env.service.execute("send", arguments, context)
        finally:
            marker.reset(token)
        assert result["emoji"]["status"] == "accepted"
        await asyncio.wait_for(library.entered.wait(), 3)
        replay = await env.service.execute("send", arguments, context)
        assert replay["emoji"]["intent_id"] == result["emoji"]["intent_id"]
        library.release.set()
        receipt = await settle(delivery, context)
        assert receipt["status"] == "succeeded"
        assert not scanned.is_set()
        resume.set()
        await asyncio.wait_for(scanned.wait(), 3)
        assert (await delivery.project(context))["operation_id"] == receipt["operation_id"]
        assert inherited == [False]
        sends = sum(action == "send_group_msg" for action, _ in env.bot.calls)
        assert sends == 1
        save(
            "transaction" if explicit else "direct",
            delivered_before_discovery=True,
            same_receipt=True,
            request_context=inherited,
            sends=sends,
        )
    finally:
        resume.set()
        library.release.set()
        await delivery.close()


def save(name, **data):
    path = Path(__file__).resolve().parents[2] / "test-results" / "standalone-illustration"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.json").write_text(json.dumps(data, indent=2))


@pytest.mark.parametrize("overlap", [False, True])
async def test_settled_selection_only_rechecks_a_concurrent_text_change(
    database, tmp_path, monkeypatch, overlap
):
    """Finishing selection must not rediscover the whole queue. A concurrent text
    completion still needs a second look if discovery skipped its active owner.
    """
    env = await social_env(database, tmp_path)
    delivery, library = make_delivery(env)
    text, release, started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = env.bot.call_api
    pending = delivery.intents.pending
    scans = []
    premature = []
    old_check, resume, skipped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    check = delivery.intents._text_dispatch_finished

    async def paused_check(session, intent):
        finished = await check(session, intent)
        if overlap and library.publish_calls and not finished:
            old_check.set()
            await resume.wait()
        return finished

    monkeypatch.setattr(
        type(delivery.intents), "_text_dispatch_finished", staticmethod(paused_check)
    )

    async def send(action, **params):
        if any(part["type"] == "text" for part in params.get("message", ())):
            text.set()
            await release.wait()
        return await original(action, **params)

    async def observe(*args, **kwargs):
        if started.is_set() and not release.is_set():
            premature.append(True)
        rows = await pending(*args, **kwargs)
        scans.append(len(rows))
        if kwargs.get("active") and not rows:
            # The scan has dispatched the owner and reached its end. The owner
            # may still be reading the intent before entering the selector.
            if release.is_set():
                skipped.set()
            else:
                started.set()
        return rows

    monkeypatch.setattr(env.bot, "call_api", send)
    monkeypatch.setattr(delivery.intents, "pending", observe)
    sending = asyncio.create_task(
        env.service.execute("send", {"text": "first", "sticker": {"goal": "extra"}}, env.context)
    )
    try:
        await asyncio.wait_for(text.wait(), 3)
        library.release.clear()
        await delivery.start()
        await asyncio.wait_for(started.wait(), 3)
        owner = next(iter(delivery._deliveries.values()))
        count = len(scans)
        library.release.set()
        if overlap:
            await asyncio.wait_for(old_check.wait(), 3)
            release.set()
            await sending
            await asyncio.wait_for(skipped.wait(), 3)
            resume.set()
        await asyncio.wait_for(asyncio.shield(owner), 3)
        # Wait for its completion callback and an actual database round trip.
        if not overlap:
            waiting = await delivery.intents.find(env.context.turn_id, env.context.call_id)
            assert waiting is not None and waiting.selected is not None and not waiting.closed
            release.set()
            await sending
        receipt = await settle(delivery, env.context)
        assert receipt["status"] == "succeeded"
        assert library.entered.is_set()
        assert library.select_calls == 1
        assert sum(action == "send_group_msg" for action, _ in env.bot.calls) == 2
        save(f"sequence-{overlap}", discovery_rows=scans, before_selection=count)
        assert not premature
    finally:
        release.set()
        resume.set()
        library.release.set()
        await asyncio.gather(sending, return_exceptions=True)
        await delivery.close()


async def test_revocation_during_selection_closes_only_its_image(database, tmp_path, monkeypatch):
    """A source can be revoked while selection and the text transport are both in flight."""
    from sqlalchemy import update

    from yuki.conversation.canonical_db_models import CanonicalConversationModel

    env = await social_env(database, tmp_path)
    delivery, library = make_delivery(env)
    entered, release = asyncio.Event(), asyncio.Event()
    call = env.bot.call_api

    async def hold_text(action, **params):
        if action == "send_group_msg":
            entered.set()
            await release.wait()
        return await call(action, **params)

    monkeypatch.setattr(env.bot, "call_api", hold_text)
    sending = asyncio.create_task(
        env.service.execute("send", {"text": "first", "sticker": {"goal": "extra"}}, env.context)
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        library.release.clear()
        await delivery.start()
        await asyncio.wait_for(library.entered.wait(), 3)
        async with database.immediate_session() as writer:
            await writer.execute(
                update(CanonicalConversationModel)
                .where(CanonicalConversationModel.id == env.context.conversation_id)
                .values(generation=CanonicalConversationModel.generation + 1)
            )
        library.release.set()
        result = await settle(delivery, env.context)
        assert result["status"] == "failed" and result["error"] == "emoji_source_obsolete"
        assert not sending.done()
        assert not any(action == "send_group_msg" for action, _ in env.bot.calls)
        save("revocation", status=result["status"], error=result["error"])
    finally:
        release.set()
        library.release.set()
        await asyncio.gather(sending, return_exceptions=True)
        await delivery.close()
