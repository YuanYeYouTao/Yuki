"""#790. Failure matrix fixed before changing Social delivery.

* Initial or resumed send buffers the artifact, switches to a different blob,
  sends corrupt bytes, or leaves the descriptor or QQ handoff on disk.
* A disk-full write is reported delivered or uncertain. A lost ACK is retried.
  Cancellation races cleanup; a late write leaves an orphan file.
* Cold continuation replays text, ignores the artifact version, changes attachment
  kind, or transmits a different file. A caption-only continuation opens media.
* The protocol changes: group upload vs private file segment, inline picture,
  Telegram/Feishu multipart, official QQ chunk data or checksum.
* Successful social_delivery loses the original event ID, includes media contents,
  misattributes file time to an image or invents RPC time on a failure.
* A direct PREPARED retry sends a replacement snapshot. Native HTTP multipart
  reads disk synchronously on the loop or changes the request content length.
* A late rewrite after the first part leaks changed bytes. An atomic replacement
  loses a pinned original, or touching metadata rejects unchanged bytes.
  An incomplete block list sends only a prefix.
* Post-ACK storage faults replay the upload or fabricate a lost ledger event.
"""

import asyncio
import base64
import errno
import gzip
import hashlib
import json
import os
import threading
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from tests.integration.test_social_outbox_recovery_e2e import scene
from tests.support.service_dependencies import social_service, workspace_service
from tests.support.workspace_snapshots import snapshot_bytes
from tests.unit.test_qq_official_social import qq as qq

from yuki.execution_trace.db_models import ExecutionTraceEntryModel
from yuki.execution_trace.recorder import TraceRecorder, TraceScope, current_trace
from yuki.gateway.providers.feishu import FeishuClient
from yuki.gateway.providers.feishu_social import FeishuSocialOperations
from yuki.gateway.providers.qq_official import QQOfficialAPIError
from yuki.gateway.providers.qq_official_social import send_message
from yuki.gateway.providers.telegram import TelegramClient
from yuki.gateway.providers.telegram_social import TelegramSocialOperations
from yuki.gateway.social import TransportMedia, TransportMessage, TransportTarget
from yuki.persistence.models import ChatEventModel
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.services.commands.ops_trace import Step, TraceReader
from yuki.social.db_models import SocialOperationModel
from yuki.social.models import SocialError
from yuki.workspace.store import WorkspaceError


@pytest.fixture
def evidence(request):
    result = {"calls": []}
    yield result
    out = Path("test-results/social-stream")
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{request.node.name}.json").write_text(json.dumps(result, indent=2))


def watch_reads(store, monkeypatch, evidence):
    existing = store.open_blob
    readers = []
    evidence.update(whole_reads=0, max_read=0)

    class Watch:
        def __init__(self, file):
            self.file = file

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.close()

        def __getattr__(self, key):
            return getattr(self.file, key)

        def read(self, n=-1):
            evidence["whole_reads"] += int(n < 0)
            data = self.file.read(n)
            evidence["max_read"] = max(evidence["max_read"], len(data))
            return data

    def observe(*a, **kw):
        meta, fd = existing(*a, **kw)
        readers.append(fd)
        return meta, Watch(fd)

    monkeypatch.setattr(store, "open_blob", observe)
    return readers


async def traced(env, action):
    recorder = TraceRecorder(env.db)
    token = current_trace.set(
        TraceScope(
            recorder,
            await recorder.coverage(),
            env.context.turn_id,
            "operation",
            None,
            env.context.conversation_id,
            None,
            "user_message",
            env.context.trigger_event_id,
        )
    )
    try:
        await action()
    finally:
        current_trace.reset(token)
    async with env.db.read_session() as reader:
        rows = (
            await reader.scalars(
                select(ExecutionTraceEntryModel)
                .where(ExecutionTraceEntryModel.kind == "social_delivery")
                .order_by(ExecutionTraceEntryModel.id)
            )
        ).all()
        facts = []
        for row in rows:
            data = json.loads(gzip.decompress(row.payload_gzip))["data"]
            op = await reader.get(SocialOperationModel, data["social_operation_id"])
            assert data["event_id"] == row.delivered_event_id == op.event_id
            facts.append({k: v for k, v in data.items() if k.endswith("_seconds")})
            assert set(data) == {"social_operation_id", "event_id", *facts[-1]}
            step = Step(0, 0, "已送达", "送达", row)
            detail = TraceReader._detail(env.context.trigger_event_id, step, [row], 1, 1)
            assert all(k in detail for k in facts[-1])
        return facts


