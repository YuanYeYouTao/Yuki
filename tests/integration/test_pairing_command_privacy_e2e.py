"""Native edits and replies reach the real ledger and model with synthetic data.

Failure matrix before implementation:
* Editing a regular Telegram message into a pairing request must preserve its
  event identity without staging a claim or recording the pairing argument.
* A reply to an off-ledger request must not resurrect its code in the quote,
  model input, delivery or event metadata, including a native Bot mention.
* Literal prose about the command and a mention of another account remain
  normal chat. The original private request/claim path is exercised separately.
"""

import json

import pytest
from sqlalchemy import select
from tests.integration.test_pairing_ingress_e2e import record as record
from tests.integration.test_telegram_event_edits import _edit
from tests.integration.test_telegram_runtime import drain, update
from tests.integration.test_telegram_runtime import telegram_env as telegram_env

from yuki.client_api.db_models import ClientLinkCodeModel
from yuki.persistence.models import ChatEventModel


@pytest.mark.parametrize("case", ["edit", "quote", "bot_mention", "member_mention", "prose"])
async def test_native_pairing_argument_in_history(telegram_env, database, case, record):
    env = telegram_env
    sample = "SYNTHETIC-PAIRING-ARGUMENT"
    command = f"/Ai LiNk {sample}"
    current = update(3, text="看看刚刚的消息")
    if case == "edit":
        await env.gateway.receive(update(1))
        await drain(env)
        async with database.read_session() as session:
            source_id = await session.scalar(
                select(ChatEventModel.id).where(ChatEventModel.origin_key == "42:1")
            )
        before = len(env.model.requests)
        await env.gateway.receive(_edit(2, command))
        await drain(env)
        assert len(env.model.requests) == before
    else:
        quoted = update(1, text=command)["message"]
        if case in {"bot_mention", "member_mention"}:
            token = "@yuki_test" if case == "bot_mention" else "@other"
            quoted.update(
                text=f"{token} {command}",
                entities=[{"type": "mention", "offset": 0, "length": len(token)}],
            )
        if case == "prose":
            quoted["text"] = "请说明命令 " + command
        current["message"]["reply_to_message"] = quoted

    await env.gateway.receive(current)
    await drain(env)
    async with database.read_session() as session:
        rows = list(await session.scalars(select(ChatEventModel)))
        assert not await session.scalar(select(ClientLinkCodeModel.id))
    if case == "edit":
        assert source_id and any(row.id == source_id and row.content != "hello" for row in rows)
    assert any(row.origin_key == "42:3" for row in rows) and env.model.requests
    visible = case in {"member_mention", "prose"}
    record.update(
        in_ledger=any(sample in row.content or sample in row.segments_json for row in rows),
        in_model=any(
            sample in (message.content or "")
            for request in env.model.requests
            for message in request.messages
        ),
        in_delivery=sample in json.dumps(env.wire),
    )
    assert record == {"in_ledger": visible, "in_model": visible, "in_delivery": False}
