"""Pairing is private, deduplicated at its real transport, and outside chat history.

Failure cases before implementation: a disabled group answers a link request; a disabled
person or a bot gets an answer; a duplicate after restart, concurrent arrival or code
expiry mints another code/sends another copy; a different peer using the same native
number is mistaken for a replay; the normal command quota is bypassed. First-time
redemption must still precede auto-enrolment; neither code nor input goes to the model.
"""

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import delete
from tests.support.manage_scene import MEMBER, OWNER, ManageScene

from yuki.client_api.db_models import ClientLinkCodeModel
from yuki.identity.db_models import CanonicalPersonModel
from yuki.persistence.models import ChatEventModel
from yuki.services.rate_limit import SlidingWindowRateLimiter

pytestmark = pytest.mark.usefixtures("loopback_provider")


@pytest.fixture
async def scene(database, tmp_path):
    async with ManageScene(database, tmp_path) as bot:
        yield bot


@pytest.fixture
def record(request):
    facts = {}
    yield facts
    root = Path("test-results/phase1-pairing")
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{request.node.name}.json").write_text(json.dumps(facts, indent=2) + "\n")


async def issued(scene):
    return [r for r in await scene.receipts() if r.operation_kind == "client.link_code"]


async def test_duplicate_private_issue_across_restart_without_code_or_chat_replay(scene, record):
    incoming = scene.event("/ai link", user=MEMBER)
    results = await asyncio.gather(scene.deliver(incoming), scene.deliver(incoming))
    record["concurrent_sends"] = sum(r.sent_messages for r in results)
    record["codes"] = len(await scene.rows(ClientLinkCodeModel))
    assert record == {"concurrent_sends": 1, "codes": 1}
    # Reconnect accounting relies on this result, including the concurrent loser.
    assert sorted(r.reason for r in results) == ["client_link", "duplicate_delivery"]
    assert len(await issued(scene)) == 1
    await scene.close()
    async with scene.database.immediate_session() as session:
        await session.execute(delete(ClientLinkCodeModel))
    await scene.start()
    replay = await scene.deliver(incoming)
    record["resent_after_restart"] = replay.sent_messages
    assert replay.reason == "duplicate_delivery"
    assert not replay.sent_messages and not await scene.rows(ClientLinkCodeModel)
    # Same native number, distinct private namespace.
    other = scene.event("/ai link", user=OWNER)
    other.message_id = incoming.message_id
    assert (await scene.deliver(other)).sent_messages == 1
    record["issuances"] = len(await issued(scene))
    assert record["issuances"] == 2
    assert not await scene.rows(ChatEventModel) and not scene.chats


async def test_command_budget_applies_before_issue_and_group_hint(scene, record):
    scene.app.processor._rate_limiter = SlidingWindowRateLimiter(per_user=1, per_group=10)
    assert (await scene.deliver(scene.event("/ai ping", user=MEMBER))).sent_messages
    start = len(scene.bot.calls)
    result = await scene.deliver(scene.event("/ai link", user=MEMBER))
    record["sends"] = result.sent_messages
    record["issued"] = len(await issued(scene))
    assert not record["issued"] and not scene.sent(start)
    first = await scene.deliver(scene.event("/ai link", user=OWNER, group=True))
    second = await scene.deliver(scene.event("/ai link", user=OWNER, group=True))
    assert first.sent_messages and not second.sent_messages
    assert not await scene.rows(ClientLinkCodeModel) and not scene.chats


async def test_disabled_group_silent_and_disabled_person_cannot_issue(scene, record):
    await scene.deliver(scene.event("/ai off", group=True))
    baseline = len(await scene.rows(ChatEventModel))
    reply = await scene.deliver(scene.event("/ai link", group=True, user=MEMBER))
    async with scene.database.immediate_session() as session:
        person = await session.get(CanonicalPersonModel, scene.member)
        person.enabled = False
    private = await scene.deliver(scene.event("/ai link", user=MEMBER))
    record.update(group_sends=reply.sent_messages, private_sends=private.sent_messages)
    assert not any(record.values())
    assert not await issued(scene) and not await scene.rows(ClientLinkCodeModel)
    assert not scene.chats and len(await scene.rows(ChatEventModel)) == baseline


