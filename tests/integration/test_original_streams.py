"""End-to-end original delivery and cache publication with synthetic source files.

Failure matrix before implementation:
* Large originals must not turn into a single ASGI frame or lose digest/length.
  Corruption, a wrong version, or a lost source must not disclose any bytes.
* A disconnect while reading or sending must release the pinned descriptor only
  after the worker exits. A path replacement must not switch versions and an
  in-place edit must not leak bytes from the replacement.
* Concurrent consumers and cache GC must not duplicate, drop, or silently
  substitute a staged file. Edited bytes must fail before publication.
* During publication a pinned reader and a reader that has not opened the file
  must keep the same bytes. Manager needs a single link, even before cleanup.
  Across filesystems a single verified copy replaces a move, without redownloading.
* Disk exhaustion at publication must leave neither a cache receipt nor a part,
  preserve a live reader and allow retry without another network request.
  Published previews inherit the original lifetime, including after a failed rename.
* Updating preview metadata can select a second path for the same download.
  It must not move or redate the original preview.
The existing client and shared-media journeys exercise identity/owner changes,
expiry, source edits, consumer/last-consumer cancellation and per-reader limits.
"""

import asyncio
import errno
import hashlib
import json
import os
import shutil
import threading
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from tests.integration.test_sticker_preview_cache import _TGS, inspect, original
from tests.integration.test_telegram_attachment_tools import attachment_tools as attachment_tools
from tests.support.workspace_snapshots import snapshot_bytes
from tests.unit.test_client_files import admin as admin
from tests.unit.test_client_files import app_context, bearer, drain, owner, upload
from tests.unit.test_client_files import app_env as app_env
from tests.unit.test_shared_inbound_media import admitted_media as admitted_media

from yuki.conversation.media_service import ConversationMediaError
from yuki.media.resolver import read_local_media
from yuki.persistence.models import ChatEventModel, ConversationMediaItemModel


@pytest.fixture
def evidence(request):
    trace = {}
    yield trace
    directory = Path("test-results/phase1-media")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{request.node.name}.json").write_text(
        json.dumps(trace, indent=2, sort_keys=True) + "\n"
    )


async def _download(env, database, kind, data):
    device, _ = await owner(env, database)
    headers = bearer(device["token"])
    if kind == "artifact":
        original = snapshot_bytes(env.store, "result.bin", data)
        result = await env.social.execute(
            "send",
            {"file": {"artifact_id": original["artifact_id"]}, "text": "result"},
            await app_context(env, device),
        )
        assert result["status"] == "succeeded"
        return (
            f"/client/v1/artifacts/{original['artifact_id']}?version={original['sha256']}",
            headers,
        )
    media = (await upload(env, device, data, name="input.bin")).json()["data"]
    sent = await env.client.post(
        "/client/v1/messages",
        json={"request_id": str(uuid4()), "text": "read", "attachments": [media["media_id"]]},
        headers=headers,
    )
    await drain(env)
    principal = await env.identity.authenticate(device["token"])
    event = sent.json()["data"]["event_id"]
    return (
        f"/client/v1/conversations/{principal.conversation_id}/events/{event}/attachments/0",
        headers,
    )


@pytest.mark.parametrize("kind", ["artifact", "attachment"])
async def test_original_serves_multiple_chunks(app_env, database, evidence, kind):
    data = bytes(range(256)) * (shutil.COPY_BUFSIZE // 64) + b"tail"
    digest = hashlib.sha256(data).hexdigest()
    url, headers = await _download(app_env, database, kind, data)
    sizes = []

    async def observe(scope, receive, send):
        async def record(message):
            if message["type"] == "http.response.body" and message.get("body"):
                sizes.append(len(message["body"]))
            await send(message)

        await app_env.app(scope, receive, record)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=observe), base_url="http://test"
    ) as client:
        result = await client.get(url, headers=headers)
    assert result.status_code == 200 and result.content == data
    assert result.headers["content-length"] == str(len(data))
    assert result.headers["etag"] == f'"{digest}"'
    evidence.update(sha256=digest, chunk_sizes=sizes)
    if kind == "attachment":
        app_env.files.uploads.path(digest).write_bytes(bytes(len(data)))
        rejected = await app_env.client.get(url, headers=headers)
        assert rejected.status_code == 404
        evidence.update(corrupt_status=rejected.status_code)
    assert len(sizes) > 1 and sum(sizes) == len(data)


