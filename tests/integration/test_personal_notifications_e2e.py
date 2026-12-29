"""#911 real connector, two merged families, an unrelated reader and personal SSE.

Failure cases specified before implementation:
- Pure plugin KV insert/update, deletion or TTL maintenance wakes personal readers;
  rollback, missing rows or stale versions fabricate changes; private writes lose maintenance.
- Progress misses the owner, original actor, current family or related Work reader, or
  invalidates every chat. Duplicate event replays publish again. Scope leaks private IDs.
- A scoped hint swallows a different commit, a mixed event batch hides a question,
  or a stale receipt gets classified as progress. Original facts must survive a merge.
- A change in shared execution state and a different active root arrive in one
  SSE drain. A Work frame for that root hides the changed delegated child from the
  actor; forwarding the receipt separately doubles the wake count or generation.
  The same gap occurs with a terminal, standalone receipt or approval. Replaying
  an old batch must not wake any reader or advance the generation. A replayed
  approval must not broaden real progress arriving in that same batch. Two
  subscriptions for the same credential must each wake once.
  An unrelated root change on its own must not force another generic read.
- Only one device of a merged grant owner learns that an open resource approval ended.
  A grantee can answer it; an unrelated person learns of it. A real business question
  loses its eligible reader or another device can read the original device's answer.
- Grant revocation misses a merged party; stopping a run is confused with its terminal
  receipt. An operation past revocation discloses progress to the former grantee.

Real loopback TLS WebSocket with the protocol peer fixture, SQLite and ClientViews.
Write only counts, scope names and statuses, never native material, IDs or credentials.
"""

import asyncio
import json
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import update
from tests.integration.test_shared_local_agent_e2e import (
    Peer,
    _conversation,
    _pair_desktop,
    _person,
    _prompt,
    _start,
    _work,
    merge_persons,
    settled,
)
from tests.integration.test_shared_local_agent_e2e import bridge as bridge
from tests.unit.test_client_views import decode
from tests.unit.test_person_plugin_merge import setup as plugin_setup

from yuki.client_api.errors import ClientError
from yuki.client_api.views import ClientViews
from yuki.client_api.works import ClientWorks
from yuki.external_agents.computer_sharing import RECEIVE_FILES, ComputerGrants
from yuki.external_agents.db_models import AgentGrantModel, AgentOperationModel
from yuki.external_agents.sharing import AgentShares
from yuki.plugin_host.repository import PluginStateRepository, PluginVersionConflictError
from yuki.runtime.work_schema_v1 import work

RESULTS = Path(__file__).resolve().parents[2] / "test-results/phase3-followup/client"
OWNERS = ("owner", "current_owner")
ACTORS = ("actor", "current_actor")


def save(name, value):
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{name}.json").write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


@asynccontextmanager
async def capture(case):
    """Pause after sync. Measure the real wakeups and drain that batch through the stream."""
    hints = case.views.database.commit_hints
    async with AsyncExitStack() as stack:
        subscribers = {}
        for name, reader in case.readers.items():
            previous = hints.subscribers.copy()
            stream = await stack.enter_async_context(aclosing(case.views.stream(reader)))
            assert decode(await anext(stream))[0] == "sync"
            (queue,) = hints.subscribers - previous
            assert queue.empty()
            subscribers[name] = (stream, queue)
        start = hints.generation
        result = {}
        yield result
        result["generation"] = hints.generation - start
        async with asyncio.timeout(5):
            for name, (stream, queue) in subscribers.items():
                frames = []
                result[name] = {"wakes": queue.qsize(), "frames": frames}
                if queue.empty():
                    continue
                async for frame in stream:
                    kind, payload = decode(frame)
                    if kind == "receipts":
                        frames.extend(payload["areas"])
                    elif kind == "refresh" and payload.get("areas"):
                        frames.extend(payload["areas"])
                    elif kind == "refresh" and payload.get("scope"):
                        assert payload in ({"scope": "agent-progress"}, {"scope": "work"})
                        frames.append(
                            "work-refresh" if payload["scope"] == "work" else payload["scope"]
                        )
                    else:
                        if kind == "work":
                            result[name].setdefault("works", []).append(payload)
                        frames.append(kind)
                    # End only after the server has consumed the queued batch. Remaining
                    # frames of that commit are yielded before it reads the EOF marker.
                    if queue.empty():
                        queue.put_nowait(False)