@pytest.mark.parametrize(
    "case",
    [
        "private",
        "group",
        "inline",
        "force-file",
        "resumed",
        "changed",
        "corrupt",
        "caption",
        "prepared",
        "replaced",
    ],
)
async def test_immutable_transport(database, tmp_path, monkeypatch, evidence, case):
    env = await scene(database, tmp_path, evidence)
    original = env.bot.call_api
    received = []

    async def gateway(action, **params):
        if action == "upload_group_file":
            content = (tmp_path / "transfer" / Path(params["file"]).name).read_bytes()
        elif action in ("send_private_msg", "send_group_msg"):
            item = params["message"][0]
            if item["type"] == "file":
                content = (tmp_path / "transfer" / Path(item["data"]["file"]).name).read_bytes()
            elif item["type"] == "image":
                content = base64.b64decode(
                    item["data"]["file"].removeprefix("base64://"), validate=True
                )
            else:
                content = item["data"]["text"].encode()
        else:
            return await original(action, **params)
        received.append((action, hashlib.sha256(content).hexdigest()))
        return await original(action, **params)

    env.bot.call_api = gateway
    private = case == "private"
    inline = case in ("inline", "resumed", "changed")
    header = b"\x89PNG\r\n\x1a\n" if inline or case == "force-file" else b""
    content = header + bytes(range(256)) * 16384 + b"!"
    art = snapshot_bytes(env.store, "blob", content)
    args = {"file": {"artifact_id": art["artifact_id"]}, "as_file": case == "force-file"}
    if private:
        assert await env.router.cas_takeover_person(env.person) == "taken"
        args["target"] = {"person_id": env.person}
    readers = watch_reads(env.store, monkeypatch, evidence)

    def replace_blob():
        with env.store._transaction() as db:
            db.execute(
                "UPDATE artifacts SET sha256=?, size=3", (hashlib.sha256(b"new").hexdigest(),)
            )
            env.store._blob(db.execute("SELECT blob FROM artifacts").fetchone()[0]).write_bytes(
                b"new"
            )

    async def dispatch():
        if case in ("prepared", "replaced"):
            prepare = env.service.receipts.prepare

            async def stop_after_prepare(*args, **kwargs):
                await prepare(*args, **kwargs)
                raise asyncio.CancelledError

            with monkeypatch.context() as patch:
                patch.setattr(env.service.receipts, "prepare", stop_after_prepare)
                with pytest.raises(asyncio.CancelledError):
                    await env.service.execute("send", args, env.context)
            assert not received and all(f.closed for f in readers)
            if case == "replaced":
                replace_blob()
                with pytest.raises(SocialError, match="delivery_attachment_changed"):
                    await env.service.execute("send", args, env.context)
                return
        if case in ("resumed", "changed", "caption"):
            args["text"] = "caption"

            async def pause(*_):
                raise asyncio.CancelledError

            with monkeypatch.context() as patch:
                patch.setattr(env.service, "_part_delay", pause)
                with pytest.raises(asyncio.CancelledError):
                    await env.service.execute("send", args, env.context)
            assert len(received) == 1 and all(x.closed for x in readers)
            if case == "changed":
                replace_blob()
            if case == "caption":
                next(env.store.root.glob("*.blob")).unlink()
            fresh = social_service(
                database,
                env.router,
                ScopedEventLedgerUnitOfWork(database),
                workspace=workspace_service(env.store, database=database),
            )
            monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
            await fresh.resume_deliveries()
        elif case == "corrupt":
            next(env.store.root.glob("*.blob")).write_bytes(content[::-1])
            with pytest.raises(WorkspaceError, match="artifact_corrupt"):
                await env.service.execute("send", args, env.context)
            return
        else:
            sent = await env.service.execute("send", args, env.context)
            assert sent["status"] == "succeeded", sent
        before = len(received)
        await env.service.resume_deliveries()
        await env.service.execute("send", args, env.context)
        assert before == len(received)

    timings = await traced(env, dispatch)
    evidence.update(transfers=received, timings=timings, closed=all(f.closed for f in readers))
    assert readers and evidence["closed"]
    assert not list((tmp_path / "transfer").glob("*"))
    assert len(timings) == len(received)
    if case in ("resumed", "changed"):
        assert received[0] == ("send_group_msg", hashlib.sha256(b"caption").hexdigest())
    if case in ("changed", "corrupt", "replaced"):
        assert len(received) == int(case == "changed")
        return
    method = (
        "send_private_msg" if private else ("send_group_msg" if inline else "upload_group_file")
    )
    if case == "caption":
        assert len(readers) == 1
        assert received == [
            (method, art["sha256"]),
            ("send_group_msg", hashlib.sha256(b"caption").hexdigest()),
        ]
    else:
        assert received[-1] == (method, art["sha256"])
    if inline:
        assert 0 <= timings[-1]["image_encode_seconds"] <= timings[-1]["transport_seconds"]
    else:
        assert "image_encode_seconds" not in timings[-1]
    assert all(0 <= timing["call_api_seconds"] <= timing["transport_seconds"] for timing in timings)
    assert not evidence["whole_reads"] and evidence["max_read"] < len(content)


