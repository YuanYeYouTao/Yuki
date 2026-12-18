"""#808. Failure cases before implementation, with paired devices and a real SQLite database.

- Hydrating the device (including its credential hash) and entry for every file block,
  screen block and RFB input repeatedly reads data irrelevant to authorization.
- Checking hints alone loses revocation from another database owner, downloads absent
  from the observer, or a ticket used after the observer's queue overflowed.
- Checking only the root revives disabled original people or revoked devices. Checking
  only the source misses root disablement or loss of the current superuser role.
- Losing the selected ACP entry, conflating an App with ACP, or treating disabled
  bindings as revoked changes read access. A legitimate merge must keep the old source.
- Data after revocation, reordered bytes, stuck sockets or leaked Manager streams.

The Manager wire is scripted. HTTP, WebSocket, RFB filtering and identity are real.
Artifacts: test-results/computer-stream-authority/<case>.json.
"""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event
from tests.integration.test_client_continuation import live
from tests.unit.test_acp_sessions import paired
from tests.unit.test_client_api import bearer
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedOK

from yuki.client_api.computer import ClientComputer
from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.client_api.http import ClientApi, attach_client_api
from yuki.client_api.sessions import ClientSessions
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.identity.db_models import CanonicalPersonModel, IdentityBindingModel
from yuki.identity.person_identity import merge_persons, prepare_person_merge
from yuki.persistence.database import Database


class ManagerWire:
    def __init__(self):
        self.reader = asyncio.StreamReader()
        self.input = asyncio.Queue()
        self.closed = asyncio.Event()

    @asynccontextmanager
    async def stream(self, method, args):
        if method == "control_watch":
            yield {"control": {"holder": "none"}}, asyncio.StreamReader(), None
            return
        assert method in {"files_read", "display_stream"}
        try:
            yield {}, self.reader, self
        finally:
            self.closed.set()

    def write(self, data):
        if data:
            self.input.put_nowait(data)

    async def drain(self):
        pass


@pytest.fixture
async def external(database):
    other = Database(database.url)
    try:
        yield other
    finally:
        await other.close()


@pytest.fixture
def reads(database):
    statements = []

    def record(_conn, _cursor, sql, *_):
        if sql.startswith("SELECT"):
            statements.append(sql)

    event.listen(database.engine.sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", record)


def report(request, reads, **facts):
    path = request.config.rootpath / "test-results" / "computer-stream-authority"
    path.mkdir(parents=True, exist_ok=True)
    # A recheck already has the device ID. It never needs to fetch the credential again.
    facts.update(selects=len(reads), credential_reads=sum("token_hash" in sql for sql in reads))
    (path / f"{request.node.callspec.id}.json").write_text(json.dumps(facts, indent=2))
    assert not facts["credential_reads"]


@pytest.mark.parametrize("change", ["source", "root", "role", "device", "entry"])
async def test_download_rechecks_the_original_device_and_current_person(
    database, external, change, reads, request
):
    identity, device, actor = await paired(database)
    _, _, target = await paired(database, "1002")
    if change == "entry":
        _, _, outsider = await paired(database, "1003")
    if change in {"source", "role", "entry"}:
        entry = await ClientSessions(identity).create(actor, str(uuid4()))
        actor = await identity.authenticate(device["token"], conversation_id=entry["session_id"])
    async with database.immediate_session() as session:
        (await session.get(CanonicalPersonModel, target.person_id)).is_superuser = True
    async with database.read_session() as session:
        prepared = await prepare_person_merge(session, actor.person_id, target.person_id)
    async with database.immediate_session() as session:
        await merge_persons(session, actor.person_id, target.person_id, prepared=prepared)
        (await session.get(IdentityBindingModel, actor.binding_id)).status = "disabled"

    wire = ManagerWire()
    computer = ClientComputer(identity, wire)
    _, body, close = await computer.content(actor, "sample.bin")
    try:
        reads.clear()
        payload = bytes(range(256)) * 2048
        wire.reader.feed_data(payload)
        blocks = []
        while sum(map(len, blocks)) < len(payload):
            blocks.append(await anext(body))
        assert b"".join(blocks) == payload
        measured = reads.copy()
        async with external.immediate_session() as session:
            if change == "device":
                original = await session.get(ClientDeviceModel, actor.device_id)
                original.revoked_at = datetime.now(UTC)
            elif change == "role":
                (await session.get(CanonicalPersonModel, target.person_id)).is_superuser = False
            elif change == "entry":
                entry = await session.get(CanonicalConversationModel, actor.conversation_id)
                entry.person_id = outsider.person_id
            else:
                source = actor.person_id if change == "source" else target.person_id
                (await session.get(CanonicalPersonModel, source)).enabled = False
        wire.reader.feed_data(b"revoked")
        with pytest.raises(ClientError) as denied:
            await anext(body)
        assert wire.closed.is_set()
        expected = {"role": "forbidden", "entry": "not_found"}.get(change, "unauthenticated")
        assert denied.value.code == expected
        report(
            request,
            measured,
            blocks=len(blocks),
            sha256=hashlib.sha256(payload).hexdigest(),
            platform=actor.platform,
            denied=expected,
        )
    finally:
        await close()


@pytest.mark.parametrize("direction", ["screen", "input"])
async def test_display_rechecks_both_directions_after_observer_overflow(
    database, external, direction, reads, request
):
    identity, device, actor = await paired(database)
    async with database.immediate_session() as session:
        (await session.get(CanonicalPersonModel, actor.person_id)).is_superuser = True
    wire = ManagerWire()
    computer = ClientComputer(identity, wire)
    app = FastAPI()
    attach_client_api(app, lambda: ClientApi(identity, computer=computer))
    try:
        async with (
            asyncio.timeout(15),
            live(app) as url,
            httpx.AsyncClient(base_url=url, trust_env=False) as client,
        ):
            result = await client.post(
                "/client/v1/computer/display-tickets", headers=bearer(device["token"])
            )
            ticket = result.raise_for_status().json()["data"]
            hints = database.commit_hints
            for _ in range(next(iter(hints.subscribers)).maxsize + 1):
                hints.publish()
            await computer._tasks[1]
            endpoint = url.replace("http:", "ws:") + ticket["ws_path"]
            async with connect(
                endpoint + "?ticket=" + ticket["ticket"], subprotocols=["binary"], proxy=None
            ) as socket:
                banner = b"RFB 003.008\n"
                wire.reader.feed_data(banner)
                assert await socket.recv() == banner
                reads.clear()
                await socket.send(banner)
                assert await wire.input.get() == banner
                wire.reader.feed_data(b"\x01\x01")
                assert await socket.recv() == b"\x01\x01"
                measured = reads.copy()
                async with external.immediate_session() as session:
                    (await session.get(CanonicalPersonModel, actor.person_id)).is_superuser = False
                if direction == "screen":
                    wire.reader.feed_data(b"revoked")
                else:
                    await socket.send(b"\x01")
                with pytest.raises(ConnectionClosedOK):
                    await socket.recv()
                assert wire.input.empty() and wire.closed.is_set()
                report(request, measured, frames=2, denied=direction, closed=socket.close_code)
    finally:
        await computer.close()
    assert not database.commit_hints.subscribers