@asynccontextmanager
async def shared(bridge):
    a = bridge.actor
    b, c, d, e = [
        await _person(bridge, account, private=True)
        for account in ("10002", "10003", "10005", "10006")
    ]
    tokens = {
        "owner": bridge.chat_device["token"],
        "actor": await _pair_desktop(bridge, b),
        "other": await _pair_desktop(bridge, c),
        "current_actor": await _pair_desktop(bridge, d),
        "current_owner": await _pair_desktop(bridge, e),
    }
    peer = await Peer(bridge, bridge.device["token"], [{"id": "a-codex"}]).start()
    try:
        shares = AgentShares(bridge.service)
        computers = ComputerGrants(bridge.service)
        instance = (await shares.overview(a))["instances"][0]["instance_id"]
        grant = await shares.publish(
            a, str(uuid4()), instance_id=instance, grantee=b, label="fixture"
        )
        computer = await computers.publish(
            a,
            str(uuid4()),
            device_id=bridge.device["device_id"],
            grantee=b,
            label="fixture",
            access=RECEIVE_FILES,
        )
        entry = await _conversation(bridge, "inbound-10002-private")
        async with _work(bridge, b, entry) as control:
            started = await _start(control, "fixture", grant["id"])
            assert started.ok
            child = started.data["id"]
            op = await _prompt(bridge, child)
            await settled(bridge)
        for source, target in ((a, e), (b, d)):
            async with bridge.database.immediate_session() as session:
                await merge_persons(session, source, target)
        readers = {name: await bridge.chat.authenticate(token) for name, token in tokens.items()}
        works = ClientWorks(bridge.chat, {}, external_agents=bridge.service)
        yield SimpleNamespace(
            views=ClientViews(bridge.chat, works),
            works=works,
            shares=shares,
            computers=computers,
            grant=grant["id"],
            computer=computer["id"],
            readers=readers,
            peer=peer,
            child=child,
            op=op,
            entry=entry[0],
            owner=e,
        )
        async with bridge.database.read_session() as session:
            original = await session.get(AgentGrantModel, grant["id"])
            stored = await session.get(AgentOperationModel, op.id)
            assert (original.owner_person_id, original.grantee_person_id) == (a, b)
            assert (stored.actor_person_id, stored.source_json, stored.work_id) == (
                b,
                op.source_json,
                child,
            )
    finally:
        await peer.close()


async def test_independent_plugin_state_is_private(bridge):
    plugin, person, _, _ = await plugin_setup(bridge.database)
    actor = await bridge.chat.authenticate(await _pair_desktop(bridge, person))
    other = await bridge.chat.authenticate(bridge.chat_device["token"])
    assert actor.person_id != other.person_id
    views = ClientViews(bridge.chat, ClientWorks(bridge.chat, {}, external_agents=bridge.service))
    case = SimpleNamespace(views=views, readers={"actor": actor, "other": other})
    store = PluginStateRepository(bridge.database)
    key = dict(plugin_id=plugin, namespace="fixture", key="opaque")
    before = [await views.sync(reader) for reader in case.readers.values()]
    async with capture(case) as changes:
        await store.compare_and_set(**key, expected_version=0, value=1, subject_user_id=person)
        await store.compare_and_set(**key, expected_version=1, value=2, subject_user_id=person)
        assert await store.delete(**key, expected_version=2)
        now = datetime.now(UTC)
        await store.compare_and_set(
            **key, expected_version=0, value=3, expires_at=now + timedelta(hours=1)
        )
        assert await store.cleanup_expired(now=now + timedelta(days=1)) == 1
    async with capture(case) as empty:
        with pytest.raises(PluginVersionConflictError):
            await store.compare_and_set(**key, expected_version=2, value=4)
        assert not await store.delete(**key)
        assert await store.cleanup_expired() == 0
    assert await store.get(**key) is None
    assert before == [await views.sync(reader) for reader in case.readers.values()]
    save("plugin", {"written": changes, "empty": empty})
    assert changes["generation"] == 5 and empty["generation"] == 0
    assert all(not sample[name]["wakes"] for sample in (changes, empty) for name in case.readers)


