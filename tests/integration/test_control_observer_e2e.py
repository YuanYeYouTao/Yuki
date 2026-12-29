"""S05. Failure cases before implementation.

- Unrelated work, ordinary SSE presence and the first read notify every display.
  Opening a second stream for the holder or losing only one connection looks offline.
  The holder's last exit is missed or leaks a private revision to a non-superuser.
- A global burst saturates the former SSE-sized queue while the lease is valid. A later
  revocation silently loses its observer, especially when no display is connected.
- Revocation mixed with visible Work, approvals and progress loses the second reader,
  reads private credentials, or tears down the wrong device after merge or transfer.
- A blocked screen close or manager input drain delays another screen, return and stop.
  Re-grant during a confirmed release revives the old lease or returns a new one.
- Revocation during an in-flight read loses the final wake. Shutdown while a wake is
  pending re-subscribes, or cold start, reconnect and unsupported control diverge.
- After a confirmed revocation, Manager disconnects before receipt lookup or before
  submission. A re-grant then revives the revoked lease, or shutdown cancels a known
  return. An accepted return with a lost reply must not be submitted again.
  Re-grant may permit a new screen, never typing on the old observed revoked lease.
- Never replace per-frame, ticket, command or download authorization with a hint.
  Existing paired file/stream and lifecycle scenarios cover these independent paths.

SQLite and the Manager control socket are real. The desktop runs in-process via ASGI
and a scripted RFB peer. Reports contain only counts and state transitions.
"""

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import WebSocket
from sqlalchemy import event
from tests.integration.test_computer_stream_authority_e2e import ManagerWire
from tests.unit.test_acp_sessions import paired
from tests.unit.test_client_views import decode
from tests.unit.test_computer_authority import changed
from tests.unit.test_computer_control import manager_at

from yuki.client_api.computer import ClientComputer
from yuki.client_api.views import ClientViews
from yuki.client_api.works import ClientWorks
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.identity.db_models import CanonicalPersonModel
from yuki.identity.person_identity import merge_persons, prepare_person_merge
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.sandbox.client import SandboxClient
from yuki.sandbox.computer_keys import release_key

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager uses a Unix socket")


def evidence(request, **counts):
    path = request.config.rootpath / "test-results" / "control-observer"
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{request.node.name}.json").write_text(json.dumps(counts, indent=2))


@pytest.fixture
async def control(database, tmp_path, socket_dir):
    identity, _, holder = await paired(database)
    _, _, viewer = await paired(database, "1002")
    _, _, public = await paired(database, "1003")
    async with database.immediate_session() as writer:
        for actor in (holder, viewer):
            (await writer.get(CanonicalPersonModel, actor.person_id)).is_superuser = True
    manager = manager_at(tmp_path)
    socket = socket_dir / "control.sock"
    server = await asyncio.start_unix_server(manager.serve, str(socket))

    class ObservedWire(SandboxClient):
        @asynccontextmanager
        async def stream(self, method, args):
            async with super().stream(method, args) as connection:
                if method == "control_watch":
                    self.control_writer = connection[2]
                yield connection

    wire = ObservedWire(socket)
    computer = ClientComputer(identity, wire)
    try:
        await computer.start()
        await changed(computer, lambda: computer.connected)
        taken = await computer.commands.execute(holder, str(uuid4()), "take", {})
        lease = taken["control"]["lease_id"]
        await changed(computer, lambda: computer.snapshot["control"].get("lease_id") == lease)
        yield SimpleNamespace(
            computer=computer,
            holder=holder,
            viewer=viewer,
            public=public,
            lease=lease,
            manager=manager,
            wire=wire,
        )
    finally:
        await computer.close()
        server.close()
        await server.wait_closed()
        await manager.close()


