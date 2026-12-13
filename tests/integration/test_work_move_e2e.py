"""Personal moves through HTTP, paid requests and the real send path.

Failure matrix before implementation:
- A group or a different Person can take over the destination.
- Moving re-runs a model, resets a counter, changes execution identity or loses the lease.
- Two writers using the same observed move both win, or a replay moves it back.
- The first and later plans use the old disconnected default, or the new location
  hijacks an explicit target. A short read of the other chat leaks its history.
- File/sequence parts may be redirected after admission. A reset or reassigned
  destination must not redirect the send silently.
- After a move, the exact Telegram answer can wake the root but sending a
  native reply to that answer still tries to use the unavailable QQ chat.
- A worker completing later loses its true root; a reader confuses the current
  location with the original conversation or attributes a send twice.
Artifacts contain only synthetic observations; wire calls use the local provider.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from tests.integration.test_current_material_main_contract import _catalog, _deployment, _profile
from tests.integration.test_model_invocation_request_kind_e2e import Wire, oracle, tool
from tests.support.correctness_wire import KINDS

from yuki.client_api.http import attach_client_api
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import ChatResponse
from yuki.identity.canonical_repository import create_presence, find_identity_binding
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.pool import ModelClientPool
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work

SOURCE = ("SOURCE_HISTORY " + "earlier unrelated source detail. " * 110).strip()
OTHER = ("UNRELATED_DEST " + "private destination notes. " * 135).strip()
N = 3
ANSWER = "FINAL_REVIEW_ANSWER"


def supplement(i):
    # A lasting constraint followed by replaceable snapshots. Synthetic oracle only.
    return f"INPUT_{i:02d} " + ("KEEP_NO_PUBLISH " if i == 1 else "") + "snapshot data. " * 64


async def telegram_target(database, app, owner, transport):
    from tests.support.event_seed import seed_scoped_event

    from yuki.domain.conversations import ConversationScope
    from yuki.gateway.providers.telegram import TelegramClient
    from yuki.identity.canonical_repository import ensure_account, replace_assignment
    from yuki.identity.db_models import CanonicalPersonModel
    from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork

    bot = TelegramClient("local-test", client=transport)
    await bot.get_me()
    now = datetime.now(UTC)
    async with database.immediate_session() as writer:
        person = await writer.get(CanonicalPersonModel, owner)
        account = await ensure_account(writer, "42", platform="telegram", now=now)
        await replace_assignment(writer, account, None, person, now=now)
        presence = await create_presence(
            writer, external_account_id=bot.self_id, platform="telegram", now=now
        )
    app.gateway_registry.connect(bot, provider_id="telegram", presence_id=presence.id)
    original = await seed_scoped_event(
        ScopedEventLedgerUnitOfWork(database),
        scope=ConversationScope.private(bot.self_id, "42", platform="telegram"),
        origin_key="telegram-background",
        sender_user_id="42",
        direction="inbound",
        content=OTHER,
    )
    return original.event.canonical_conversation_id


@pytest.mark.parametrize(
    "kind",
    [
        "responses",
        "gemini",
        "anthropic",
        "deepseek",
        "chat",
        "chat-telegram",
        "chat-quote-telegram",
    ],
)
async def test_private_cross_entry(database, tmp_path, kind):
    label = kind
    kind = label.removesuffix("-telegram").removesuffix("-quote")
    sent = []

    def endpoint(request):
        method = request.url.path.rsplit("/", 1)[-1]
        params = json.loads(request.content)
        if method == "getMe":
            result = {"id": 80001, "is_bot": True, "username": "offline"}
        elif method == "sendMessage":
            sent.append(params)
            result = {"message_id": 201 + len(sent), "chat": {"id": params["chat_id"]}}
        elif method == "sendChatAction":
            result = True
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"ok": True, "result": result})

    script = []

    def respond(request):
        assert oracle(request) == "main"
        return script.pop(0)

    provider = FakeLLMProvider(respond)
    async with (
        Wire(database, provider, kind) as wire,
        httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as tg,
    ):
        app, qq, message, sender = await _deployment(database, tmp_path, provider)
        try:
            _, vendor, protocol = KINDS[kind]
            profile = _profile().model_copy(
                update={
                    "provider": vendor,
                    "protocol": protocol,
                    "model": "synthetic-model",
                }
            )
            app.models.apply_catalog(
                _catalog(profile), ModelClientPool(injected_profiles={"main": provider})
            )
            async with database.immediate_session() as session:
                await create_presence(
                    session, external_account_id="yuki-app", platform="app", now=datetime.now(UTC)
                )
            await app.app_gateway.start()
            async with database.read_session() as session:
                owner = (await find_identity_binding(session, "10001")).person_id
            issued = await app.client_api.identity.issue_for_operator(
                owner, str(uuid4()), str(uuid4())
            )
            api = FastAPI()
            attach_client_api(api, lambda: app.client_api)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=api), base_url="http://local/client/v1/"
            ) as client:
                device = (
                    (
                        await client.post(
                            "pair", json={"code": issued["code"], "device_label": "offline"}
                        )
                    )
                    .raise_for_status()
                    .json()["data"]
                )
                client.headers["Authorization"] = "Bearer " + device["token"]
                target = (
                    (await client.get("me")).raise_for_status().json()["data"]["conversation_id"]
                )
                if label.endswith("-telegram"):
                    target = await telegram_target(database, app, owner, tg)
                markers = await run_case(
                    database,
                    app,
                    qq,
                    message,
                    sender,
                    wire,
                    script,
                    client,
                    target,
                    outbox_path=tmp_path / "sdk.db",
                    quote="quote" in label,
                )
            if "quote" in label:
                assert [p["text"] for p in sent] == ["Need confirmation?", ANSWER]
                assert sent[1]["reply_parameters"] == {"message_id": 203}
            elif label.endswith("-telegram"):
                assert [(part["chat_id"], part["text"]) for part in sent] == [("42", ANSWER)]
            # A canonicalized comparison separates the fixed declaration from
            # the provider's message vector. It does not predict billed tokens.
            bodies = [m["body"] for m in markers]
            field = next(k for k in ("input", "messages", "contents") if k in bodies[0])
            vectors = [[encode(item) for item in body[field]] for body in bodies]
            fixed = [encode({k: v for k, v in body.items() if k != field}) for body in bodies]
            record = {
                "canonical_body_bytes": [len(encode(b)) for b in bodies],
                "stable_static_fields": len(set(fixed)) == 1,
                "static_bytes": len(fixed[0]),
                "message_bytes": [sum(map(len, seq)) for seq in vectors],
                "common_complete_message_bytes": [common_items(a, b) for a, b in pairwise(vectors)],
                "provider": label,
                "telegram_sends": len(sent),
                "wakes": len(markers),
                "stable_session": len({m["headers"]["x-session-id"] for m in markers}) == 1,
                "destination_history_shared": any(
                    b"UNRELATED_DEST" in encode(m["body"]) for m in markers
                ),
            }
            assert not record["destination_history_shared"]
            path = Path("test-results/work-rewrite") / f"move-{label}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(record, indent=2, sort_keys=True))
        finally:
            await app.lifecycle._close_entries(app.lifecycle._entries)


async def run_case(
    database, app, qq, message, sender, wire, script, client, target, *, outbox_path, quote
):
    import asyncio

    from yuki.client_sdk.client import PersonalClient
    from yuki.client_sdk.outbox import Outbox

    async def private(text, key):
        await app.processor.handle(
            replace(
                message,
                ingress_key=key,
                native_message_id=key,
                text=text,
                event_type="message:private:friend",
                scope_type=ScopeType.PRIVATE,
                group_id=None,
                mentions_bot=False,
            ),
            sender,
        )

    script.append(ChatResponse("NO_REPLY", 0))
    talk = await app.processor.handle(message, sender)
    assert talk.handled
    async with database.read_session() as reader:
        message_group = await reader.scalar(
            select(ChatEventModel.canonical_conversation_id).where(
                ChatEventModel.direction == "inbound", ChatEventModel.content == message.text
            )
        )
    assert message_group
    # A real unrelated event in the destination. Never add it to the source history.
    script.append(ChatResponse("NO_REPLY", 0))
    (
        await client.post("messages", json={"request_id": str(uuid4()), "text": OTHER})
    ).raise_for_status()
    await asyncio.gather(*tuple(app.app_gateway.tasks))
    assert not script
    script.extend([tool("send", {"text": "Seed answer."}, "seed"), ChatResponse("NO_REPLY", 0)])
    await private(SOURCE, "seed")
    assert not script
    script.extend(
        [
            tool("manage_task", {"action": "start", "goal": "REVIEW_GOAL"}, "start"),
            tool("wait", {"for": [{"message": True}]}, "wait0"),
        ]
    )
    await private("Review one item. Keep the prior constraints.", "source-task")
    async with database.read_session() as reader:
        original = (
            (await reader.execute(select(work).where(work.c.state == "waiting_user")))
            .mappings()
            .one()
        )
        assert await reader.scalar(
            select(ChatEventModel.id).where(
                ChatEventModel.canonical_conversation_id == target, ChatEventModel.content == OTHER
            )
        )
    assert original["conversation_id"] != target
    assert app.gateway_registry.disconnect(qq.bot) is not None
    repo = WorkRepository(database)
    uri = f"works/{original['id']}/move"
    observed = len(wire.sent)
    command = {"request_id": str(uuid4()), "conversation_id": target, "previous_id": None}
    group_request = {**command, "request_id": str(uuid4()), "conversation_id": message_group}
    denied = await client.post(uri, json=group_request)
    assert 400 <= denied.status_code < 500

    async def move(body):
        result = await client.post(uri, json=body)
        assert result.status_code == 200, result.text
        return result.json()["data"]

    # Moving has no lifecycle transition. The original SSE reader and a cold
    # reader must still agree on its new location and its original revision.
    principal = await app.client_api.identity.authenticate(
        client.headers["Authorization"].split()[1]
    )
    views = app.client_api.views
    stream = views.stream(principal, active=True)
    try:
        assert "event: sync" in await anext(stream)
        initial = await move(command)
        async with asyncio.timeout(4):
            delta = await anext(stream)
        assert "event: work" in delta
        observation = json.loads(delta.split("data: ")[-1])
        assert observation["move_id"] == initial["id"]
        assert observation["revision"] == original["revision"]
        assert observation in (await views.sync(principal, active=True))["works"]
    finally:
        await stream.aclose()
    assert initial["conversation_id"] == target and initial["work_id"] == original["id"]
    unchanged = await repo.get(original["id"])
    assert all(
        unchanged[key] == original[key]
        for key in ("revision", "source_json", "model_requests", "state")
    )
    back = {**command, "conversation_id": original["conversation_id"], "request_id": str(uuid4())}
    assert (await client.post(uri, json=back)).status_code == 409
    # A losing request remains queryable and cannot be reused with new parameters.
    conflict = (
        (await client.get(f"requests/{back['request_id']}")).raise_for_status().json()["data"]
    )
    assert conflict["found"] and conflict["problem_code"] == "version_conflict"
    assert (await client.post(uri, json={**back, "previous_id": initial["id"]})).status_code == 409
    back.update(request_id=str(uuid4()), previous_id=initial["id"])
    again = await move(back)
    assert (await move(command)) == {**initial, "replay": True}
    view = (await client.get(f"works/{original['id']}")).raise_for_status().json()["data"]
    assert view["move"]["id"] == again["id"]

    def sdk():
        return PersonalClient(
            "http://local",
            client.headers["Authorization"].split()[1],
            Outbox(outbox_path),
            http=client,
        )

    rid = await sdk().prepare_move(original["id"], target, again["id"])
    queued_move = await sdk().submit(rid)
    assert queued_move["state"] == "result"
    last = queued_move["result"]
    assert last["id"] != initial["id"]
    assert (await sdk().submit(rid))["result"]["id"] == last["id"]
    assert len(wire.sent) == observed
    # A real Main from the second window can select one original root.
    # A stale command cannot move it again. The tools stay fixed across windows.
    for destination in (original["conversation_id"], target):
        script.extend(
            [
                tool("get_tasks", {"id": original["id"]}, "look"),
                tool(
                    "manage_task",
                    {
                        "action": "move",
                        "id": original["id"],
                        "conversation_id": destination,
                        "previous_id": last["id"],
                    },
                    "relocate",
                ),
                ChatResponse("NO_REPLY", 0),
            ]
        )
        (
            await client.post(
                "messages", json={"request_id": str(uuid4()), "text": "Move this request."}
            )
        ).raise_for_status()
        await asyncio.gather(*tuple(app.app_gateway.tasks))
        assert not script
        current = (await client.get(f"works/{original['id']}")).raise_for_status().json()["data"]
        assert current["move"]["previous_id"] == last["id"]
        assert current["result_delivery"]["conversation_id"] == destination
        last = current["move"]
    starts = []
    extra = {}
    for i in range(1, N + 1):
        if quote and i == N - 1:
            script.append(tool("send", {"text": "Need confirmation?"}, "question"))
        if quote and i == N:
            from tests.integration.test_work_reply_ownership_e2e import _match
            from tests.support.event_seed import seed_scoped_event

            from yuki.domain.conversations import ConversationScope
            from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork

            async with database.read_session() as reader:
                question = await reader.scalar(
                    select(ChatEventModel.id).where(ChatEventModel.content == "Need confirmation?")
                )
            assert question
            actual = await seed_scoped_event(
                ScopedEventLedgerUnitOfWork(database),
                scope=ConversationScope.private("80001", "42", platform="telegram"),
                origin_key="quoted-input",
                native_message_id="42:203",
                sender_user_id="42",
                direction="inbound",
                content=supplement(i),
                reply_to_event_id=question,
            )
            receipt = await _match(repo, actual.event)
            assert receipt["work_id"] == original["id"]
            extra = {"reply_to": actual.event.id}
        if i < N:
            script.append(tool("wait", {"for": [{"message": True}]}, f"wait{i}"))
        else:
            script.extend(
                [
                    tool("send", {"text": ANSWER, **extra}, "answer"),
                    tool("manage_task", {"action": "finish", "result": "Done."}, "finish"),
                ]
            )
        if not extra:
            body = {"request_id": str(uuid4()), "text": supplement(i)}
            path = f"works/{original['id']}/inputs"
            first = (await client.post(path, json=body)).raise_for_status().json()["data"]
            again = (await client.post(path, json=body)).raise_for_status().json()["data"]
            assert again == {**first, "replay": True}
        queued = await repo.get(original["id"])
        assert queued["state"] == "queued"
        before = len(wire.sent)
        await app.work_resumer.resume(queued)
        current = await repo.get(original["id"])
        assert current["state"] == ("completed" if i == N else "waiting_user"), (
            i,
            current["state"],
            current["reason"],
        )
        assert all(
            current[k] == original[k]
            for k in ("id", "source_json", "source_key", "generation", "conversation_id")
        )
        assert current["model_requests"] - queued["model_requests"] == len(wire.sent) - before
        assert not script
        starts.append(wire.sent[before])
        assert b"UNRELATED_DEST" not in encode(starts[-1]["body"])
    async with database.read_session() as reader:
        destinations = list(
            await reader.scalars(
                select(ChatEventModel.canonical_conversation_id).where(
                    ChatEventModel.direction == "outbound", ChatEventModel.content == ANSWER
                )
            )
        )
    assert destinations == [target]
    assert len({s["request"].request_chain_id for s in starts}) == N
    assert len({s["headers"]["x-session-id"] for s in starts}) == 1
    return starts


def common_items(a, b):
    size = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        size += len(x)
    return size


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