async def test_scoped_shared_progress_and_replay(bridge):
    async with shared(bridge) as case:
        actor = case.readers["current_actor"]
        original = await case.works.get(actor, case.child)
        before = await case.views.events(actor, case.entry)
        assert case.child in before["work_cards"]
        active = await case.views.home(actor, active=True)
        async with capture(case) as progress:
            sent = await case.peer.event(case.op.id, "progress", {"status": "running"})
        async with capture(case) as duplicate:
            await case.peer.event(
                case.op.id, "progress", {"status": "running"}, event_id=sent["event_id"]
            )
        current = await case.works.get(actor, case.child)
        assert before == await case.views.events(actor, case.entry)
        assert active["works"] == (await case.views.home(actor, active=True))["works"]
        assert current["delegation"]["last_event_at"] != original["delegation"]["last_event_at"]
        async with capture(case) as mixed:
            await case.peer.event(case.op.id, "progress", {"status": "running"})
            bridge.database.commit_hints.profile_changed(actor.person_id)
        save("progress", {"progress": progress, "replay": duplicate, "mixed": mixed})
        assert all(not duplicate[key]["wakes"] for key in case.readers)
        assert progress["other"]["wakes"] == mixed["other"]["wakes"] == 0
        for key in OWNERS + ACTORS:
            assert progress[key] == {"frames": ["agent-progress"], "wakes": 1}
        for key in ACTORS:
            assert set(mixed[key]["frames"]) == {"refresh", "me"}


async def test_shared_approval_without_a_separate_resolved_event(bridge):
    async with shared(bridge) as case:
        async with capture(case) as permission:
            await case.peer.event(
                case.op.id,
                "permission",
                {
                    "native_request_id": "probe",
                    "native_method": "item/commandExecution/requestApproval",
                    "tool": "Bash",
                    "native_request": {"command": "fixture"},
                    "options": ["allow", "deny"],
                },
            )
        pending = {k: await case.shares.requests(p.person_id) for k, p in case.readers.items()}
        assert {key for key, items in pending.items() if items} == set(OWNERS)
        pid = pending["owner"][0]["permission_id"]
        for key in ACTORS:
            with pytest.raises(ClientError, match="resource_approval_owner_only"):
                await case.works.answer(
                    case.readers[key], case.child, pid, str(uuid4()), "allow", None
                )
        with pytest.raises(ClientError, match="not_found"):
            await case.works.answer(
                case.readers["other"], case.child, pid, str(uuid4()), "allow", None
            )
        async with capture(case) as terminal:
            await case.peer.event(
                case.op.id, "completed", {"status": "completed", "text": "complete"}
            )
        assert not await case.shares.requests(case.owner)
        save("approval", {"permission": permission, "terminal": terminal})
        for item in (permission, terminal):
            assert {k for k in case.readers if "agent-shares" in item[k]["frames"]} == set(OWNERS)
        assert all("approvals" in permission[k]["frames"] for k in ACTORS)


