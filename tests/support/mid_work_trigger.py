"""A message enters history during a Work but requests its turn after the Work waits."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

from tests.conftest import MemorySender
from tests.support.commands_and_chat_helpers import inbound

from yuki.runtime.work_control import WorkControl


async def wake_with_mid_trigger(story, other, script, monkeypatch):
    """Fix the event horizon for the ordering and regrouping experiments.

    Delay the guest *before* it queues for the conversation lock. A guest already
    waiting for the lock gets the next turn at pairing and cannot yet observe
    later sends. Both cases use the real admission, lock and history projection.
    """
    guest = replace(
        inbound("USER_mid", message_id="mid", user_id="10002", group_id="20001", mentions_bot=True),
        bot_user_id="80001",
        conversation_id=story.env.context.conversation_id,
        person_id=other,
        space_id=story.env.space,
        presence_id=story.env.presence,
    )
    arrived, proceed = asyncio.Event(), asyncio.Event()
    concurrency = story.chat._concurrency
    direct_turn = concurrency.direct_turn
    dispatch = WorkControl.admit_dispatch

    @asynccontextmanager
    async def deferred(key):
        arrived.set()
        await proceed.wait()
        async with direct_turn(key):
            yield

    async def admit(control, key, **kwargs):
        accepted = await dispatch(control, key, **kwargs)
        if key.endswith(":peek"):
            assert accepted
            tasks.create_task(story.harness.processor.handle(guest, MemorySender()))
            await arrived.wait()
        return accepted

    with monkeypatch.context() as patch:
        patch.setattr(concurrency, "direct_turn", deferred)
        patch.setattr(WorkControl, "admit_dispatch", admit)
        async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
            assert await story.wake("B1", 1, *script) == 1
            assert arrived.is_set() and not story.scripts["B1"]
            proceed.set()
