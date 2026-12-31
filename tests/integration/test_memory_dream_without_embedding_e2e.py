"""E2E: the nightly Dream is complete without an embedding connection.

Before the change an install without embeddings (what both setups produced unless a key was
entered) refused every plan. No run was ever created, so nothing was ever published: even a
fact the user explicitly asked to remember never reached the prompt, no profile or episode
list appeared, and health still reported the Dream as fine.

Real SQLite, the real incremental plan, the real worker loop (``DreamWorker.start``) and real
chat turns; only the model replies and the wall clock are stand-ins.

Failure cases, written before the change:
  N1  without an embedding connection the slot creates no run and publishes nothing;
  N2  embeddings switched on without a key behave like N1;
  N3  two wordings of one thing are never put before the model together, so duplicates stay;
  N4  text grouping mixes owners: a private fact lands in one request with another person's;
  N5  a second night without changes pays for a model call again;
  N6  connecting embeddings later re-reviews (and re-bills) everything already reviewed;
  N7  grouping by stored vectors changes for installs that have them
      (kept by ``test_memory_dream.py`` and ``test_dream_slot_replan_e2e.py``);
  N8  a computer asleep at the scheduled hour skips the night, and with it publication;
  N9  a start before the hour, or a second poll after it, runs a slot twice;
  N10 text grouping stalls on a partition as large as production's largest (about 1,000).

Each case writes normalized JSON to ``test-results/dream-without-embedding/<case>.json``;
identical input gives byte-identical artifacts.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.integration.test_memory_stock_cleanup_e2e import (
    _OrthogonalEmbedding,
    _refs,
    _scheduled_dream,
)
from tests.support.memory_episode_scene import EpisodeScene

from yuki.memory.dream import worker as worker_module
from yuki.memory.dream.db_models import MemoryDreamRunModel
from yuki.memory.lexical import text_neighbors

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "dream-without-embedding"


class _Clock(datetime):
    current = datetime(2026, 12, 5, 21, 30, tzinfo=UTC)  # 2026-12-06 05:30 Asia/Shanghai

    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return cls.current if tz is None else cls.current.astimezone(tz)


def _shanghai(day: int, hour: int, minute: int = 0) -> None:
    from zoneinfo import ZoneInfo

    _Clock.current = datetime(
        2026, 12, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai")
    ).astimezone(UTC)


@pytest.fixture
async def scene(database, tmp_path, monkeypatch):
    _shanghai(6, 5, 30)
    monkeypatch.setattr(worker_module, "datetime", _Clock)
    return await _build(database, tmp_path)


async def _build(database, tmp_path, **settings: Any) -> EpisodeScene:
    scene = await EpisodeScene(database, tmp_path).build(
        memory_dream_timezone="Asia/Shanghai",
        memory_dream_schedule_hour=5,
        memory_dream_poll_seconds=0.01,
        **settings,
    )
    scene.offered = []
    scene.selection_responder = lambda request: json.dumps({"selected": []})

    def respond(request) -> str:
        rows = [
            row for message in request.messages[1:] for row in _refs(json.loads(message.content))
        ]
        scene.offered.append(sorted(row["content"] for row in rows))
        refs = [row["ref"] for row in rows]
        if len(rows) == 2 and all("猫" in row["content"] for row in rows):
            anchor = next(row["ref"] for row in rows if "三花猫" in row["content"])
            return json.dumps(
                {"actions": [{"operation": "merge", "source_refs": refs, "anchor_ref": anchor}]}
            )
        return json.dumps({"actions": [{"operation": "keep", "source_refs": refs}]})

    scene.dream_responder = respond
    return scene


async def _runs(scene: EpisodeScene) -> list[tuple[str | None, str, int]]:
    async with scene.database.read_session() as reader:
        rows = await reader.execute(
            select(
                MemoryDreamRunModel.scheduled_slot,
                MemoryDreamRunModel.status,
                MemoryDreamRunModel.model_calls,
            ).order_by(MemoryDreamRunModel.id)
        )
        return [(row.scheduled_slot, row.status, row.model_calls) for row in rows]


async def _poll(worker: Any, polls: int = 3) -> None:
    """Let the real worker loop poll a few times, then stop it."""
    seen = 0
    ticked = asyncio.Event()
    drain = worker._drain_active

    async def counted() -> None:
        nonlocal seen
        await drain()
        seen += 1
        if seen >= polls:
            ticked.set()

    worker._drain_active = counted
    await worker.start()
    try:
        await asyncio.wait_for(ticked.wait(), timeout=20)
    finally:
        await worker.close()
        worker._drain_active = drain


def _artifact(case: str, payload: Any) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{case}.json").write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


async def _remember(scene: EpisodeScene, text: str) -> int:
    replies, _ = await scene.tool_turn(
        "A",
        f"记一下，{text}",
        [
            (
                "save_memory",
                {
                    "content": text,
                    "target": {"person_id": scene.persons["A"]},
                    "user_requested": True,
                },
            )
        ],
    )
    assert replies[0].get("applied"), replies
    return int(replies[0]["fact_id"])


async def test_night_without_embedding_publishes_and_merges(scene):
    """N1, N3, N4, N5."""
    wanted = await _remember(scene, "评估表只看秋季入学的项目")
    older = await scene.fact("cat", "A", "用户家里养了一只三花猫，名字叫豆沙")
    repeated = await scene.fact("cat-again", "A", "用户家里养的猫叫豆沙")
    trip = await scene.fact("trip", "A", "下个月准备去青岛看海")
    other = await scene.fact("cat-b", "B", "用户家里养了一只三花猫，名字叫豆沙包")
    before = await scene.turn("A", "在吗")
    assert wanted not in before.fact_ids

    worker = scene.dream().worker
    await _poll(worker)
    runs = await _runs(scene)
    assert [run[:2] for run in runs] == [("2026-12-06:05", "completed")]

    after = await scene.turn("A", "还记得要看哪个学期吗")
    assert wanted in after.fact_ids
    status = {
        name: str((await scene.chat._memories.get_fact(fact_id)).status)
        for name, fact_id in (
            ("older", older),
            ("repeated", repeated),
            ("trip", trip),
            ("other", other),
        )
    }
    assert status["repeated"].endswith("superseded")
    assert all(status[name].endswith("active") for name in ("older", "trip", "other"))
    together = [batch for batch in scene.offered if len(batch) > 1]
    assert together == [["用户家里养了一只三花猫，名字叫豆沙", "用户家里养的猫叫豆沙"]]

    _shanghai(7, 5, 30)
    first_night = len(scene.offered)
    await _poll(worker)
    _shanghai(8, 5, 30)
    settled = len(scene.offered)
    await _poll(worker)
    assert len(scene.offered) == settled  # nothing changed, so nothing is asked again
    _artifact(
        "night",
        {
            "runs": await _runs(scene),
            "first_night_batches": sorted(scene.offered[:first_night]),
            "status": status,
        },
    )


async def test_enabled_without_a_key_runs_the_same_night(database, tmp_path, monkeypatch):
    """N2: ``.env.example`` ships the switch on and the key empty."""
    _shanghai(6, 5, 30)
    monkeypatch.setattr(worker_module, "datetime", _Clock)
    scene = await _build(
        database,
        tmp_path,
        memory_embedding_enabled=True,
        memory_embedding_base_url="https://embedding.invalid",
        memory_embedding_api_key="",
    )
    dream = scene.dream()
    embeddings = dream.service._embeddings
    await embeddings.start()
    try:
        assert embeddings.enabled and embeddings.provider is None
        assert embeddings.profile_id is None
        wanted = await _remember(scene, "评估表只看秋季入学的项目")
        await _poll(dream.worker)
        assert wanted in (await scene.turn("A", "还记得吗")).fact_ids
        _artifact("no-key", {"runs": await _runs(scene), "profile_id": embeddings.profile_id})
    finally:
        await embeddings.close()


async def test_connecting_embeddings_later_does_not_review_again(scene):
    """N6."""
    for name, text in (
        ("coffee", "喜欢喝冰美式"),
        ("coffee-again", "下午常喝冰美式"),
        ("laptop", "电脑是二手的"),
    ):
        await scene.fact(name, "A", text)
    await _poll(scene.dream().worker)
    reviewed = len(scene.offered)
    # Nothing resembles the laptop: it is reviewed without a request.
    assert scene.offered == [["下午常喝冰美式", "喜欢喝冰美式"]]
    _repository, _service, with_vectors = await _scheduled_dream(scene, _OrthogonalEmbedding())
    _shanghai(7, 5, 30)
    await _poll(with_vectors)
    assert len(scene.offered) == reviewed
    assert [run[:2] for run in await _runs(scene)] == [
        ("2026-12-06:05", "completed"),
        ("2026-12-07:05", "completed"),
    ]


async def test_a_missed_hour_runs_once_when_the_computer_wakes(scene):
    """N8, N9."""
    wanted = await _remember(scene, "评估表只看秋季入学的项目")
    worker = scene.dream().worker
    _shanghai(6, 9, 12)  # opened at 09:12; the machine slept through 05:00
    await _poll(worker)
    assert [run[0] for run in await _runs(scene)] == ["2026-12-06:05"]
    assert wanted in (await scene.turn("A", "早")).fact_ids
    _shanghai(6, 22, 0)
    await _poll(worker)
    _shanghai(7, 3, 0)  # before the next slot: the last one is already used
    await _poll(worker)
    assert [run[0] for run in await _runs(scene)] == ["2026-12-06:05"]
    _shanghai(7, 5, 0)
    await _poll(worker)
    slots = [run[0] for run in await _runs(scene)]
    assert slots == ["2026-12-06:05", "2026-12-07:05"]
    _artifact("missed-hour", {"slots": slots})


def test_text_grouping_handles_a_large_partition():
    """N10: 1,000 facts that all share several words, plus one real repetition."""
    texts = {
        index: f"第{index}次记录 项目代号{index:04d}x{index * 7919 % 100003} 进展正常"
        for index in range(1000)
    }
    texts[1000] = "用户家里养了一只三花猫，名字叫豆沙"
    texts[1001] = "用户家里养的猫叫豆沙"
    started = time.monotonic()
    neighbors = text_neighbors(texts)
    assert time.monotonic() - started < 10
    assert set(neighbors[1000]) == {1001} and set(neighbors[1001]) == {1000}
