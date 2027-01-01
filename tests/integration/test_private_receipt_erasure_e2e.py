"""#792. Erasure must remove original private bodies from the Social outbox.

A confirmed, uncertain or not-yet-claimed send can retain a prepared text copy
after its private conversation was deleted. Split sends can retain both parent and
child copies. Erasure must not destroy original physical outcome facts, revoke
other people's receipts, or attempt another native call at recovery.
"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.integration.test_social_outbox_recovery_e2e import scene
from tests.support.event_seed import seed_scoped_event
from tests.unit.test_acp_resource_cleanup import CleanupClient

from yuki.domain.conversations import ConversationScope
from yuki.gateway.social import TransportReceipt
from yuki.persistence.people_repository import PeopleRepository
from yuki.social.db_models import SocialOperationModel


def _save(state, result):
    out = Path("test-results/group-forget-scope")
    out.mkdir(parents=True, exist_ok=True)
    (out / f"private-receipts-{state}.json").write_text(json.dumps(result, indent=2) + "\n")


@pytest.mark.parametrize("state", ["prepared", "uncertain", "succeeded", "split"])
async def test_private_receipt_erase(database, tmp_path, monkeypatch, state):
    env = await scene(database, tmp_path, {"calls": []})
    assert await env.router.cas_takeover_person(env.person) == "taken"
    marker = "private-delivery-body"
    private = await seed_scoped_event(
        env.service.writer,
        scope=ConversationScope.private("80001", "10001"),
        origin_key="private-in",
        sender_user_id="10001",
        direction="inbound",
        content=marker,
    )
    context = replace(
        env.context,
        turn_id="private-turn",
        conversation_id=private.event.canonical_conversation_id,
        trigger_event_id=private.event.id,
        space_id=None,
    )
    args = {
        "target": {"person_id": env.person},
        "text": marker + ("\nsecond" if state == "split" else ""),
    }
    native = env.bot.call_api

    async def lost(*args, **kwargs):
        await native(*args, **kwargs)
        raise TimeoutError

    prepare = env.service.receipts.prepare

    async def stop(*args, **kwargs):
        await prepare(*args, **kwargs)
        raise asyncio.CancelledError

    if state == "uncertain":
        monkeypatch.setattr(env.bot, "call_api", lost)
    if state == "prepared":
        monkeypatch.setattr(env.service.receipts, "prepare", stop)
        with pytest.raises(asyncio.CancelledError):
            await env.service.execute("send", args, context)
    else:
        await env.service.execute("send", args, context)
    calls = len(env.bot.calls)

    async def facts():
        async with database.read_session() as reader:
            operations = await reader.scalars(select(SocialOperationModel))
            return {
                row.id: (
                    row.status,
                    row.original_event_id,
                    row.platform_reference,
                    row.payload_hash,
                    marker in (row.prepared_json or "")
                    or marker in (row.dispatch_source_json or ""),
                )
                for row in operations
            }

    before = await facts()
    assert before and any(row[-1] for row in before.values())
    assert await PeopleRepository(database).delete_person_id(env.person, CleanupClient(database))
    await env.service.receipts.recover_interrupted()
    await env.service.resume_deliveries()
    after = await facts()
    result = {
        "outcomes": sorted(row[0] for row in after.values()),
        "copies": sum(row[-1] for row in after.values()),
        "new_calls": len(env.bot.calls) - calls,
    }
    _save(state, result)
    assert not result["new_calls"] and not result["copies"]
    for identity, row in before.items():
        if row[0] in ("succeeded", "uncertain"):
            assert after[identity][:-1] == row[:-1]
        if row[0] == "uncertain":
            settled = await env.service.settle_delivery(identity, TransportReceipt("12345"))
            assert settled.status == "succeeded" and settled.event_id is None
            assert len(env.bot.calls) == calls
