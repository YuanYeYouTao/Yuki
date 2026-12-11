"""Read current and historical SnowLuma file segments through their original connection."""

import base64
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.event import Reply
from tests.support.event_seed import seed_scoped_event
from tests.support.gateway import builtin_registry
from tests.unit.test_normalizer import group_event, private_event

from yuki.adapters.onebot.normalizer import normalize_event
from yuki.adapters.onebot.sender import OneBotSender
from yuki.conversation.media_service import ConversationMediaError, ConversationMediaService
from yuki.identity.canonical_repository import find_presence
from yuki.media.resolver import MediaResolver
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.services.image_preprocessor import ImagePreprocessor

PDF = b"%PDF-1.7\nfixture"
FILE = {"name": "example.pdf", "file": "example.pdf", "file_id": "native-file-id", "url": ""}
URL = "https://files.example.test/native/fixture"


@pytest.fixture
async def onebot_file(database, tmp_path):
    lookup = AsyncMock(return_value={"url": URL})
    original = SimpleNamespace(self_id="9999", call_api=lookup)
    other = SimpleNamespace(self_id="8001", call_api=AsyncMock())
    registry = builtin_registry()
    async with database.read_session() as reader:
        for bot in (original, other):
            presence = await find_presence(reader, bot.self_id, platform="qq")
            registry.connect(bot, provider_id="snowluma", presence_id=presence.id)

    requests = []

    def fetch(request):
        requests.append(request.url.path)
        return httpx.Response(200, content=PDF)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fetch)) as http:
        resolver = MediaResolver(client=http, host_resolver=lambda *_: ("8.8.8.8",))
        media = ConversationMediaService(
            database, tmp_path / "cache", resolver, ImagePreprocessor(), gateway_registry=registry
        )

        async def seed(inbound, segments):
            return (
                await seed_scoped_event(
                    ScopedEventLedgerUnitOfWork(database),
                    scope=inbound.scope(),
                    origin_key=inbound.ingress_key,
                    sender_user_id=inbound.sender.user_id,
                    direction="inbound",
                    content=inbound.text,
                    segments=segments,
                    ingress_provider="snowluma",
                )
            ).event

        def prepare(inbound, event, native_event):
            bot = registry.resolve_active(event.ingress_presence_id).bot
            return media.prepare_message(
                replace(
                    inbound,
                    source_event_id=event.id,
                    conversation_id=event.canonical_conversation_id,
                ),
                OneBotSender(bot, native_event),
                source_segments=event.segments,
            )

        async def read(data, *, group=False, historical=False):
            native = Message(MessageSegment("file", dict(data)))
            native_event = (group_event if group else private_event)(native)
            inbound = normalize_event(native_event)
            # Historical rows use the original wire shape even if normalization now changes it.
            segments = ({"type": "file", "data": data},) if historical else inbound.segments
            event = await seed(inbound, segments)
            if historical:
                _item, path = await media.authorized_path(event_id=event.id, attachment_index=0)
                return path.read_bytes()
            admitted = prepare(inbound, event, native_event)
            return (await admitted.attachments[0].prepared_media.resolve(1024)).content

        try:
            yield SimpleNamespace(
                read=read, lookup=lookup, requests=requests, seed=seed, prepare=prepare
            )
        finally:
            await media.close()
            await resolver.close()
            other.call_api.assert_not_awaited()


@pytest.mark.parametrize("historical", [False, True], ids=["current", "stored"])
@pytest.mark.parametrize("id_only", [False, True], ids=["filename-present", "id-only"])
async def test_private_file_looks_up_its_original_id_and_hash(onebot_file, historical, id_only):
    env = onebot_file
    data = {"file_id": FILE["file_id"]} if id_only else FILE
    if id_only:
        env.lookup.return_value = {"status": "ok", "retcode": 0, "data": {"url": URL}}
    content = await env.read({**data, "file_hash": "native-file-hash"}, historical=historical)
    assert content == PDF and env.requests == ["/native/fixture"]
    env.lookup.assert_awaited_once()
    action, params = env.lookup.await_args
    assert action == ("get_private_file_url",)
    assert params["file_id"] == FILE["file_id"] and params["file_hash"] == "native-file-hash"
    assert str(params["user_id"]) == "1001"