async def test_only_holder_first_and_last_presence_invalidate_control(control, database, request):
    computer = control.computer
    views = ClientViews(
        computer.identity,
        ClientWorks(computer.identity, {}, external_agents=None),
        computer=computer,
    )
    hints = database.commit_hints
    streams = []

    async def connect(actor):
        before = hints.subscribers.copy()
        stream = views.stream(actor)
        streams.append(stream)
        kind, payload = decode(await anext(stream))
        assert kind == "sync"
        (queue,) = hints.subscribers - before
        assert queue.empty()
        return stream, queue, payload["computer_revision"]

    try:
        async with asyncio.timeout(8):
            viewer, vq, initial = await connect(control.viewer)
            _, pq, public = await connect(control.public)
            assert vq.empty()
            first, _, online = await connect(control.holder)
            assert online > initial and not vq.empty() and pq.empty()
            assert decode(await anext(viewer)) == ("computer", {"revision": online})
            duplicate, _, same = await connect(control.holder)
            assert same == online and vq.empty()
            await first.aclose()
            assert (
                vq.empty() and computer.control_view(computer.snapshot["control"])["device_online"]
            )
            await duplicate.aclose()
            frame, last = decode(await anext(viewer))
            assert frame == "computer" and last["revision"] > online
            assert pq.empty() and (await views.sync(control.public))["computer_revision"] == public
            assert not computer.control_view(computer.snapshot["control"])["device_online"]
            evidence(request, control_changes=2, public_changes=0, duplicate_changes=0)
    finally:
        for stream in streams:
            await stream.aclose()