async def test_fresh_account_redemption_remains_pre_admission_and_single_use(scene, record):
    source = scene.event("/ai link", user=OWNER)
    await scene.deliver(source)
    code = (await scene.rows(ClientLinkCodeModel))[0]
    assert code.used_at is None
    before = len(await scene.rows(CanonicalPersonModel))
    # Use a genuine issued code obtained from the fake platform, never a database hash.
    secret = scene.sent()[-1].split("：", 1)[1].split("（", 1)[0]
    claim = scene.event("/ai link " + secret, user=88108810)
    results = await asyncio.gather(scene.deliver(claim), scene.deliver(claim))
    assert (await scene.rows(ClientLinkCodeModel))[0].used_at is not None
    replay = await scene.deliver(claim)
    record.update(first=sum(r.sent_messages for r in results), replay=replay.sent_messages)
    assert record["first"] == 1 and not replay.sent_messages
    assert not scene.chats and not await scene.rows(ChatEventModel)
    assert len(await scene.rows(CanonicalPersonModel)) == before
    assert all(secret not in (r.effective_state_json or "") for r in await scene.receipts())


def test_legacy_command_receipts_upgrade_and_downgrade(tmp_path, monkeypatch, record):
    """Keep original UUIDs, don't guess ingress for older receipts, verify indexed lookup."""
    import sqlite3
    from contextlib import closing
    from uuid import uuid4

    from alembic import command
    from alembic.config import Config

    path = tmp_path / "before.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    config = Config("alembic.ini")
    command.upgrade(config, "0192")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            """INSERT INTO control_command_receipts(
                    principal_id,request_id,payload_hash,status,problem_code,created_at,updated_at)
                    VALUES(?,?,?,'failed','unavailable',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            (str(uuid4()), str(uuid4()), "0" * 64),
        )
        old = db.execute("select * from control_command_receipts").fetchall()
    command.upgrade(config, "head")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT ingress_fingerprint FROM control_command_receipts"
        ).fetchall() == [(None,)]
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM control_command_receipts "
            "WHERE ingress_fingerprint=?",
            ("1" * 64,),
        ).fetchall()
        record["plan"] = [r[3] for r in plan]
        assert all("SCAN" not in x for x in record["plan"])
    command.downgrade(config, "0192")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select * from control_command_receipts").fetchall() == old


@pytest.mark.parametrize("change", ["transfer", "first_binding", "paused", "disabled"])
async def test_pairing_cannot_follow_a_changed_account_across_preparation(
    scene, record, monkeypatch, change
):
    """A prepared proof cannot let a later owner redeem or merge with the issuer."""
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime

    from tests.support.canonical_identity import ensure_person

    from yuki.identity.canonical_repository import find_identity_binding
    from yuki.identity.person_identity import current_person_id

    await scene.deliver(scene.event("/ai link", user=OWNER))
    secret = scene.sent()[-1].split("：", 1)[1].split("（", 1)[0]
    sender = 88108811 if change == "first_binding" else MEMBER
    identities = scene.app.processor._client_links.identities
    write = scene.database.immediate_session
    taken = None

    @asynccontextmanager
    async def changed_owner():
        nonlocal taken
        if taken is None:
            async with write() as writer:
                if change == "first_binding":
                    taken = await ensure_person(writer, str(sender))
                else:
                    old = await find_identity_binding(writer, str(sender))
                    taken = old.person_id
                    if change == "transfer":
                        taken = await ensure_person(writer, "88108812")
                        await identities.transfer_binding(writer, old, taken, now=datetime.now(UTC))
                    elif change == "paused":
                        old.status = "disabled"
                    else:
                        (await writer.get(CanonicalPersonModel, old.person_id)).enabled = False
        async with write() as writer:
            yield writer

    monkeypatch.setattr(scene.database, "immediate_session", changed_owner)
    await scene.deliver(scene.event("/ai link " + secret, user=sender))
    assert taken is not None
    async with scene.database.read_session() as reader:
        record["owner_preserved"] = await current_person_id(reader, taken) == taken
    record["unused"] = (await scene.rows(ClientLinkCodeModel))[0].used_at is None
    assert record["owner_preserved"] and record["unused"]
    assert not await scene.rows(ChatEventModel) and not scene.chats