@pytest.mark.parametrize("case", ["no-space", "cancel", "unknown"])
async def test_file_interruption(database, tmp_path, monkeypatch, evidence, case):
    from yuki.adapters.onebot import social

    env = await scene(database, tmp_path, evidence)
    art = snapshot_bytes(env.store, "file.bin", b"immutable")
    args = {"file": {"artifact_id": art["artifact_id"]}}
    readers = watch_reads(env.store, monkeypatch, evidence)
    entered, release = threading.Event(), threading.Event()
    write = social._write_handoff

    def task(path, source):
        entered.set()
        if case == "cancel":
            assert release.wait(5)
        write(path, source)
        if case == "no-space":
            raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(social, "_write_handoff", task)

    async def lost(action, **params):
        evidence["calls"].append(action)
        raise TimeoutError

    env.bot.call_api = lost
    active = asyncio.create_task(env.service.execute("send", args, env.context))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        if case == "cancel":
            active.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await active
        else:
            result = await active
            evidence["status"] = result["status"]
            assert result["status"] == ("uncertain" if case == "unknown" else "failed")
            await env.service.execute("send", args, env.context)
            await env.service.resume_deliveries()
    finally:
        release.set()
        await asyncio.gather(active, return_exceptions=True)
    assert evidence["calls"] == (["upload_group_file"] if case == "unknown" else [])
    assert readers and all(f.closed for f in readers)
    assert not list((tmp_path / "transfer").iterdir())


@pytest.mark.parametrize("failures", [1, 2])
async def test_file_settlement_after_ack(database, tmp_path, monkeypatch, evidence, failures):
    env = await scene(database, tmp_path, evidence)
    art = snapshot_bytes(env.store, "file.bin", b"immutable")
    args = {"file": {"artifact_id": art["artifact_id"]}}
    readers = watch_reads(env.store, monkeypatch, evidence)
    finish = env.service.receipts.finish
    evidence["settlements"] = 0

    async def unavailable(*args, **kwargs):
        evidence["settlements"] += 1
        if evidence["settlements"] <= failures:
            raise OSError(errno.ENOSPC, "storage unavailable after ACK")
        return await finish(*args, **kwargs)

    monkeypatch.setattr(env.service.receipts, "finish", unavailable)
    if failures == 1:
        sent = await env.service.execute("send", args, env.context)
        assert sent["status"] == "succeeded"
    else:
        with pytest.raises(OSError):
            await env.service.execute("send", args, env.context)
    fresh = social_service(
        database,
        env.router,
        ScopedEventLedgerUnitOfWork(database),
        workspace=workspace_service(env.store, database=database),
    )
    await fresh.receipts.recover_interrupted()
    await fresh.resume_deliveries()
    replay = await fresh.execute("send", args, env.context)
    evidence["after_recovery"] = replay["status"]
    assert replay["status"] == ("succeeded" if failures == 1 else "uncertain")
    async with database.read_session() as reader:
        assert (
            await reader.scalar(
                select(ChatEventModel.id).where(ChatEventModel.direction == "outbound")
            )
            is None
        )
    assert evidence["calls"] == ["file.bin"] and evidence["settlements"] == 2
    assert readers and all(f.closed for f in readers)
    assert not list((tmp_path / "transfer").iterdir())


@pytest.mark.parametrize("edit", ["overwrite", "replace", "touch"])
async def test_snapshot_across_delay(database, tmp_path, monkeypatch, evidence, edit):
    env = await scene(database, tmp_path, evidence)
    data = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 1024
    art = snapshot_bytes(env.store, "pic", data)
    args = {"file": {"artifact_id": art["artifact_id"]}, "text": "caption"}
    path = next(env.store.root.glob("*.blob"))

    async def change(*_):
        if edit == "touch":
            os.utime(path, (0, 0))
            return
        if edit == "replace":
            path.unlink()
        path.write_bytes(data[::-1])

    monkeypatch.setattr(env.service, "_part_delay", change)
    result = await env.service.execute("send", args, env.context)
    evidence["parts"] = [part["status"] for part in result["parts"]]
    assert evidence["parts"] == ["succeeded", "failed" if edit == "overwrite" else "succeeded"]
    if edit == "overwrite":
        assert evidence["calls"] == ["caption"]
    else:
        picture = env.bot.calls[-1][1]["message"][0]["data"]["file"]
        assert base64.b64decode(picture.removeprefix("base64://"), validate=True) == data