async def test_original_cancellation_closes_pinned_file(app_env, database, evidence, monkeypatch):
    url, headers = await _download(app_env, database, "artifact", bytes(shutil.COPY_BUFSIZE * 2))
    open_blob = app_env.store.open_blob
    streams = []
    started = asyncio.Event()

    def observe_open(*args, **kwargs):
        metadata, stream = open_blob(*args, **kwargs)
        streams.append(stream)
        return metadata, stream

    monkeypatch.setattr(app_env.store, "open_blob", observe_open)

    async def observe(scope, receive, send):
        async def block(message):
            if message["type"] == "http.response.body" and message.get("body"):
                started.set()
                await asyncio.Event().wait()
            await send(message)

        await app_env.app(scope, receive, block)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=observe), base_url="http://test"
    ) as client:
        request = asyncio.create_task(client.get(url, headers=headers))
        try:
            await asyncio.wait_for(started.wait(), 5)
            evidence["pinned_at_send"] = len(streams) == 1 and not streams[0].closed
        finally:
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
    evidence["closed_at_cancel"] = all(stream.closed for stream in streams)
    assert evidence == {"pinned_at_send": True, "closed_at_cancel": True}


@pytest.mark.parametrize("cross_device", [False, True])
async def test_cache_publishes_original(admitted_media, evidence, monkeypatch, cross_device):
    env = admitted_media
    env.release.set()
    prepared = env.message.attachments[0].prepared_media
    opened = []
    open_file = Path.open
    fdopen = os.fdopen

    def record_path(path, mode="r", *args, **kwargs):
        if mode == "rb":
            opened.append(path)
        return open_file(path, mode, *args, **kwargs)

    def record_fd(fd, mode="r", *args, **kwargs):
        if mode == "rb":
            opened.append(fd)
        return fdopen(fd, mode, *args, **kwargs)

    replace = os.replace
    source = await prepared.source()
    original, digest = source
    with original.open("rb") as pinned:
        identity = os.fstat(pinned.fileno())

        def different_mount(src, dst):
            if src.parent != dst.parent:
                raise OSError(errno.EXDEV, "different mount")
            return replace(src, dst)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", record_path)
            patch.setattr(os, "fdopen", record_fd)
            if cross_device:
                patch.setattr(os, "replace", different_mount)
            await env.media.cleanup()
            item, path = await env.media.authorized_path(event_id=env.event.id, attachment_index=0)
        assert pinned.read() == env.data
    assert read_local_media(source, len(env.data)).content == env.data
    assert (await prepared.resolve(len(env.data))).content == env.data
    published = path.stat()
    evidence.update(
        requests=len(env.calls),
        sha256=digest,
        same_original=os.path.samestat(identity, published),
        links=published.st_nlink,
        staged_reads=len(opened),
    )
    assert item.content_sha256 == digest == hashlib.sha256(env.data).hexdigest()
    await prepared.close()
    await env.media.cleanup()
    assert path.read_bytes() == env.data
    assert evidence["requests"] == 1 and evidence["same_original"] != cross_device
    assert published.st_nlink == 1
    assert len(opened) == int(cross_device)


@pytest.mark.parametrize("cause", ["disk_full", "changed"])
async def test_cache_failed_publication(admitted_media, database, evidence, monkeypatch, cause):
    env = admitted_media
    env.release.set()
    prepared = env.message.attachments[0].prepared_media
    source, digest = await prepared.source()
    with source.open("rb") as stream:
        original = Path(stream.name)

    def no_space(*_args):
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        if cause == "disk_full":
            patch.setattr(os, "replace", no_space)
        else:
            await asyncio.to_thread(original.write_bytes, bytes(len(env.data)))
            # Same-size writes in the same filesystem clock tick can share a stat token.
            os.utime(original, (0, 0))
        with pytest.raises((ConversationMediaError, OSError)) as failure:
            await env.media.authorized_path(event_id=env.event.id, attachment_index=0)
    async with database.read_session() as session:
        item = await session.get(ConversationMediaItemModel, (env.event.id, 0))
        assert not item.cache_name and item.cache_status != "cached"
    evidence.update(
        error=type(failure.value).__name__, pending=len(list(env.media.root.rglob("*.part")))
    )
    assert evidence["pending"] == 0
    if cause == "disk_full":
        assert failure.value.errno == errno.ENOSPC
        assert await asyncio.to_thread(original.read_bytes) == env.data
        item, path = await env.media.authorized_path(event_id=env.event.id, attachment_index=0)
        assert item.content_sha256 == digest and path.read_bytes() == env.data
        evidence["retry_sha256"] = digest
    evidence["requests"] = len(env.calls)
    assert len(env.calls) == 1