@pytest.mark.parametrize("blocked", ["close", "input"])
async def test_stalled_display_does_not_hold_revocation_or_shutdown(
    control, database, request, monkeypatch, blocked
):
    computer = control.computer
    original = control.wire.stream

    input_blocked = asyncio.Event()

    class Peer(ManagerWire):
        async def drain(self):
            if blocked == "input" and not self.input.empty():
                input_blocked.set()
                await stop.wait()

    def stream(method, args):
        if method == "display_stream":
            return Peer().stream(method, args)
        return original(method, args)

    monkeypatch.setattr(control.wire, "stream", stream)
    async with database.read_session() as reader:
        plan = await prepare_person_merge(
            reader, control.holder.person_id, control.viewer.person_id
        )
    async with database.immediate_session() as writer:
        await merge_persons(
            writer, control.holder.person_id, control.viewer.person_id, prepared=plan
        )
    stop = asyncio.Event()
    slow = asyncio.Event()
    fast = asyncio.Event()
    tasks = []
    closes = []

    async def display(actor, stall):
        incoming = asyncio.Queue()
        incoming.put_nowait({"type": "websocket.connect"})
        started = asyncio.Event()

        async def send(frame):
            if frame["type"] == "websocket.accept":
                started.set()
            if frame["type"] == "websocket.close":
                closes.append(frame["code"])
                (slow if stall else fast).set()
                if stall and blocked == "close":
                    await stop.wait()
                incoming.put_nowait({"type": "websocket.disconnect", "code": frame["code"]})

        socket = WebSocket(
            {"type": "websocket", "headers": [(b"sec-websocket-protocol", b"binary")]},
            incoming.get,
            send,
        )
        ticket = await computer.ticket(actor)
        tasks.append(asyncio.create_task(computer.display(socket, ticket["ticket"])))
        await started.wait()
        if stall and blocked == "input":
            incoming.put_nowait({"type": "websocket.receive", "bytes": b"RFB 003.008\n"})
            await input_blocked.wait()

    try:
        async with asyncio.timeout(8):
            await display(control.viewer, True)
            await display(control.holder, False)
            # Both connections are present before this single revocation.
            await computer._authority_changed()
            assert len(computer._streams) == 2 and not closes
            async with database.immediate_session() as writer:
                (
                    await writer.get(CanonicalPersonModel, control.viewer.person_id)
                ).is_superuser = False
            await fast.wait()
            await slow.wait()
            await changed(computer, lambda: computer.snapshot["control"]["holder"] == "none")
            assert closes == [1008, 1008]
            released = control.manager.computer.request_get(release_key(control.lease))
            assert released["reason"] == "superuser_revoked"
            await computer.close()
            evidence(
                request, closed=closes, returned=released["reason"], shutdown_with_stalled_peer=True
            )
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def input_before_return(control, monkeypatch):
    screen = ManagerWire()
    original = control.wire.stream

    def stream(method, args):
        return screen.stream(method, args) if method == "display_stream" else original(method, args)

    monkeypatch.setattr(control.wire, "stream", stream)
    incoming = asyncio.Queue()
    handshake = b"RFB 003.008\n\x01\x01"
    key_down = b"\x04\x01\x00\x00\x00\x00\x00a"
    incoming.put_nowait({"type": "websocket.connect"})
    incoming.put_nowait({"type": "websocket.receive", "bytes": handshake + key_down})
    socket = WebSocket(
        {"type": "websocket", "headers": [(b"sec-websocket-protocol", b"binary")]},
        incoming.get,
        asyncio.Queue().put,
    )
    ticket = await control.computer.ticket(control.holder)
    task = asyncio.create_task(control.computer.display(socket, ticket["ticket"]))
    try:
        assert await screen.input.get() == handshake
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("transfer", [False, True])
async def test_confirmed_revocation_is_bound_to_the_original_lease(
    control, database, monkeypatch, request, transfer
):
    checking = asyncio.Event()
    resume = asyncio.Event()
    returned = asyncio.Event()
    original = control.wire.execute
    release = release_key(control.lease)
    attempts = []

    async def execute(method, args, *, request_id, **kwargs):
        if method == "control_request_get" and request_id == release:
            checking.set()
            await resume.wait()
        result = await original(method, args, request_id=request_id, **kwargs)
        if method == "control_set" and args["action"] == "return":
            attempts.append((request_id, args["lease_id"]))
            returned.set()
        return result

    monkeypatch.setattr(control.wire, "execute", execute)
    async with asyncio.timeout(8):
        async with database.immediate_session() as writer:
            (await writer.get(CanonicalPersonModel, control.holder.person_id)).is_superuser = False
        await checking.wait()
        async with database.immediate_session() as writer:
            (await writer.get(CanonicalPersonModel, control.holder.person_id)).is_superuser = True
        try:
            await input_before_return(control, monkeypatch)
        except BaseException:
            resume.set()
            raise
        if transfer:
            result = await control.computer.commands.execute(
                control.viewer, str(uuid4()), "transfer", {"lease_id": control.lease}
            )
            new_lease = result["control"]["lease_id"]
        resume.set()
        await returned.wait()
        await control.computer._authority_changed()
        assert attempts == [(release, control.lease)]
        receipt = control.manager.computer.request_get(release)
        if transfer:
            assert receipt["error"] == "precondition_failed"
            assert control.manager.computer.control()["lease_id"] == new_lease
        else:
            assert receipt["reason"] == "superuser_revoked"
            assert control.manager.computer.control()["holder"] == "none"
        evidence(request, original_release_attempts=len(attempts), new_lease_preserved=transfer)


async def test_no_screen_lease_observation_does_not_query_credentials(control, database, request):
    selects = []

    def inspect(_conn, _cursor, stmt, *args):
        if stmt.startswith("SELECT"):
            selects.append("token_hash" in stmt)

    event.listen(database.engine.sync_engine, "before_cursor_execute", inspect)
    try:
        await control.computer._authority_changed()
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", inspect)
    assert selects and not any(selects)
    assert control.manager.computer.control()["lease_id"] == control.lease
    evidence(request, selects=len(selects), credential_columns=sum(selects))


async def test_shutdown_wins_over_a_pending_wake_and_cannot_restart(control, database, request):
    hints = database.commit_hints
    observer = control.computer._tasks[1]
    hints.publish()
    hints.close()
    await asyncio.wait_for(observer, 5)
    await control.computer.close()
    await control.computer.start()
    assert not control.computer._tasks and not hints.subscribers
    evidence(request, pending_wake_discarded=True, observers_after_shutdown=0)


