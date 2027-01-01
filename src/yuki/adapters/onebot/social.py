"""QQ wire encoding and gateway filesystem handoff."""

from __future__ import annotations

import contextlib
import logging
import re
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, cast
from uuid import uuid4

from nonebot.adapters.onebot.v11 import ActionFailed
from nonebot.exception import AdapterException

from yuki.adapters.onebot.address import QQ_ADDRESS
from yuki.adapters.onebot.lifecycle import process_onebot_monitor
from yuki.adapters.onebot.normalizer import forward_nodes
from yuki.adapters.onebot.sender import image_file, parse_onebot_send_receipt
from yuki.domain.conversations import ConversationScope
from yuki.gateway.social import (
    ForwardNode,
    MembershipAddressUnavailable,
    NativeGroup,
    NativeInteraction,
    TransportEffectError,
    TransportMention,
    TransportMessage,
    TransportReceipt,
    TransportTarget,
)
from yuki.media.io import media_io

# "@all" is a whole ASCII word: "@allen" stays text, while "@all今晚" still mentions everyone.
_EVERYONE = re.compile(r"@(?:全体成员|all(?![A-Za-z0-9_]))")


def _write_handoff(path: Path, content: bytes | BinaryIO) -> None:
    with path.open("xb") as output:
        if isinstance(content, bytes):
            output.write(content)
        else:
            shutil.copyfileobj(content, output)
    path.chmod(0o644)


