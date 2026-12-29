"""C1–C3. A new device knows only its own history. Reads never submit work.

Exercise running, ended, missing acknowledgement and silent/unknown alongside
confirmed output. Cross-person IDs, reused UUIDs, deleted events and revocation
between snapshots must not disclose a request. Verify post-commit hints survive
coalescing with other changes. Leave synthetic facts for replay.
"""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from tests.integration.test_client_continuation import cli, live
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_app_messages import app_env as app_fixture
from tests.unit.test_app_messages import drain
from tests.unit.test_client_api import bearer, pair, person_and_code
from tests.unit.test_client_works import owner

from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.views import ClientViews
from yuki.client_api.works import ClientWorks
from yuki.client_sdk import Outbox, PersonalClient
from yuki.persistence.models import ChatEventModel

admin = admin_fixture
app_env = app_fixture


def evidence(name, **facts):
    out = Path("test-results/phase2/client")
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps(facts, indent=2) + "\n")


async def send(env, token, uid):
    response = await env.client.post(
        "/client/v1/messages",
        headers=bearer(token),
        json={"request_id": uid, "text": "Original request", "attachments": []},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.parametrize("first", ["prepared", "failed"])
async def test_legacy_sequence_counts_unattempted_slots_once(app_env, database, first):
    """0187 has only the original slot keys. Keep the same turn's separate send."""
    from sqlalchemy import text

    from yuki.social.repository import sequence_prefix

    env = app_env
    device, _ = await owner(env, database)
    actor = await env.identity.authenticate(device["token"])
    uid = str(uuid4())
    event = (await send(env, device["token"], uid))["event_id"]
    await drain(env)
    calls = len(env.calls)
    headers = bearer(device["token"])
    path = f"/client/v1/events/{event}/request"
    original = (await env.client.get(path, headers=headers)).json()["data"]
    assert len(original["result_event_ids"]) == 1
    prefix = sequence_prefix("old")
    async with database.immediate_session() as session:
        for key, action, state, count in (
            ("old", "send_message_sequence", first, 2),
            (prefix + "0", "send_message", first, None),
            (prefix + "1", "send_message", "prepared", None),
        ):
            await session.execute(
                text("""
                    INSERT INTO social_operation_receipts
                        (id, source_turn_id, tool_call_id, source_conversation_id, action,
                         payload_hash, target_kind, target_id, status, created_at, updated_at,
                         planned_parts)
                    VALUES (:id, :turn, :key, :conversation, :action, 'hash', 'person', :person,
                            :state, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, :count)
                """),
                dict(
                    id=str(uuid4()),
                    turn=f"{actor.conversation_id}:event:{event}",
                    key=key,
                    conversation=actor.conversation_id,
                    action=action,
                    person=actor.person_id,
                    state=state,
                    count=count,
                ),
            )
    for url in (path, f"/client/v1/requests/{uid}"):
        result = (await env.client.get(url, headers=headers)).json()["data"]
        deliveries = result["deliveries"]
        evidence(f"legacy-{first}", deliveries=deliveries, calls=len(env.calls) - calls)
        assert result["result_event_ids"] == original["result_event_ids"]
        assert len(env.calls) == calls
        assert len(deliveries) == 2
        assert original["deliveries"][0] in deliveries
        assert {
            "total": 2,
            "parts": [
                {"index": 0, "status": "not_sent" if first == "prepared" else first},
                {"index": 1, "status": "not_sent"},
            ],
        } in deliveries


async def test_from_synced_history_without_local_request(app_env, database, tmp_path):
    env = app_env
    a, _ = await owner(env, database)
    actor = await env.identity.authenticate(a["token"])
    code = await env.identity.issue_for_device(actor, str(uuid4()))
    b = await pair(env.client, code["code"])
    _, code = await person_and_code(env.client)
    stranger = await pair(env.client, code)
    uid = str(uuid4())
    submitted = await send(env, a["token"], uid)
    await drain(env)
    await send(env, stranger["token"], uid)
    await drain(env)
    calls = len(env.calls)
    headers = bearer(b["token"])
    result = await env.client.get(
        f"/client/v1/conversations/{actor.conversation_id}/events", headers=headers
    )
    original, answer = result.json()["data"]["items"]
    event = original["event_id"]
    assert event == submitted["event_id"]
    path = f"/client/v1/events/{event}/request"
    receipt = await env.client.get(path, headers=headers)
    assert receipt.status_code == 200, receipt.text
    facts = receipt.json()["data"]
    assert facts["turn"]["state"] == "ended"
    assert facts["result_event_ids"] == [answer["event_id"]]
    assert facts["deliveries"] == [
        {
            "total": 1,
            "parts": [
                {
                    "index": 0,
                    "event_id": answer["event_id"],
                    "conversation_id": actor.conversation_id,
                    "status": "succeeded",
                }
            ],
        }
    ]
    assert (await env.client.get(path, headers=bearer(stranger["token"]))).status_code == 404
    outbound = f"/client/v1/events/{answer['event_id']}/request"
    assert (await env.client.get(outbound, headers=headers)).status_code == 404
    state = tmp_path / "new.sqlite"
    async with live(env.app) as url:
        by_event = await cli(url, state, b["token"], "receipt", str(event))
        assert by_event == facts
        client = PersonalClient(url, b["token"], Outbox(state), http=env.client)
        assert await client.query(uid) == facts
        assert await client.receipt(event) == facts
        with pytest.raises(KeyError):
            client.outbox.get(uid)
    assert calls == len(env.calls)
    evidence("history", event=event, deliveries=facts["deliveries"], calls=calls)


@pytest.mark.parametrize("lost", ["device", "event"])
async def test_receipt_rechecks_visibility_after_first_snapshot(
    app_env, database, monkeypatch, lost
):
    env = app_env
    a, _ = await owner(env, database)
    actor = await env.identity.authenticate(a["token"])
    uid = str(uuid4())
    sent = await send(env, a["token"], uid)
    await drain(env)
    prompts = env.service.requests.prompts
    projection = prompts.projection
    other, _ = await person_and_code(env.client)

    async def change_between_snapshots(*args, **kwargs):
        result = await projection(*args, **kwargs)
        async with database.immediate_session() as session:
            if lost == "device":
                device = await session.get(ClientDeviceModel, actor.device_id)
                device.revoked_at = datetime.now(UTC)
            else:
                event = await session.get(ChatEventModel, sent["event_id"])
                event.author_person_id = other
        return result

    monkeypatch.setattr(prompts, "projection", change_between_snapshots)
    res = await env.client.get(f"/client/v1/requests/{uid}", headers=bearer(a["token"]))
    assert res.status_code in {401, 403, 404} and "result_event_ids" not in res.text
    evidence(lost, http=res.status_code)


async def test_delivery_hint_survives_message_in_same_commit_batch(app_env, database):
    env = app_env
    a, _ = await owner(env, database)
    actor = await env.identity.authenticate(a["token"])
    views = ClientViews(env.identity, ClientWorks(env.identity, env.gateway, external_agents=None))
    stream = views.stream(actor)
    async with asyncio.timeout(10):
        try:
            assert "event: sync" in await anext(stream)
            sent = await send(env, a["token"], str(uuid4()))
            await drain(env)
            frames = []
            while not {"conversation", "receipts"}.issubset(frames):
                frame = await anext(stream)
                for line in frame.splitlines():
                    if line.startswith("event: "):
                        frames.append(line.removeprefix("event: "))
                    if line.startswith("data: ") and frames[-1] == "receipts":
                        assert "delivery" in json.loads(line.removeprefix("data: "))["areas"]
            evidence("mixed", frames=frames, event=sent["event_id"])
        finally:
            await stream.aclose()


def test_upgrade_original_receipt_reference_without_historical_rewrite(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing

    from alembic import command
    from alembic.config import Config

    path = tmp_path / "old.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path.as_posix()}")
    config = Config("alembic.ini")
    command.upgrade(config, "0187")
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("pragma foreign_key_check").fetchall() == []
        assert conn.execute("pragma integrity_check").fetchone() == ("ok",)
        conn.execute("select client_request_id from canonical_event_receipts limit 1")
        plan = conn.execute(
            "explain query plan select request_id from control_command_receipts "
            "where operation_kind='client.message' and result_resource_id=?",
            ("1",),
        ).fetchall()
        assert not any("SCAN control_command_receipts" in row[-1] for row in plan)
        evidence("migration", plans=plan)


async def test_watch_one_finished_message_reopens_only_its_receipt(app_env, database, tmp_path):
    """After result, an acknowledgement changes without a conversation or Work revision."""
    from yuki.persistence.commit_hints import mark_change

    env = app_env
    device, _ = await owner(env, database)
    actor = await env.identity.authenticate(device["token"])
    async with live(env.app) as url:
        state = Outbox(tmp_path / "watched.sqlite")
        client = PersonalClient(url, device["token"], state)
        try:
            uid = await client.prepare_message("single original request")
            await client.submit(uid)
            await drain(env)
            ended = await client.resolve(uid)
            assert ended["state"] == "result"
            event = ended["result"]["event_id"]
            watch = client.watch(event_id=event)
            try:
                async with asyncio.timeout(10):
                    first = await anext(watch)
                    assert first["event_id"] == event
                    async with database.immediate_session() as session:
                        message = await session.get(ChatEventModel, first["result_event_ids"][0])
                        message.visual_summary = "late metadata for the same delivery"
                        mark_change(session, "delivery", conversation=actor.conversation_id)
                    updated = await anext(watch)
                    assert updated["result_event_ids"] == first["result_event_ids"]
                    assert client.snapshot == {} and client.events == {}
                    assert state.get(uid) == ended
                    assert len(env.calls) == 2
                    evidence("watch", event=event, result=updated["result_event_ids"])
            finally:
                await watch.aclose()
        finally:
            await client.close()


async def test_approvals_refresh_candidate_names_without_refreshing_all_messages(app_env, database):
    """A profile change affects the picker even without a new conversation cursor."""
    from yuki.identity.person_identity import rename_person

    env = app_env
    device, person = await owner(env, database)
    actor = await env.identity.authenticate(device["token"])
    views = ClientViews(env.identity, ClientWorks(env.identity, env.gateway, external_agents=None))
    stream = views.stream(actor)
    try:
        async with asyncio.timeout(10):
            assert "event: sync" in await anext(stream)
            async with database.immediate_session() as session:
                await rename_person(session, person, "New display name", now=datetime.now(UTC))
            frame = await anext(stream)
            assert "event: receipts" in frame
            assert "agent-shares" in frame and "computer-access" in frame
            assert "New display name" not in frame and "delivery" not in frame
            evidence("directory", frame=frame)
    finally:
        await stream.aclose()


async def test_committed_turn_beats_lingering_app_callback(app_env, database, monkeypatch):
    """C3. The last hint can arrive while the gateway still owns its settling task."""
    env = app_env
    owner_a, _ = await owner(env, database)
    uid = str(uuid4())
    finish = env.gateway.on_finished
    committed, release = asyncio.Event(), asyncio.Event()

    async def held(*args):
        await finish(*args)
        committed.set()
        await release.wait()

    monkeypatch.setattr(env.gateway, "on_finished", held)
    try:
        sent = await send(env, owner_a["token"], uid)
        await asyncio.wait_for(committed.wait(), 10)
        path = f"/client/v1/events/{sent['event_id']}/request"
        result = await env.client.get(path, headers=bearer(owner_a["token"]))
        facts = result.json()["data"]
        assert env.gateway.tasks
        evidence("last-hint", turn=facts["turn"], confirmed=facts["result_event_ids"])
        assert facts["turn"]["state"] == "ended"
        assert len(facts["result_event_ids"]) == 1
    finally:
        release.set()
        await drain(env)