async def test_unrelated_work_checkpoint_never_queues_control_reauthentication(
    control, database, request
):
    actor = control.public
    ident = str(uuid4())
    async with database.immediate_session() as writer:
        generation = (
            await writer.get(CanonicalConversationModel, actor.conversation_id)
        ).generation
        await writer.execute(
            work.insert().values(
                id=ident,
                source_key=ident,
                conversation_id=actor.conversation_id,
                generation=generation,
                source_json=json.dumps({"actor_person_id": actor.person_id}),
                state="running",
                goal="isolated task",
                created=time.time(),
                updated=time.time(),
            )
        )
    repository = WorkRepository(database)
    lease = await repository.acquire(actor.conversation_id, generation)
    hints = database.commit_hints
    observer = hints.subscribe_authority()
    try:
        for i in range(12):
            await repository.checkpoint(lease, ident, {"step": i})
        assert observer.empty()
        assert control.manager.computer.control()["lease_id"] == control.lease
        await control.computer.identity.revoke(
            control.holder, control.holder.device_id, str(uuid4())
        )
        assert await asyncio.wait_for(observer.get(), 5)
        await changed(
            control.computer, lambda: control.manager.computer.control()["holder"] == "none"
        )
        evidence(request, unrelated_writes=12, queued_authority_checks=0, revocation_received=True)
    finally:
        hints.unsubscribe(observer)
        await repository.release(lease)


@pytest.mark.parametrize("interrupt", ["lookup", "submit", "stop", "lost_reply"])
async def test_observed_revocation_survives_manager_interruption(
    control, database, request, monkeypatch, interrupt
):
    computer, wire, manager = control.computer, control.wire, control.manager
    real_socket = wire.socket
    original = wire.execute
    release = release_key(control.lease)
    interrupted = asyncio.Event()
    accepted = []
    apply = manager.computer.set

    def record(key, args):
        if args["action"] == "return":
            accepted.append(key)
        return apply(key, args)

    async def execute(method, args, *, request_id, **kwargs):
        stage = "control_request_get" if interrupt == "lookup" else "control_set"
        if method == stage and request_id == release and not interrupted.is_set():
            if interrupt == "lost_reply":
                await original(method, args, request_id=request_id, **kwargs)
            if interrupt in {"stop", "lost_reply"}:
                interrupted.set()
                # Lifecycle shutdown cancels this in-flight RPC.
                await asyncio.Future()
            wire.socket = real_socket.with_name("offline.sock")
            wire.control_writer.close()
            missed = await original(method, args, request_id=request_id, **kwargs)
            assert missed["error"] == "sandbox_unavailable"
            interrupted.set()
            return missed
        return await original(method, args, request_id=request_id, **kwargs)

    monkeypatch.setattr(wire, "execute", execute)
    monkeypatch.setattr(manager.computer, "set", record)
    async with asyncio.timeout(8):
        async with database.immediate_session() as writer:
            (await writer.get(CanonicalPersonModel, control.holder.person_id)).is_superuser = False
        await interrupted.wait()
        if interrupt in {"stop", "lost_reply"}:
            database.commit_hints.close()
            await computer.close()
        else:
            await changed(computer, lambda: not computer.connected)
            assert manager.computer.request_get(release)["error"] == "unknown_request"
            async with database.immediate_session() as writer:
                (
                    await writer.get(CanonicalPersonModel, control.holder.person_id)
                ).is_superuser = True
            wire.socket = real_socket
            await changed(computer, lambda: computer.connected)
            await computer._authority_changed()
        assert manager.computer.control()["holder"] == "none"
        assert manager.computer.request_get(release)["reason"] == "superuser_revoked"
        assert accepted == [release]
        evidence(request, interruption=interrupt, manager_returns=len(accepted), released=True)
