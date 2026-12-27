"""A live private message reaches the management model only after redaction.

Failures to reproduce before implementation:
- An inline, labelled, multiline or repeated API key reaches the chat model, ledger,
  logs, compressed trace, another group member or a quoted-message projection.
- Redaction eats the whole request or treats a question about keys as a real key.
- A group, non-owner, or message carrying multiple keys starts onboarding.
- A Telegram edit skips the processor and stores a secret, or starts another turn.

Run: pytest -q tests/integration/test_inline_key_privacy_e2e.py
"""

import sqlite3

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from sqlalchemy.engine import make_url
from tests.integration.test_command_secrets_e2e import FIRST, SECOND, _artifact, _clean
from tests.integration.test_telegram_runtime import drain, update
from tests.integration.test_telegram_runtime import telegram_env as telegram_env
from tests.support.manage_scene import MEMBER, OWNER, YUKI, ManageScene

from yuki.model_runtime.secrets import model_secrets_path


async def test_redaction_preserves_the_request_and_ordinary_chat(database, tmp_path, caplog):
    async with ManageScene(database, tmp_path) as scene:
        requests = [
            f"帮我添加硅基流动，API Key={FIRST}。保留主会话。",
            f"给你 Groq 的 gsk_{SECOND}，夜间整理换过去",
            f"添加 DeepSeek\nsk-{FIRST}\n先不要切换",
            f"密钥是「{SECOND}」，记忆用这个",
            f"API Key: {FIRST}",
            f"密钥是：{SECOND}，先保存",
            f"API Key=service!{FIRST}@12",
            f"这个新服务的 Key：\n`{SECOND}`",
            f"这是我的 OpenAI key：sk-proj-{FIRST}，重复一遍 sk-proj-{FIRST}",
        ]
        for request in requests:
            before = len(scene.chats)
            await scene.deliver(scene.event(request))
            assert len(scene.chats) > before
            text = str(scene.chats[before]["messages"][-1])
            assert "model onboard" in text
            assert FIRST not in text and SECOND not in text
            if "保留主会话" in request:
                assert "保留主会话" in text and "硅基流动" in text
        split = scene.event("placeholder")
        split.original_message = Message(
            [
                MessageSegment.at(YUKI),
                MessageSegment.text(f"请配置 sk-{FIRST[:5]}"),
                MessageSegment.text(FIRST[5:]),
            ]
        )
        split.raw_message = str(split.original_message)
        before = len(scene.chats)
        await scene.deliver(split)
        assert "请配置" in str(scene.chats[before]["messages"][-1])
        for question in (
            "怎么修改我的 API Key？",
            "密钥是什么？",
            "请解释 task-manager、Redis key 和 API key 的区别",
            "How do I add an API key to DeepSeek?",
            "The API key is missing.",
            "API Key: https://example.org/keys",
            "API Key: ",
        ):
            before = len(scene.chats)
            await scene.deliver(scene.event(question))
            assert question.strip() in str(scene.chats[before]["messages"][-1])
        assert not model_secrets_path(scene.profiles).exists()
        _clean(database, scene, caplog.text)
        _artifact("inline-key-privacy", {"redacted": len(requests), "ordinary_chat": True})


async def test_no_onboarding_for_group_member_multiple_keys_or_quote(database, tmp_path, caplog):
    async with ManageScene(database, tmp_path) as scene:
        text = f"添加 API Key={FIRST}，交给记忆处理"
        await scene.deliver(scene.event(text, group=True))
        await scene.deliver(scene.event(text, user=MEMBER))
        await scene.deliver(scene.event(f"添加 sk-{FIRST} 和 gsk_{SECOND}"))
        split = scene.event("placeholder")
        split.original_message = Message(
            [
                MessageSegment.text("请配置 sk-"),
                MessageSegment.at(YUKI),
                MessageSegment.text(FIRST),
            ]
        )
        split.raw_message = str(split.original_message)
        await scene.deliver(split)
        assert not scene.chats
        assert not model_secrets_path(scene.profiles).exists()
        _clean(database, scene, caplog.text)
        await scene.deliver(scene.event("看看说明", quote=(OWNER, text)))
        assert scene.chats
        assert "看看说明" in str(scene.chats[0])
        assert "交给记忆处理" not in str(scene.chats[0])
        _clean(database, scene, caplog.text)
        _artifact(
            "inline-key-refusal", {"group": True, "member": True, "multiple": True, "quote": True}
        )


async def test_telegram_edits_are_redacted_without_opening_a_turn(telegram_env, database, caplog):
    env = telegram_env
    await env.gateway.receive(update())
    await drain(env)
    requests = len(env.model.requests)
    for number, value in enumerate(
        (f"@yuki_test 请接入 API Key={FIRST}", f"/ai secret auto {SECOND}"), start=2
    ):
        edited = update(number, text=value, edit=True)
        if number == 2:
            edited["edited_message"]["entities"] = [
                {"type": "mention", "offset": 0, "length": len("@yuki_test")}
            ]
        await env.gateway.receive(edited)
        await drain(env)
        with sqlite3.connect(make_url(database.url).database) as sql:
            dumped = "\n".join(sql.iterdump())
            assert FIRST not in dumped and SECOND not in dumped
            assert "已隐藏" in dumped
        assert len(env.model.requests) == requests
        assert FIRST not in caplog.text and SECOND not in caplog.text
    _artifact("inline-telegram-edit", {"redacted": True, "replayed": False})