async def test_question_answer_receipt_belongs_to_submitting_device(bridge):
    async with shared(bridge) as case:
        async with capture(case) as question:
            await case.peer.event(
                case.op.id,
                "question",
                {"native_request_id": "ask", "question": "fixture", "options": ["a", "b"]},
            )
        for key in ACTORS:
            detail = await case.works.get(case.readers[key], case.child)
            (ask,) = detail["delegation"]["pending"]
            assert ask["answer_at"] == "yuki_or_user"
        request = str(uuid4())
        pid = ask["permission_id"]
        reader = case.readers["current_actor"]
        async with capture(case) as answer:
            await case.works.answer(reader, case.child, pid, request, "a", None)
            await settled(bridge)
        assert await case.works.answer_receipt(reader, case.child, pid, request) == {
            "settlement": "submitted"
        }
        with pytest.raises(ClientError, match="not_found"):
            await case.works.answer_receipt(case.readers["actor"], case.child, pid, request)
        save("question", {"question": question, "response": answer})
        assert all(
            "approvals" in sample[key]["frames"] for sample in (question, answer) for key in ACTORS
        )


async def test_revocation_and_stop_follow_both_current_people(bridge):
    async with shared(bridge) as case:
        before_stop = await case.shares.overview(case.owner)
        async with capture(case) as stopped:
            result = await case.shares.stop(case.owner, case.grant, str(uuid4()), case.op.id)
            await settled(bridge)
        assert len(result) == 1
        assert before_stop == await case.shares.overview(case.owner)
        async with capture(case) as grant:
            await case.shares.revoke(case.owner, case.grant, str(uuid4()), stop=False)
            await settled(bridge)
        async with capture(case) as computer:
            await case.computers.revoke(case.owner, case.computer, str(uuid4()))
        async with capture(case) as late:
            await case.peer.event(case.op.id, "progress", {"status": "running"})
        save("revoked", {"stop": stopped, "grant": grant, "computer": computer, "late": late})
        for area, sample in (("agent-shares", grant), ("computer-access", computer)):
            assert {k for k in case.readers if area in sample[k]["frames"]} == set(OWNERS + ACTORS)
        for key in (*ACTORS, "other"):
            assert not late[key]["wakes"]
        assert all("agent-progress" in late[key]["frames"] for key in OWNERS)


def next_frame(first, offset, kind, payload):
    number = first["sequence"] + offset
    return {
        **first,
        "event_id": str(uuid4()),
        "sequence": number,
        "kind": kind,
        "payload": payload,
        "operation_state": {
            **first["operation_state"],
            **payload,
            "pending": kind != "completed",
            "state_sequence": number,
        },
    }


@pytest.mark.parametrize("kind", ["progress", "question", "completed", "receipt"])
async def test_shared_progress_coalesced_with_another_active_root(bridge, kind):
    async with shared(bridge) as case:
        actor = case.readers["current_actor"]
        entry = await _conversation(bridge, "inbound-10005-private")
        async with _work(bridge, actor.person_id, entry) as other:
            root = other.current["id"]

        async def revise_root():
            async with bridge.database.immediate_session() as writer:
                await writer.execute(
                    update(work).where(work.c.id == root).values(revision=work.c.revision + 1)
                )

        first = await case.peer.event(case.op.id, "progress", {"status": "running"})

        batch = [next_frame(first, 1, "progress", {"status": "running", "executed": True})]
        if kind == "question":
            batch.append(
                next_frame(first, 2, kind, {"native_request_id": "mixed", "question": "fixture"})
            )
        elif kind == "completed":
            batch.append(next_frame(first, 2, kind, {"status": "completed", "text": "complete"}))
        elif kind == "receipt":
            final = next_frame(first, 2, "completed", {"status": "completed", "text": "complete"})
            batch = [{**final, "kind": "receipt", "payload": {"result": final["operation_state"]}}]
        before = await case.works.get(actor, case.child)
        assert root != before["parent_work_id"]
        async with capture(case) as single:
            await revise_root()
        async with capture(case) as mixed:
            await bridge.service.receive_events(bridge.device["device_id"], batch)
            await revise_root()
        after = await case.works.get(actor, case.child)
        async with capture(case) as replay:
            await bridge.service.receive_events(bridge.device["device_id"], batch)
        save(f"coalesced-{kind}", {"single": single, "mixed": mixed, "replay": replay})
        assert replay["generation"] == 0
        assert all(not replay[key]["wakes"] for key in case.readers)
        assert before["delegation"] != after["delegation"]
        assert single["generation"] == 1 and mixed["generation"] == 2
        assert all(mixed[key]["wakes"] == 2 for key in case.readers)
        assert mixed["other"]["frames"] == single["other"]["frames"]
        assert all("agent-shares" in mixed[key]["frames"] for key in OWNERS)
        expected = ["refresh", "work"]
        if kind == "question":
            expected.insert(0, "approvals")
        for key in ACTORS:
            assert single[key]["frames"] == ["work"]
            assert sorted(mixed[key]["frames"]) == expected


