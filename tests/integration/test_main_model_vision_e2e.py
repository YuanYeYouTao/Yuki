"""E2E: a main model that sees also describes stickers and plugin pictures.

Sticker descriptions and the plugin vision call only ran on a separate ``[vision]``
connection with its own key. A new install has none, so no sticker was ever described and
choosing one by meaning had only its file name to go by.

The actual ``ApplicationContainer`` over a loopback vendor that knows one key; the picture,
the sticker library, VisionService and the model executor are the real ones.

Failure cases, written before the change:
  V1  without a vision connection a new sticker stays undescribed although the main model
      reads images;
  V2  the picture never reaches the vendor, or goes out without the main model's own key;
  V3  a main model without image input is sent a picture anyway, or the sticker is lost;
  V4  switching the separate vision connection off also blinds a main model that sees;
  V5  a separate vision connection is asked although the main model sees for itself;
  V8  a main model without image input no longer gets the separate connection's help;
  V6  the call is missing from the model usage records;
  V7  a reply that is not the asked JSON, or a refusal by the vendor, loses the sticker.

Facts go to ``test-results/main-model-vision-e2e.json`` without IDs or timings.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import make_url
from tests.conftest import make_settings
from tests.support.event_seed import seed_scoped_event
from tests.support.one_api_vendor import OneApiVendor, chat_answer, has_image, refusal
from tests.support.social_identity_cases import social_env
from tests.unit.test_sticker_library import LocalDirectoryBridge

from yuki.container import ApplicationContainer
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import AttachmentKind, InboundMessage, MessageAttachment, SenderIdentity
from yuki.model_runtime.models import ModelTask

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "main-model-vision-e2e.json"
MAIN_KEY, VISION_KEY = "main-key-synthetic", "vision-key-synthetic"
DESCRIPTION = json.dumps(
    {
        "items": [
            {
                "index": 1,
                "description": "橘猫趴在键盘上",
                "ocr_text": "下班",
                "is_emoji": True,
                "emotion_tags": ["疲惫"],
                "usage_scenarios": ["下班"],
                "confidence": 0.9,
            }
        ],
        "overall_description": "一只趴在键盘上的橘猫",
    },
    ensure_ascii=False,
)


def _profiles(path: Path, base_url: str, *, images: bool, vision: str = "") -> Path:
    capabilities = ["tools", "structured_output", "reasoning", *(["image_input"] * images)]
    path.write_text(
        f'schema_version = 3\n[profiles.main]\nprovider = "openai_compatible"\n'
        f'protocol = "chat_completions"\nmodel = "vendor-model"\nbase_url = "{base_url}"\n'
        'api_key_env = "YUKI_TEST_MAIN_KEY"\ntimeout_seconds = 10\nmax_retries = 0\n'
        "default_temperature = 0.7\ndefault_max_output_tokens = 2048\n"
        f"capabilities = {json.dumps(capabilities)}\n[routes]\n"
        + "".join(f'{task.value} = "main"\n' for task in ModelTask)
        + vision,
        encoding="utf-8",
    )
    return path


def _sticker() -> str:
    output = io.BytesIO()
    Image.new("RGB", (24, 24), (240, 140, 20)).save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode()


async def _collect(database: Any, tmp_path: Path, monkeypatch: Any, profiles: Path) -> dict:
    """Receive one sticker in a group and report what the library knows about it."""
    env = await social_env(database, tmp_path / "social")
    monkeypatch.setenv("YUKI_TEST_MAIN_KEY", MAIN_KEY)
    monkeypatch.setenv("YUKI_TEST_VISION_KEY", VISION_KEY)
    app = ApplicationContainer(
        make_settings(
            database.url,
            model_profiles_file=profiles,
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
            vision_enabled=False,
        ),
        database=database,
    )
    bridge = LocalDirectoryBridge(
        tmp_path / "manager-workspace",
        app.workspace_service.store,
        cache_root=app.conversation_media.root.parent,
    )

    async def manager_file(method, arguments, *, request_id, **_kwargs):
        return await bridge.execute(method, arguments, request_id=request_id)

    monkeypatch.setattr(app.sandbox_client, "execute", manager_file)
    await app.model_invocations.writer.start()
    locator = _sticker()
    segment = {"type": "image", "data": {"file": locator, "sub_type": 1}}
    try:
        event = (
            await seed_scoped_event(
                env.service.writer,
                scope=ConversationScope.group("80001", "20001"),
                origin_key="sticker-1",
                sender_user_id="10001",
                direction="inbound",
                content="",
                segments=(segment,),
            )
        ).event
        message = InboundMessage(
            "sticker-1",
            "sticker-1",
            "message",
            ScopeType.GROUP,
            SenderIdentity("10001"),
            text="",
            platform="qq",
            group_id="20001",
            bot_user_id="80001",
            person_id="person-a",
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
        _, collected = await asyncio.gather(
            app.conversation_media._cache_event(event.id, None, message),
            app.emoji_library.collect_message(message, source_event_id=event.id),
        )
        await asyncio.gather(*tuple(app.emoji_library._tasks), return_exceptions=True)
        await app.emoji_library.rebuild(platform="qq")
        (asset,) = await app.emoji_library.search("橘猫", platform="qq", limit=5) or (None,)
    finally:
        await app.model_invocations.writer.close()
        await asyncio.wait_for(app.close(), 5)
    # The diagnostic writer was started independently of the lifecycle.
    with sqlite3.connect(str(make_url(database.url).database)) as saved:
        recorded = saved.execute(
            "SELECT task, profile_id, success FROM model_invocations"
        ).fetchall()
    return {
        "in_catalog": len(collected) == 1,
        "found_by_meaning": asset is not None,
        "description": asset.description if asset else "",
        "tags": sorted(asset.tags) if asset else [],
        "recorded": [[row[0], row[1], bool(row[2])] for row in recorded],
    }


VISION = (
    '[vision]\nenabled = {enabled}\nbase_url = "{url}"\nmodel = "separate-vision"\n'
    'api_key_env = "YUKI_TEST_VISION_KEY"\n'
)


@pytest.mark.parametrize(
    "case",
    [
        "main_model",
        "text_only_model",
        "switched_off",
        "separate_vision",
        "text_only_with_vision",
        "prose",
        "refused",
    ],
)
async def test_one_model_also_describes_stickers(case, database, tmp_path, monkeypatch):
    replies = {
        "prose": lambda _body: chat_answer("一只趴在键盘上的橘猫"),
        "refused": lambda _body: refusal(),
    }
    with OneApiVendor(
        {"/chat/completions": replies.get(case, lambda _body: chat_answer(DESCRIPTION))}
    ) as vendor:
        vision = (
            VISION.format(enabled="false", url=vendor.base_url)
            if case == "switched_off"
            else VISION.format(enabled="true", url=vendor.base_url)
            if case in {"separate_vision", "text_only_with_vision"}
            else ""
        )
        facts = await _collect(
            database,
            tmp_path,
            monkeypatch,
            _profiles(
                tmp_path / "models.toml",
                vendor.base_url,
                images=not case.startswith("text_only"),
                vision=vision,
            ),
        )
        facts["requests"] = [
            {
                "model": item["body"].get("model"),
                "picture": has_image(item["body"]),
                "key": item["authorization"].removeprefix("Bearer "),
            }
            for item in vendor.requests
        ]
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    saved = json.loads(ARTIFACT.read_text(encoding="utf-8")) if ARTIFACT.is_file() else {}
    saved[case] = facts
    ARTIFACT.write_text(
        json.dumps(saved, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    assert facts["in_catalog"], facts  # V3 + V7: whatever happens, the sticker stays
    own = [{"model": "vendor-model", "picture": True, "key": MAIN_KEY}]
    if case in {"main_model", "switched_off", "separate_vision"}:
        assert facts["requests"] == own, facts  # V1 + V2, V4, V5
        assert facts["found_by_meaning"] and "疲惫" in facts["tags"], facts  # V1
        assert facts["recorded"] == [["chat_agent", "main", True]], facts  # V6
    elif case == "text_only_model":
        assert facts["requests"] == [], facts  # V3
    elif case == "text_only_with_vision":
        assert facts["requests"] == [
            {"model": "separate-vision", "picture": True, "key": VISION_KEY}
        ], facts  # V8
        assert facts["found_by_meaning"], facts
    elif case == "prose":
        assert facts["requests"] == own and facts["found_by_meaning"], facts  # V7
    else:
        assert facts["requests"] == own, facts  # V7: refused once, never bought again
        assert facts["recorded"] == [["chat_agent", "main", False]], facts
