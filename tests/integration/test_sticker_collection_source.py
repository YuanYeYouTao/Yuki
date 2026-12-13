"""Background collection follows original media facts, not the context floor."""

import asyncio
import gzip
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from tests.support.native_media_cases import (
    add_photo,
    add_sticker,
    drain_native_turns,
    source_record,
    telegram_update,
)
from tests.support.native_media_cases import native_media_env as native_media_env
from tests.support.person_forget import NO_NATIVE_TASKS
from tests.support.service_dependencies import workspace_service
from tests.support.sticker_delivery import DirectoryBridge

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.media_service import ConversationMediaError
from yuki.emoji.library import EmojiLibrary
from yuki.emoji.sticker_index import StickerIndex
from yuki.gateway.providers.telegram_ingress import normalize_message
from yuki.persistence.models import ChatEventModel, ConversationMediaItemModel
from yuki.persistence.people_repository import PeopleRepository
from yuki.services.processor import _attachment_metadata
from yuki.social.service import SocialContext
from yuki.workspace.store import WorkspaceStore


def _write_evidence(turns):
    output = Path(__file__).resolve().parents[2] / "test-results" / "work-input-review"
    output.mkdir(parents=True, exist_ok=True)
    (output / "sticker-discovery.json").write_text(
        json.dumps(turns, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def _sticker_workspace(env, tmp_path):
    workspace = workspace_service(WorkspaceStore(tmp_path / "published"))
    workspace.conversation_media = env.media
    bridge = DirectoryBridge(
        tmp_path / "shared-workspace", workspace.store, cache_root=env.media.root.parent
    )
    workspace.sandbox = bridge
    return bridge, EmojiLibrary(workspace)


def _prepare_message(env, raw, source):
    return env.media.prepare_message(
        replace(
            normalize_message(raw["message"], env.gateway.client),
            source_event_id=source.id,
            conversation_id=source.canonical_conversation_id,
            person_id=source.author_person_id,
        ),
        env.media_gateway,
        source_segments=source.segments,
    )


async def test_native_collection_discoverable_from_turn_and_one_history_page(
    database, native_media_env, tmp_path
):
    env = native_media_env
    bridge, library = _sticker_workspace(env, tmp_path)
    # Fixed gzip timestamps keep both original digests and index locators reproducible.
    for label, width in (("old-sticker", 64), ("new-sticker", 128)):
        env.contents[label] = gzip.compress(
            json.dumps({"v": "5.7", "layers": [], "w": width, "h": 64}).encode(), mtime=0
        )
    named = Path("stickers/telegram/files/previous-name.tgs")
    (bridge.root / named).parent.mkdir(parents=True)
    (bridge.root / named).write_bytes(env.contents["old-sticker"])
    StickerIndex(bridge.root).catalog("telegram", named.as_posix())
    turns = {}
    try:
        for number, label in enumerate(("old-sticker", "old-photo", "new-sticker"), 1):
            raw = telegram_update(number)
            attach = add_photo if label == "old-photo" else add_sticker
            attach(raw["message"], file=label)
            await env.gateway.receive(raw)
            await drain_native_turns(env)
            source = await source_record(database, f"42:{number}")
            inbound = _prepare_message(env, raw, source)
            early = await _attachment_metadata(inbound, source, database)
            assert "sticker_index_candidate" not in early
            await env.media._cache_event(source.id, env.media_gateway, inbound)
            cached = await _attachment_metadata(inbound, source, database)
            (attachment,) = json.loads(cached.split("\n", 1)[1])
            assert attachment["cache_status"] == "cached"
            candidate = attachment.get("sticker_index_candidate")
            existed = bool(candidate and (bridge.root / candidate).exists())
            outcome = await library.collect_message(inbound, source_event_id=source.id)
            turns[source.id] = {
                "label": label,
                "turn": candidate,
                "index_before_collection": existed,
                "collected": len(outcome),
            }
        downloads = list(env.downloads)
        page = await env.harness.processor._chat._tools.social_service.execute(
            "read_chat", {}, SocialContext("turn", "read", source.canonical_conversation_id)
        )
        assert downloads == env.downloads
        for event in page["events"]:
            if event["event_id"] in turns:
                turns[event["event_id"]]["history"] = event["attachments"][0].get(
                    "sticker_index_candidate"
                )
        for facts in turns.values():
            if facts["history"]:
                index = json.loads((bridge.root / facts["history"]).read_text())
                facts["relative_path"] = index["relative_path"]
                original = (bridge.root / index["relative_path"]).read_bytes()
                assert original == env.contents[facts["label"]]
                assert index["sha256"] == hashlib.sha256(original).hexdigest()
        _write_evidence(turns)
        old, photo, new = turns.values()
        assert photo["turn"] is photo["history"] is None
        assert photo["collected"] == 0
        for sticker in (old, new):
            assert sticker["collected"] == 1
            assert sticker["turn"] and sticker["turn"] == sticker["history"]
        assert old["index_before_collection"] and not new["index_before_collection"]
        assert old["relative_path"] == named.as_posix()
        assert len(tuple((bridge.root / named.parent).iterdir())) == 2
    finally:
        await library.close()


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "reset",
        "edit",
        "forget",
    ],
)
async def test_native_sticker_collection_keeps_only_the_actual_original_source(
    database, native_media_env, tmp_path, change
):
    env = native_media_env
    raw = telegram_update()
    add_sticker(raw["message"])
    await env.gateway.receive(raw)
    await drain_native_turns(env)
    source = await source_record(database)
    inbound = _prepare_message(env, raw, source)
    assert inbound.attachments[0].is_sticker
    bridge, library = _sticker_workspace(env, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    resolve = env.media_gateway.resolve_media_file

    async def held_download(file, kind, *, max_download_bytes):
        if file == "old-sticker":
            entered.set()
            await release.wait()
        return await resolve(file, kind, max_download_bytes=max_download_bytes)

    env.media_gateway.resolve_media_file = held_download
    prefetch = asyncio.create_task(env.media._cache_event(source.id, env.media_gateway, inbound))
    collection = asyncio.create_task(library.collect_message(inbound, source_event_id=source.id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if change == "reset":
            async with database.read_session() as session:
                conversation = await session.get(
                    CanonicalConversationModel, source.canonical_conversation_id
                )
                original_generation = conversation.generation
            await env.gateway.receive(telegram_update(2, text="/ai new"))
            await drain_native_turns(env)
            async with database.read_session() as session:
                conversation = await session.get(
                    CanonicalConversationModel, source.canonical_conversation_id
                )
                assert conversation.generation == original_generation + 1
                assert conversation.starts_after_event_id >= source.id
        elif change == "edit":
            await env.gateway.receive(telegram_update(2, edit=True, text="sticker removed"))
        elif change == "forget":
            assert await PeopleRepository(database).delete_person_id(
                source.author_person_id, NO_NATIVE_TASKS
            )

        release.set()
        await prefetch
        files_root = bridge.root / "stickers"
        if change in {"edit", "forget"}:
            try:
                outcome = await collection
            except ConversationMediaError:
                outcome = ()
            assert outcome == ()
            assert not files_root.exists() or not tuple(files_root.rglob("files/*"))
            return

        # Both an unchanged conversation and /ai new keep this original file collectible.
        item, path = await env.media.authorized_path(event_id=source.id, attachment_index=0)
        content = env.contents["old-sticker"]
        assert path.read_bytes() == content
        async with database.read_session() as session:
            event = await session.get(ChatEventModel, source.id)
            cached = await session.get(ConversationMediaItemModel, (source.id, 0))
            assert event.author_person_id == source.author_person_id
            assert event.canonical_conversation_id == source.canonical_conversation_id
            assert json.loads(event.segments_json) == list(source.segments)
            assert cached.content_sha256 == hashlib.sha256(content).hexdigest()
        assert item.source_event_id == source.id
        outcome = await collection
        files = tuple(files_root.rglob("files/*")) if files_root.exists() else ()
        assert len(outcome) == len(files) == 1
        assert files[0].read_bytes() == content
        assert outcome[0].sha256 == hashlib.sha256(content).hexdigest()
        assert outcome[0].is_sticker is True
    finally:
        release.set()
        await asyncio.gather(prefetch, collection, return_exceptions=True)
        await library.close()
