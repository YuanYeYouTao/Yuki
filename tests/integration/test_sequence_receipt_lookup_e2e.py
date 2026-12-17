"""Look up a real multipart send after losing a platform confirmation."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from tests.support.social_identity_cases import social_env

from yuki.social.models import SocialError
from yuki.social.repository import model_status

EVIDENCE = Path(__file__).resolve().parents[2] / "test-results" / "sequence-receipts"


@pytest.mark.parametrize("lost", [0, 1, 2, 3])
async def test_sequence_receipt_follows_physical_parts(database, tmp_path, monkeypatch, lost):
    env = await social_env(database, tmp_path)
    attempts = []
    original = env.bot.call_api

    async def send(action, **arguments):
        if action == "send_group_msg":
            attempts.append(action)
            if len(attempts) == lost:
                raise TimeoutError("lost confirmation")
        return await original(action, **arguments)

    async def snapshot():
        return SimpleNamespace(
            reply=SimpleNamespace(
                hard_max_messages=10,
                max_qq_message_chars=300,
                delay_min_seconds=0,
                delay_max_seconds=0,
            )
        )

    monkeypatch.setattr(env.bot, "call_api", send)
    env.service.runtime_config = SimpleNamespace(snapshot=snapshot)
    payload = {"text": "one report\nsecond report\nthird report"}
    initial = await env.service.execute("send", payload, env.context)
    expected = ["succeeded"] * 3
    if lost:
        expected[lost - 1 :] = ["uncertain"] + ["prepared"] * (3 - lost)
    assert [part["status"] for part in initial["parts"]] == expected
    query = {"target": {"operation_id": initial["operation_id"]}}
    receipts = []
    for _ in range(2):
        reply = await env.service.execute("read_chat", query, env.context)
        receipts.append(reply["receipt"])
    with pytest.raises(SocialError, match="history_receipt_unavailable"):
        await env.service.execute(
            "read_chat", query, replace(env.context, conversation_id=str(uuid4()))
        )
    assert len(attempts) == (lost or 3)
    assert receipts[0] == receipts[1]
    view = receipts[0]
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / f"lost-{lost}.json").write_text(
        json.dumps({"receipt": view, "attempts": len(attempts)}, indent=2), encoding="utf-8"
    )
    # The durable facts above stay raw; the model view names them in its four words (#876).
    assert view["receipt_status"] == model_status(initial["status"])
    assert [part["status"] for part in view["parts"]] == [model_status(s) for s in expected]
    assert [part.get("event_id") for part in view["parts"]] == [
        part.get("event_id") for part in initial["parts"]
    ]
    assert "report" not in json.dumps(view)
