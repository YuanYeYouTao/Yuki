"""E2E (#762): a new sticker's description is a paid vision call under VisionService's limits.

The actual ``ApplicationContainer`` wires the conversation media cache, the sticker library
and VisionService; only the paid provider is a counting fake injected through the
container. Facts go to ``test-results/sticker-vision-admission-e2e.json`` without IDs or
timings, so two runs of one commit write the same bytes.

Failure cases written before the change:

S1 new stickers from one sender beyond the per-person vision limit each still buy a
   description (the limit bounds the other vision entries only);
S2 more sticker descriptions decode and call the provider at once than the global vision
   concurrency allows;
S3 an original larger than the vision read cap (``vision_max_download_bytes``) is read
   whole, decoded and described;
S4 a refused description (limit, read cap) drops the sticker itself from the catalog, or
   is bought later after all;
S5 (unit, ``test_emoji_description_reads``) an original that changed after collection is
   still described.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import random
from pathlib import Path

from PIL import Image
from tests.conftest import make_settings
from tests.support.event_seed import seed_scoped_event
from tests.support.model_profiles import write_fake_profiles
from tests.support.social_identity_cases import social_env
from tests.unit.test_sticker_library import LocalDirectoryBridge

from yuki.container import ApplicationContainer
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import AttachmentKind, InboundMessage, MessageAttachment, SenderIdentity
from yuki.vision.fake import FakeVisionProvider

ARTIFACT = (
    Path(__file__).resolve().parents[2] / "test-results" / "sticker-vision-admission-e2e.json"
)
READ_CAP = 16_384
PER_SENDER = 2


def _png(seed: int, side: int) -> bytes:
    noise = random.Random(seed)
    image = Image.new("RGB", (side, side))
    image.putdata([tuple(noise.randrange(256) for _ in range(3)) for _ in range(side * side)])
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class _CountingVision(FakeVisionProvider):
    """Counts physical provider calls and how many overlap."""

    def __init__(self) -> None:
        super().__init__(delay_seconds=0.05)
        self.running = 0
        self.peak = 0

    async def analyze(self, inputs, question, *, options=None):
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            return await super().analyze(inputs, question, options=options)
        finally:
            self.running -= 1


async def test_sticker_descriptions_use_vision_limits(database, tmp_path, monkeypatch):
    env = await social_env(database, tmp_path / "social")
    vision = _CountingVision()
    app = ApplicationContainer(
        make_settings(
            database.url,
            model_profiles_file=write_fake_profiles(tmp_path / "models.toml"),
            plugin_system_enabled=False,
            plugin_directory=tmp_path / "plugins",
            workspace_directory=tmp_path / "artifacts",
            conversation_media_cache_directory=tmp_path / "conversation-media",
            social_transfer_directory=tmp_path / "transfer",
            semantic_participation_state_path=tmp_path / "participation.sqlite3",
            memory_embedding_enabled=False,
            memory_embedding_worker_enabled=False,
            memory_self_reflection_enabled=False,
            memory_dream_enabled=False,
            memory_maintenance_enabled=False,
            conversation_proactive_wakeup_enabled=False,
            conversation_autonomous_enabled=False,
            vision_enabled=True,
            vision_provider="fake",
            vision_base_url="http://127.0.0.1:9/v1",
            vision_api_key="synthetic-only",
            vision_model="fake-vision",
            vision_global_concurrency=1,
            vision_per_user_requests_per_minute=PER_SENDER,
            vision_max_download_bytes=READ_CAP,
        ),
        database=database,
        vision_provider=vision,
    )
    bridge = LocalDirectoryBridge(
        tmp_path / "manager-workspace",
        app.workspace_service.store,
        cache_root=app.conversation_media.root.parent,
    )

    async def manager_file(method, arguments, *, request_id, **_kwargs):
        return await bridge.execute(method, arguments, request_id=request_id)

    monkeypatch.setattr(app.sandbox_client, "execute", manager_file)

    async def receive(identifier: str, content: bytes, *, sender: str) -> tuple:
        locator = "data:image/png;base64," + base64.b64encode(content).decode()
        segment = {"type": "image", "data": {"file": locator, "sub_type": 1}}
        event = (
            await seed_scoped_event(
                env.service.writer,
                scope=ConversationScope.group("80001", "20001"),
                origin_key=identifier,
                sender_user_id="10001",
                direction="inbound",
                content="",
                segments=(segment,),
            )
        ).event
        message = InboundMessage(
            identifier,
            identifier,
            "message",
            ScopeType.GROUP,
            SenderIdentity("10001"),
            text="",
            platform="qq",
            group_id="20001",
            bot_user_id="80001",
            person_id=sender,
            space_id="space-20001",
            source_event_id=event.id,
            conversation_id=event.canonical_conversation_id,
            segments=(segment,),
            attachments=(
                MessageAttachment(
                    AttachmentKind.IMAGE,
                    "image",
                    segment_index=0,
                    file=locator,
                    sub_type="1",
                    is_sticker=True,
                ),
            ),
        )
        message = app.conversation_media.prepare_message(
            message, None, source_segments=event.segments
        )
        _, assets = await asyncio.gather(
            app.conversation_media._cache_event(event.id, None, message),
            app.emoji_library.collect_message(message, source_event_id=event.id),
        )
        return assets

    small = [_png(seed, 8) for seed in range(5)]
    large = _png(99, 96)
    assert all(len(content) < READ_CAP for content in small) and len(large) > READ_CAP
    try:
        collected = await asyncio.gather(
            *(
                receive(f"sticker-{index}", content, sender="person-a")
                for index, content in enumerate(small)
            ),
            receive("sticker-large", large, sender="person-b"),
        )
        await asyncio.gather(*tuple(app.emoji_library._tasks), return_exceptions=True)
        calls_after_settle = len(vision.requests)
        await asyncio.sleep(0.2)
    finally:
        await asyncio.wait_for(app.close(), 5)
    facts = {
        "stickers_received": len(collected),
        "stickers_collected": sum(len(assets) for assets in collected),
        "provider_calls": len(vision.requests),
        "provider_calls_later": len(vision.requests) - calls_after_settle,
        "provider_peak_concurrency": vision.peak,
        "oversized_original_described": any(
            inputs[0].media_hash == hashlib.sha256(large).hexdigest()
            for inputs, _instruction in vision.requests
        ),
    }
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {"suite": "tests/integration/test_sticker_vision_admission_e2e.py", "facts": facts},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    assert facts["stickers_collected"] == 6, facts  # S4: refused descriptions keep the sticker
    assert facts["provider_calls"] == PER_SENDER, facts  # S1 + S3
    assert facts["provider_calls_later"] == 0, facts  # S4: no later purchase
    assert facts["provider_peak_concurrency"] == 1, facts  # S2
    assert facts["oversized_original_described"] is False, facts  # S3