@pytest.mark.parametrize("attachment_tools", [_TGS], indirect=True)
async def test_preview_retry_after_full_disk(attachment_tools, evidence, monkeypatch):
    case = attachment_tools
    inbound = original(case, preview=True)
    item, path = await case.media.authorized_path(event_id=case.source.id, attachment_index=0)

    def no_space(*_args):
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", no_space)
        await case.media._cache_event(case.source.id, case.original_client, inbound)
    assert path.exists() and not list(path.parent.glob("preview-*"))
    assert not list(path.parent.glob("*.part"))
    recovered = await inspect(case, "recovered")
    assert recovered.images
    evidence.update(
        preview_fetches=case.wire.count(("GET", "/file/botfixture-a/photos/preview.png")),
        saved_previews=len(list(path.parent.glob("preview-*"))),
        sha256=item.content_sha256,
    )
    assert evidence["preview_fetches"] == evidence["saved_previews"] == 1


@pytest.mark.parametrize("attachment_tools", [_TGS], indirect=True)
async def test_metadata_edit_keeps_published_preview(attachment_tools, database, evidence):
    case = attachment_tools
    inbound = original(case, preview=True)
    await case.media._cache_event(case.source.id, case.original_client, inbound)
    _, path = await case.media.authorized_path(event_id=case.source.id, attachment_index=0)
    first = next(path.parent.glob("preview-*"))
    before = first.stat()
    async with database.immediate_session() as writer:
        event = await writer.get(ChatEventModel, case.source.id)
        segments = json.loads(event.segments_json)
        segments[0]["data"]["preview"]["file_size"] = before.st_size
        event.segments_json = json.dumps(segments)
    updated = await inspect(case, "preview-metadata")
    previews = list(path.parent.glob("preview-*"))
    evidence.update(
        previews=len(previews),
        downloads=case.wire.count(("GET", "/file/botfixture-a/photos/preview.png")),
        links=[p.stat().st_nlink for p in previews],
    )
    assert updated.images and evidence == {"previews": 2, "downloads": 1, "links": [1, 1]}
    assert os.path.samestat(before, first.stat()) and before.st_mtime_ns == first.stat().st_mtime_ns
    assert len({p.read_bytes() for p in previews}) == 1


@pytest.mark.parametrize("in_place", [True, False])
async def test_original_changed_during_delivery(app_env, database, in_place, evidence):
    data = bytes(shutil.COPY_BUFSIZE * 2)
    digest = hashlib.sha256(data).hexdigest()
    url, headers = await _download(app_env, database, "attachment", data)
    path = app_env.files.uploads.path(digest)
    sizes = []

    async def observe(scope, receive, send):
        async def change(message):
            if message["type"] == "http.response.body" and message.get("body"):
                if not sizes:
                    replacement = path if in_place else path.with_suffix(".replacement")
                    replacement.write_bytes(b"x" * len(data))
                    if in_place:
                        os.utime(replacement, (0, 0))
                    else:
                        os.replace(replacement, path)
                sizes.append(len(message["body"]))
            await send(message)

        await app_env.app(scope, receive, change)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=observe, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        result = await client.get(url, headers=headers)
    evidence.update(
        sent=sum(sizes), before=len(data), sha256=hashlib.sha256(result.content).hexdigest()
    )
    assert result.status_code == 200 and result.content == data[: len(result.content)]
    assert len(result.content) == (sizes[0] if in_place else len(data))


async def test_cancel_while_worker_reads(app_env, database, monkeypatch, evidence):
    url, headers = await _download(app_env, database, "artifact", bytes(shutil.COPY_BUFSIZE * 2))
    open_blob = app_env.store.open_blob
    entered, release = threading.Event(), threading.Event()
    streams = []

    def watch(*args, **kwargs):
        metadata, stream = open_blob(*args, **kwargs)
        streams.append(stream)
        read = stream.read

        def blocked(amount):
            entered.set()
            assert release.wait(5)
            evidence["closed_before_worker_end"] = stream.closed
            return read(amount)

        stream.read = blocked
        return metadata, stream

    monkeypatch.setattr(app_env.store, "open_blob", watch)
    active = asyncio.create_task(app_env.client.get(url, headers=headers))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        active.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await active
    evidence["closed_after_cancel"] = streams[0].closed
    assert evidence == {"closed_before_worker_end": False, "closed_after_cancel": True}
