"""#976. Private model management with drawing and independent connections.

Failures to distinguish before running:
* A mixed save leaves drawing or vector traffic waiting for a restart, or reports
  the new image profile as tested without ever dispatching a real request.
* A key or vendor swap closes a paid HTTP request before it returns.
* The first drawing, indexing job or memory search after saving reaches the old
  endpoint, uses the wrong key or model, or the new vector replaces the old one.
* Removing the explicit image route fails to restore automatic selection, affects
  the vector index, or enables speech transcription that the owner left off.
* Missing model information or an incompatible independent protocol persists
  partial changes, leaks a key or leaves the next valid update unusable.
* Background vision follows the new provider despite an image-capable main
  model, or fails to use the configured connection when main stops seeing.

Real QQ processing with scripted decisions, local HTTP vendors and a temporary
workspace. Evidence goes to test-results/phase3/management/independent-*.json.
"""

import asyncio
import threading
from contextlib import contextmanager

from sqlalchemy import select
from tests.integration.test_command_secrets_e2e import FIRST, SECOND
from tests.integration.test_main_model_vision_e2e import DESCRIPTION
from tests.integration.test_management_provider_e2e import apply
from tests.integration.test_model_impact_e2e import _save
from tests.integration.test_yuki_image_model_e2e import studio as studio
from tests.support.drawing_scene import BLUE, GREEN, KEY, drawn, picture
from tests.support.manage_scene import ManageScene
from tests.support.one_api_vendor import OneApiVendor, chat_answer, has_image

from yuki.memory.embedding.codec import Float32VectorCodec
from yuki.memory.embedding.worker import MemoryEmbeddingWorker
from yuki.model_runtime.secrets import read_model_secrets
from yuki.persistence.models import MemoryEmbeddingModel
from yuki.persistence.vec1 import vector_table
from yuki.vision.models import DownloadedMedia


def _vectors(body):
    vector = [1.0] + [0.0] * (body["dimensions"] - 1)
    return 200, {"data": [{"index": i, "embedding": vector} for i in range(len(body["input"]))]}


async def _index(scene):
    runtime = scene.app.memory_embeddings
    async with asyncio.timeout(10):
        while runtime.jobs is None:  # noqa: ASYNC110 - await the new SQLite profile
            await asyncio.sleep(0.01)
    await runtime.jobs.reconcile()
    # Run the scheduled batch once without starting a periodic worker.
    settings = scene.app.settings
    worker = MemoryEmbeddingWorker(
        provider=runtime.provider,
        jobs=runtime.jobs,
        interval_seconds=settings.memory_embedding_worker_interval_seconds,
        claim_limit=settings.memory_embedding_worker_claim_limit,
        retry_initial_seconds=settings.memory_embedding_retry_initial_seconds,
    )
    assert await worker.process_once() == 1
    return runtime.profile_id


