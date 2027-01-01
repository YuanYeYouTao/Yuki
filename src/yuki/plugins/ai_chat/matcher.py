"""Thin NoneBot matcher delegating all business logic to the processor."""

from __future__ import annotations

import contextlib
import logging

from nonebot import on_message, on_notice
from nonebot.adapters.onebot.v11 import Bot, MessageEvent
from nonebot.adapters.onebot.v11.event import PokeNotifyEvent
from nonebot.matcher import Matcher

from yuki.adapters.onebot.lifecycle import process_onebot_monitor
from yuki.adapters.onebot.normalizer import normalize_event, normalize_poke
from yuki.adapters.onebot.sender import OneBotSender
from yuki.container import get_container
from yuki.identity.errors import CanonicalIdentityError

logger = logging.getLogger(__name__)

ai_message = on_message(priority=10, block=False)
ai_poke = on_notice(priority=10, block=False)


@ai_poke.handle()
async def handle_poke(bot: Bot, event: PokeNotifyEvent, matcher: Matcher) -> None:
    await handle_ai_message(bot, event, matcher)


@ai_message.handle()
async def handle_ai_message(
    bot: Bot, event: MessageEvent | PokeNotifyEvent, matcher: Matcher
) -> None:
    """Normalize and process a OneBot message without persisting unrelated group chat."""

    container = get_container()
    monitor = process_onebot_monitor()
    ignored = container.settings.ignored_bot_users
    if isinstance(event, PokeNotifyEvent):
        inbound = normalize_poke(event, ignored_bot_users=ignored)
        if inbound is None:
            return
    else:
        inbound = normalize_event(event, ignored_bot_users=ignored)
    tracking = monitor.track_in_flight(bot) if monitor is not None else contextlib.nullcontext()
    try:
        with tracking:
            result = await container.processor.handle(
                inbound,
                OneBotSender(bot, event),
            )
    except Exception as exc:
        logger.error(
            "unhandled_message_failure exception_category=%s identity_category=%s",
            type(exc).__name__,
            exc.category if isinstance(exc, CanonicalIdentityError) else "none",
            exc_info=exc,
        )
        return
    if result.handled:
        matcher.stop_propagation()  # type: ignore[no-untyped-call]