class OneBotSocialOperations:
    async def list_groups(self, handle: object) -> list[NativeGroup]:
        try:
            groups = await cast(Any, handle).call_api("get_group_list")
        except AdapterException as exc:
            raise RuntimeError("group_list_unavailable") from exc
        if not isinstance(groups, list):
            raise ValueError("invalid_group_list")
        return [
            NativeGroup.from_listing(group["group_id"], group.get("group_name")) for group in groups
        ]

    def interactions(self, kind: str) -> dict[str, NativeInteraction]:
        actions = {
            "poke": NativeInteraction(
                "戳当前私聊对方"
                if kind == "person"
                else "戳群成员，使用 get_members 的 assignment_id",
                self._poke,
            )
        }
        # SnowLuma requires a real group message sequence to set an emoji like.
        if kind == "space":
            actions["react"] = NativeInteraction(
                "贴表情，emoji 填 QQ 表情 ID 或单个 Unicode 表情", self._react
            )
        return actions

    async def _poke(
        self, handle: object, target: TransportTarget, account: str, _emoji: str
    ) -> None:
        params = {"user_id": int(account)}
        if target.kind == "space":
            params["group_id"] = int(target.external_id)
        try:
            await cast(Any, handle).call_api("send_poke", **params)
        except ActionFailed as exc:
            raise TransportEffectError("poke_rejected", uncertain=False) from exc

    async def _react(
        self, handle: object, target: TransportTarget, reference: str, emoji: str
    ) -> None:
        # The wire field is a decimal QQ face ID or Unicode scalar value.
        code = str(ord(emoji)) if len(emoji) == 1 and not emoji.isdecimal() else emoji
        try:
            await cast(Any, handle).call_api(
                "set_msg_emoji_like", message_id=reference, emoji_id=code, set=True
            )
        except ActionFailed as exc:
            raise TransportEffectError("reaction_rejected", uncertain=False) from exc

    def native_reference_namespace(
        self, *, account_id: str, scope: ConversationScope
    ) -> tuple[str | None, ...]:
        return (
            scope.platform,
            account_id,
            scope.scope_type.value,
            scope.group_id or scope.private_peer_user_id,
            scope.thread_id,
        )

    def native_mention(self, text: str, offset: int) -> TransportMention | None:
        match = _EVERYONE.match(text, offset)
        if match is None:
            return None
        return TransportMention("all", "全体成员", offset, match.end(), kind="all")

    def __init__(self, transfer_root: Path | None = None, gateway_root: str = "") -> None:
        self._root = transfer_root.absolute() if transfer_root is not None else None
        self._gateway_root = gateway_root

    def plan_send(self, message: TransportMessage) -> tuple[TransportMessage, ...]:
        if message.media is not None and message.media.kind == "file":
            if message.text or message.mentions:
                return (
                    replace(message, text="", mentions=(), reply_reference=None),
                    replace(message, media=None),
                )
            return (replace(message, reply_reference=None),)
        return (message,)

    @asynccontextmanager
    async def _file(self, content: bytes | BinaryIO) -> AsyncIterator[str]:
        if self._root is None or not PurePosixPath(self._gateway_root).is_absolute():
            raise TransportEffectError("artifact_transport_unavailable", uncertain=False)
        root = self._root
        if root.is_symlink() or root.resolve() != root:
            raise TransportEffectError("unsafe_transfer_root", uncertain=False)
        token = str(uuid4())
        path = root / token
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise TransportEffectError(type(exc).__name__, uncertain=False) from exc
        try:
            try:
                await media_io(_write_handoff, path, content)
            except OSError as exc:
                raise TransportEffectError(type(exc).__name__, uncertain=False) from exc
            yield str(PurePosixPath(self._gateway_root) / token)
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logging.getLogger(__name__).exception("social_transfer_cleanup_failed")

    async def send(
        self, handle: object, target: TransportTarget, message: TransportMessage
    ) -> TransportReceipt:
        monitor = process_onebot_monitor()
        tracking = (
            monitor.track_in_flight(handle) if monitor is not None else contextlib.nullcontext()
        )
        with tracking:
            try:
                return await self._send_tracked(handle, target, message)
            except ActionFailed as exc:
                # An action can fail after the platform accepted the message. Only
                # the protocol code belongs in the receipt, never wording or data.
                code = exc.info.get("retcode")
                if type(code) is not int:
                    raise
                category = f"onebot_action_failed_{'neg_' if code < 0 else ''}{abs(code)}"
                if len(category) > TransportEffectError.MAX_CATEGORY_LENGTH:
                    raise
                raise TransportEffectError(category, uncertain=True) from exc

    async def _send_tracked(  # noqa: C901
        self, handle: object, target: TransportTarget, message: TransportMessage
    ) -> TransportReceipt:
        bot = cast(Any, handle)
        group = target.kind == "space"
        destination = {"group_id" if group else "user_id": int(target.external_id)}

        async def call(action: str, **params: Any) -> tuple[Any, float]:
            # OneBot stages the whole file or image before its first native action.
            if message.media is not None:
                await message.media.check_snapshot()
            started = time.perf_counter()
            result = await bot.call_api(action, **destination, **params)
            return result, time.perf_counter() - started

        media = message.media
        if media is not None and media.kind == "file":
            async with self._file(media.content) as path:
                if not group:
                    # A private file segment uploads and sends in one action whose
                    # receipt has the real message ID; upload_private_file drops it.
                    result, elapsed = await call(
                        "send_private_msg",
                        message=[{"type": "file", "data": {"file": path, "name": media.filename}}],
                    )
                    return TransportReceipt(
                        parse_onebot_send_receipt(result).platform_message_id,
                        call_api_seconds=elapsed,
                    )
                result, elapsed = await call("upload_group_file", file=path, name=media.filename)
            # SnowLuma returns no message ID for a group file; its group file ID is
            # what a later quote of it carries.
            reference = file_id = None
            if isinstance(result, dict):
                value = result.get("message_id")
                if (
                    isinstance(value, str | int)
                    and not isinstance(value, bool)
                    and str(value).strip()
                ):
                    reference = str(value).strip()
                if isinstance(result.get("file_id"), str):
                    file_id = result["file_id"]
            return TransportReceipt(reference, file_id=file_id, call_api_seconds=elapsed)
        parts: list[dict[str, Any]] = []
        if message.reply_reference is not None:
            parts.append({"type": "reply", "data": {"id": message.reply_reference}})
        cursor = 0
        for mention in message.mentions:
            if mention.text_start > cursor:
                parts.append(
                    {"type": "text", "data": {"text": message.text[cursor : mention.text_start]}}
                )
            parts.append(
                {
                    "type": "at",
                    "data": {"qq": "all" if mention.kind == "all" else mention.external_id},
                }
            )
            cursor = mention.text_end
        if cursor < len(message.text):
            parts.append({"type": "text", "data": {"text": message.text[cursor:]}})
        encoded = None
        if media is not None:
            started = time.perf_counter()
            try:
                file = await image_file(media.content)
            except OSError as exc:
                raise TransportEffectError(type(exc).__name__, uncertain=False) from exc
            encoded = time.perf_counter() - started
            parts.append(
                {
                    "type": "image",
                    "data": {
                        "file": file,
                        **({"sub_type": 1} if media.emoji else {}),
                    },
                }
            )
        result, elapsed = await call(
            "send_group_msg" if group else "send_private_msg", message=parts
        )
        return TransportReceipt(
            parse_onebot_send_receipt(result).platform_message_id,
            image_encode_seconds=encoded,
            call_api_seconds=elapsed,
        )

    async def recall(self, handle: object, target: TransportTarget, reference: str) -> None:
        await cast(Any, handle).call_api("delete_msg", message_id=reference)

    async def is_member(self, handle: object, space: str, account: str) -> bool:
        if not re.match(QQ_ADDRESS, space):
            raise MembershipAddressUnavailable("group_address_unavailable")
        try:
            result = await cast(Any, handle).call_api(
                "get_group_member_info", group_id=int(space), user_id=int(account), no_cache=True
            )
        except ActionFailed:
            # The protocol answered that it has no such member. Timeouts and
            # disconnects are no answer and propagate as unknown.
            return False
        return isinstance(result, dict) and str(result.get("user_id")) == account

    async def read_forward(self, handle: object, locator: str) -> tuple[ForwardNode, ...]:
        bot = cast(Any, handle)
        payload = await bot.call_api("get_forward_msg", id=locator)
        return forward_nodes(payload, self_id=str(bot.self_id))