@pytest.mark.parametrize("historical", [False, True], ids=["current", "stored"])
@pytest.mark.parametrize("busid", [None, 73], ids=["default-bus", "explicit-bus"])
async def test_group_file_uses_original_group_and_bus(onebot_file, historical, busid):
    env = onebot_file
    data = dict(FILE)
    if busid is not None:
        data["busid"] = busid
    assert await env.read(data, group=True, historical=historical) == PDF
    env.lookup.assert_awaited_once()
    action, params = env.lookup.await_args
    assert action == ("get_group_file_url",)
    assert str(params["group_id"]) == "2001" and params["file_id"] == FILE["file_id"]
    assert params.get("busid") == busid


@pytest.mark.parametrize(
    ("direct", "paths"),
    [
        ({"url": URL}, ["/native/fixture"]),
        ({"file": "http://files.example.test/direct"}, ["/direct"]),
        ({"file": "base64://" + base64.b64encode(PDF).decode()}, []),
    ],
)
async def test_readable_original_skips_file_lookup(onebot_file, direct, paths):
    env = onebot_file
    assert await env.read({**FILE, "file_hash": "native-file-hash", **direct}) == PDF
    assert env.requests == paths
    env.lookup.assert_not_awaited()


@pytest.mark.parametrize("known", [False, True], ids=["observed", "resolved"])
async def test_reply_uses_quoted_file_and_original_connection(onebot_file, known):
    env = onebot_file
    quoted_native = group_event(
        Message(MessageSegment("file", {**FILE, "file_id": "quoted-file-id"})), message_id=4
    )
    current_native = group_event(
        Message(MessageSegment("file", {**FILE, "file_id": "current-file-id"})), message_id=5
    )
    current_native.reply = Reply(
        time=quoted_native.time,
        message_type="group",
        message_id=quoted_native.message_id,
        real_id=quoted_native.message_id,
        sender=quoted_native.sender,
        message=quoted_native.original_message,
    )
    source_id = None
    if known:
        quoted = normalize_event(quoted_native)
        source_id = (await env.seed(quoted, quoted.segments)).id
        # Both accounts witnessed the same group. The newer request is on the other account.
        current_native.self_id = 8001
    inbound = replace(normalize_event(current_native), reply_to_event_id=source_id)
    current = await env.seed(inbound, inbound.segments)
    admitted = env.prepare(inbound, current, current_native)
    assert (await admitted.reply_attachments[0].prepared_media.resolve(1024)).content == PDF
    env.lookup.assert_awaited_once()
    action, params = env.lookup.await_args
    assert action == ("get_group_file_url",) and str(params["group_id"]) == "2001"
    assert params["file_id"] == "quoted-file-id" and env.requests == ["/native/fixture"]


async def test_filename_alone_is_never_a_platform_file_id(onebot_file):
    env = onebot_file
    with pytest.raises(ConversationMediaError):
        await env.read({"file": "example.pdf", "name": "example.pdf", "url": ""}, historical=True)
    env.lookup.assert_not_awaited()
    assert not env.requests


@pytest.mark.parametrize("failure", ["action", "missing-url", "local-path"])
async def test_onebot_file_lookup_reports_failure_before_downloading(onebot_file, failure):
    env = onebot_file
    if failure == "action":
        env.lookup.side_effect = RuntimeError("fixture transport error")
    else:
        env.lookup.return_value = {} if failure == "missing-url" else {"url": "/gateway/file.pdf"}
    with pytest.raises(ConversationMediaError) as caught:
        await env.read({**FILE, "file_hash": "native-file-hash"}, historical=True)
    env.lookup.assert_awaited_once()
    if failure == "action":
        assert "failed" in str(caught.value)
    else:
        detail = str(caught.value.__cause__).lower()
        assert any(word in detail for word in ("url", "地址", "链接"))
    assert not env.requests