async def test_one_save_switches_drawing_and_reindexes_in_the_same_application(
    loopback_provider, studio
):
    scene, old, manager, answers = studio
    answers["/embeddings"] = scene.answers["/embeddings"] = _vectors
    scene.answers["/images/generations"] = lambda _: drawn(picture(GREEN))
    observed = []

    @contextmanager
    def dispatch(task, url, model, key, dimensions=None):
        # Attribute traffic by the operation that made it, without classifying text.
        vendors = (old, scene.vendor)
        start = {v: len(v.requests) for v in vendors}
        yield
        ((origin, request),) = [
            (v.origin, row)
            for v in vendors
            for row in v.requests[start[v] :]
            if row["path"] != "/v1/chat/completions"
        ]
        endpoint = "/images/generations" if task == "draw" else "/embeddings"
        assert origin + request["path"] == url + endpoint
        assert request["authorization"] == f"Bearer {key}"
        assert request["body"]["model"] == model
        assert request["body"].get("dimensions") == dimensions
        observed.append(
            {
                "task": task,
                "path": request["path"],
                "model": request["body"]["model"],
                "dimensions": dimensions,
                "key_matches": True,
            }
        )

    vector = {
        "base_url": old.base_url,
        "provider": "openai_compatible",
        "model": "vectors-a",
        "dimensions": 2,
        "key": {"line": 2},
    }
    runtime = scene.app.memory_embeddings
    await runtime.start()
    (initial,) = await scene.say(
        f"向量用 {old.base_url}，关掉转写\n{FIRST}",
        [apply(connections={"embedding": vector, "asr": {"enabled": False}})],
    )
    assert initial["success"], initial
    assert initial["effective_state"]["status"] == "applied"
    await scene.say("记住我喜欢喝茶", ["memory add 我喜欢喝茶"])
    old_index = old.base_url, "vectors-a", FIRST, 2
    with dispatch("index", *old_index):
        original = await _index(scene)
    (first,) = await scene.rows(MemoryEmbeddingModel)
    assert first.profile_id == original
    (before,) = await scene.say("查一下连接", ["model inventory"])
    automatic = before["running"]["image_generation"]
    assert automatic["mode"] == "auto" and automatic["profile"] == "api"

    target = scene.vendor.base_url + "/next"
    change = apply(
        profiles={
            "art": {
                "base_url": target,
                "model": "canvas",
                "protocol": "chat_completions",
                "key": {"line": 2},
            }
        },
        routes={"image_generation": "art"},
        connections={"embedding": dict(vector, base_url=target, model="vectors-b", dimensions=3)},
    )
    entered, release = threading.Event(), threading.Event()

    def outstanding(body):
        entered.set()
        release.wait(timeout=15)
        return _vectors(body)

    answers["/embeddings"] = outstanding
    with dispatch("inflight", *old_index):
        previous = asyncio.create_task(runtime.doctor())
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            saved, pending = await scene.say(
                f"画图和向量都改用 {target}，不改其他设置\n{SECOND}", [change], ["model inventory"]
            )
        finally:
            release.set()
        assert await previous == 2
    assert saved["success"] and not saved["change"]["tested"], saved
    assert saved["effective_state"]["status"] == "applied"
    assert saved["change"]["purposes"]["image_generation"] == {
        "before": [],
        "saved": ["art"],
        "running": ["art"],
    }
    assert not pending["pending_restart"]
    assert pending["running"]["image_generation"]["profile"] == "art"
    auto_selection = {"mode": "auto", "profile": automatic["profile"]}
    assert saved["change"]["consumers"]["drawing"] == {
        "before": auto_selection,
        "saved": {"mode": "explicit", "profile": "art"},
        "running": {"mode": "explicit", "profile": "art"},
    }
    assert pending["saved"]["connection.embedding"]["model"] == "vectors-b"
    assert pending["running"]["embedding"]["model"] == "vectors-b"

    async def consume(drawing, color, index, query):
        with dispatch("draw", *drawing):
            (result,) = await scene.say("画一片海", [("draw", {"prompt": "海"})])
        assert result["status"] == "succeeded", result
        (item,) = result["images"]
        path = manager.files.root / item["path"].removeprefix("/workspace/")
        assert path.read_bytes() == picture(color)
        with dispatch("query", *index):
            (found,) = await scene.say("查记忆", [("search_memory", {"query": query})])
        assert first.fact_id in {item["fact_id"] for item in found["memories"]}

    auto = old.base_url, automatic["model"], KEY
    new_index = target, "vectors-b", SECOND, 3
    # None of the search terms match the stored text. Only the vector can find it.
    with dispatch("index", *new_index):
        current = await _index(scene)
    assert current != original
    await consume((target, "canvas", SECOND), GREEN, new_index, "下午饮品")
    active, restored = await scene.say(
        "画图改回自动", ["model inventory"], ["model route image_generation auto"]
    )
    assert not active["pending_restart"] and restored["success"]
    assert active["running"]["image_generation"]["profile"] == "art"
    assert active["running"]["embedding"]["model"] == "vectors-b"
    assert not active["running"]["asr"]["enabled"]
    await consume(auto, BLUE, new_index, "早晨饮品")
    await scene.app.memory_embeddings.close()
    async with scene.database.read_session() as session:
        for profile, dimensions in ((original, 2), (current, 3)):
            vectors = vector_table(profile)
            row = (await session.execute(select(vectors))).one()
            assert row.fact_id == first.fact_id
            if profile == original:
                assert row.rowid == first.id
            assert Float32VectorCodec().decode(row.vector, dimensions=dimensions).values[0] == 1

    assert all(
        not row["authorization"]
        for row in scene.vendor.requests
        if row["path"] == "/v1/chat/completions"
    )
    _save(
        "independent-draw-vector",
        {
            "change": saved["change"]["purposes"]["image_generation"],
            "drawing": saved["change"]["consumers"]["drawing"],
            "requests": observed,
            "retained_index_dimensions": [2, 3],
            "asr": active["running"]["asr"]["enabled"],
        },
    )


async def test_missing_or_incompatible_vision_keeps_main_then_selects_eligible_provider(
    database, tmp_path, loopback_provider
):
    with OneApiVendor({"/chat/completions": lambda _: chat_answer(DESCRIPTION)}) as other:
        async with ManageScene(database, tmp_path) as scene:
            await scene.say(f"/ai secret model main {FIRST}")
            await scene.admin("model edit main capabilities tools,structured_output,image_input")
            address = other.base_url
            text = f"独立识图服务用 {address}\n{SECOND}"
            destination = {"base_url": address, "key": {"line": 2}}
            previous = scene.profiles.read_bytes(), read_model_secrets(scene.profiles)[0]
            errors = []
            for extra in ({}, {"model": "separate", "protocol": "responses"}):
                (refused,) = await scene.say(
                    text, [apply(connections={"vision": {**destination, **extra}})]
                )
                assert refused["error"] == "validation_error"
                assert (
                    scene.profiles.read_bytes(),
                    read_model_secrets(scene.profiles)[0],
                ) == previous
                errors.append(refused["error"])
            (saved,) = await scene.say(
                text, [apply(connections={"vision": dict(destination, model="separate")})]
            )
            assert saved["success"] and not other.requests, saved
            chat = scene.answers["/chat/completions"]
            scene.answers["/chat/completions"] = lambda body: (
                chat_answer(DESCRIPTION) if has_image(body) else chat(body)
            )
            content = picture(BLUE)
            prepared = scene.app.media.image_preprocessor.prepare(
                DownloadedMedia(
                    content=content,
                    content_type="image/png",
                    content_hash="",
                    byte_size=len(content),
                ),
                source="current",
            )
            used = []
            for role, vendor, model, key in (
                ("main", scene.vendor, "main-model", FIRST),
                ("vision", other, "separate", SECOND),
            ):
                if role == "vision":
                    await scene.admin("model edit main capabilities tools,structured_output")
                (inventory,) = await scene.say("谁来识图？", ["model inventory"])
                assert inventory["running"]["background_vision"] == role
                observed = await scene.app.media.provider.analyze((prepared,), "说明画面")
                assert observed.items
                request = vendor.requests[-1]
                assert has_image(request["body"]) and request["body"]["model"] == model
                assert request["authorization"] == f"Bearer {key}"
                used.append({"source": role, "model": request["body"]["model"]})
            await scene.app.media.vision.close()
            assert len(other.requests) == 1
            assert sum(has_image(row["body"]) for row in scene.vendor.requests) == 1
            _save("independent-vision", {"rejected": errors, "observed": used})
