"""Long sends stay within the per-message limit on the real QQ outbound path.

Failure cases, written before the fix (#782):
- plain text longer than hard_max × limit: the last QQ message carries the whole
  remainder, far over the per-message limit;
- the same text after a native mention (the mention-aware split) does the same;
- a part loses, repeats or reorders text, or the mention moves off the first part;
- many short lines stop being grouped into at most hard_max messages.
"""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from tests.support.social_identity_cases import social_env

LIMIT, HARD_MAX = 200, 2
BODY = "".join(f"{index:04d}" for index in range(250))  # 1000 chars, no break points


def runtime(env):
    reply = SimpleNamespace(
        hard_max_messages=HARD_MAX,
        max_qq_message_chars=LIMIT,
        delay_min_seconds=0,
        delay_max_seconds=0,
    )
    return replace(env.context, runtime_snapshot=SimpleNamespace(reply=reply))


def sent(env):
    return [params["message"] for action, params in env.bot.calls if action == "send_group_msg"]


def text_of(message):
    return "".join(part["data"]["text"] for part in message if part["type"] == "text")


@pytest.mark.parametrize("mention", [False, True])
async def test_text_beyond_hard_max_still_respects_the_message_limit(database, tmp_path, mention):
    env = await social_env(database, tmp_path)
    prefix = f"@{{account:{env.account}}} " if mention else ""
    env.bot.calls.clear()
    result = await env.service.execute("send", {"text": prefix + BODY}, runtime(env))
    assert result["status"] == "succeeded"
    messages = sent(env)
    assert len(messages) > HARD_MAX
    assert all(len(text_of(message)) <= LIMIT for message in messages)
    assert "".join(text_of(message) for message in messages).strip() == BODY
    mentions = [[part for part in message if part["type"] == "at"] for message in messages]
    assert mentions[0] == ([{"type": "at", "data": {"qq": "10001"}}] if mention else [])
    assert not any(mentions[1:])


async def test_short_lines_are_still_grouped_into_hard_max_messages(database, tmp_path):
    env = await social_env(database, tmp_path)
    lines = [f"第{index}行" for index in range(9)]
    env.bot.calls.clear()
    result = await env.service.execute("send", {"text": "\n".join(lines)}, runtime(env))
    assert result["status"] == "succeeded"
    messages = sent(env)
    assert len(messages) == HARD_MAX
    assert "\n".join(text_of(message) for message in messages).split("\n") == lines