async def test_replayed_request_with_fresh_progress_notifies_each_subscription_once(bridge):
    async with shared(bridge) as case:
        case.readers["second_stream"] = case.readers["current_actor"]
        first = await case.peer.event(
            case.op.id, "question", {"native_request_id": "old", "question": "fixture"}
        )
        fresh = next_frame(first, 1, "progress", {"status": "running"})
        async with capture(case) as changed:
            await bridge.service.receive_events(bridge.device["device_id"], [first, fresh])
        save("replayed-request", changed)
        assert changed["generation"] == 1
        assert not changed["other"]["wakes"]
        for key in (*ACTORS, *OWNERS, "second_stream"):
            assert changed[key] == {"frames": ["agent-progress"], "wakes": 1}


async def test_progress_coalesced_with_approval_or_shared_operation_change(bridge):
    async with shared(bridge) as case:
        before = await case.shares.overview(case.owner)
        async with capture(case) as changed:
            event = await case.peer.event(
                case.op.id, "progress", {"status": "running", "executed": True}
            )
        after = await case.shares.overview(case.owner)
        assert before != after

        async with capture(case) as mixed:
            await bridge.service.receive_events(
                bridge.device["device_id"],
                [
                    next_frame(event, 1, "progress", {"status": "running"}),
                    next_frame(
                        event, 2, "question", {"native_request_id": "mixed", "question": "fixture"}
                    ),
                ],
            )
        save("mixed", {"shared_receipt": changed, "batch": mixed})
        assert all(
            "agent-progress" not in sample[key]["frames"]
            for sample in (changed, mixed)
            for key in case.readers
        )
        assert all("agent-shares" in changed[key]["frames"] for key in OWNERS)
        assert all("approvals" in mixed[key]["frames"] for key in ACTORS)


async def test_personal_sdk_follows_delegation_progress_over_http(bridge, tmp_path):
    """A scope hint may not disappear from the legacy full Home watch."""
    from fastapi import FastAPI
    from tests.integration.test_client_continuation import live

    from yuki.client_api.http import ClientApi, attach_client_api
    from yuki.client_sdk import Outbox, PersonalClient

    async with shared(bridge) as case:
        token = await _pair_desktop(bridge, case.readers["current_actor"].person_id)
        app = FastAPI()
        api = ClientApi(identity=bridge.chat, views=case.views, works=case.works)
        attach_client_api(app, lambda: api)

        def latest(home):
            return next(
                row["delegation"]["last_event_at"]
                for row in home["works"]
                if row["work_id"] == case.child
            )

        async with live(app) as url:
            sdk = PersonalClient(url, token, Outbox(tmp_path / "sdk.sqlite"))
            try:
                async with aclosing(sdk.watch()) as watch, asyncio.timeout(10):
                    before = latest(await anext(watch))
                    await case.peer.event(case.op.id, "progress", {"status": "running"})
                    after = latest(await anext(watch))
            finally:
                await sdk.close()
        save("sdk", {"changed": before != after})
        assert before != after