@pytest.mark.parametrize("provider", ["telegram", "feishu"])
async def test_multipart(provider, tmp_path, evidence):
    raw = b"data with tail" * 65536
    path = tmp_path / "bytes"
    path.write_bytes(raw)
    loop_thread = threading.get_ident()
    evidence.update(reads=0, loop_reads=0)

    async def fixture(request):
        if request.url.path.endswith("tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "test", "expire": 7200}
            )
        body = await request.aread()
        if "multipart/form-data" in request.headers.get("content-type", ""):
            evidence["calls"].append("file")
            assert int(request.headers["content-length"]) == len(body)
            assert body.count(raw) == 1
        else:
            evidence["calls"].append("message")
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {"message_id": 4},
                "code": 0,
                "data": {"message_id": "om_sent", "file_key": "resource"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fixture)) as http:
        if provider == "telegram":
            adapter, client = TelegramSocialOperations(), TelegramClient("mock", client=http)
        else:
            adapter, client = FeishuSocialOperations(), FeishuClient("cli", "mock", client=http)
        with path.open("rb") as fd:
            original = fd.read

            def read(size):
                evidence["reads"] += 1
                evidence["loop_reads"] += int(threading.get_ident() == loop_thread)
                return original(size)

            fd.read = read
            result = await adapter.send(
                client,
                TransportTarget("space", "121"),
                TransportMessage(
                    media=TransportMedia("file", fd, "bytes", "application/octet-stream")
                ),
            )
        assert result.reference and evidence["calls"] == (
            ["file"] if provider == "telegram" else ["file", "message"]
        )
        assert evidence["reads"] and not evidence["loop_reads"]


async def test_qq_official_blocks(qq, tmp_path, evidence):
    platform, connection = qq
    path = tmp_path / "bytes"
    raw = b"12345678"
    path.write_bytes(raw)
    with path.open("rb") as fd:
        receipt = await send_message(
            connection,
            TransportTarget("space", "G1"),
            TransportMessage(media=TransportMedia("file", fd, "bytes", "application/octet-stream")),
            reply_to="IN-1",
        )
    puts = [item.body for item in platform.requests if item.host == "cos.example"]
    evidence.update(blocks=list(map(len, puts)))
    assert b"".join(puts) == raw and receipt.reference
    assert platform.requests[1].body["md5"] == hashlib.md5(raw, usedforsecurity=False).hexdigest()


async def test_qq_incomplete_blocks(qq, evidence):
    platform, connection = qq
    # Fixture issues two four-byte blocks, short of the actual object.
    media = TransportMedia("file", b"123456789", "file", "application/octet-stream")
    with pytest.raises(QQOfficialAPIError) as failure:
        await send_message(
            connection,
            TransportTarget("space", "G1"),
            TransportMessage(media=media),
            reply_to="IN-1",
        )
    evidence["calls"] = [item.path for item in platform.requests]
    assert not failure.value.uncertain
    assert not platform.messages() and "/v2/groups/G1/files" not in evidence["calls"]


@pytest.mark.parametrize("kind", ["image", "file"])
async def test_mutation_during_onebot_handoff(database, tmp_path, monkeypatch, evidence, kind):
    """The gateway must not see a mix of old and new bytes across local read blocks."""
    env = await scene(database, tmp_path, evidence)
    head = b"\x89PNG\r\n\x1a\n" if kind == "image" else b""
    body = head + bytes(range(256)) * 4096
    art = snapshot_bytes(env.store, "pinned", body)
    blob = next(env.store.root.glob("*.blob"))
    open_blob = env.store.open_blob

    def changing_reader(*args, **kw):
        metadata, file = open_blob(*args, **kw)

        class Change:
            def __getattr__(self, name):
                return getattr(file, name)

            def read(self, size):
                data = file.read(size)
                if data and file.tell() == len(data) and len(data) > len(head) + 16:
                    blob.write_bytes(body[::-1])
                    os.utime(blob, (0, 0))
                    evidence["changed"] = True
                return data

        return metadata, Change()

    monkeypatch.setattr(env.store, "open_blob", changing_reader)
    result = await env.service.execute(
        "send", {"file": {"artifact_id": art["artifact_id"]}}, env.context
    )
    evidence["status"] = result["status"]
    assert evidence["changed"] and not evidence["calls"]
    assert result["status"] == "failed"
    assert not list((tmp_path / "transfer").glob("*"))
