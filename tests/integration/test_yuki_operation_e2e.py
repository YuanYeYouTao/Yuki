"""M20. Failure cases before wiring the command:
- A reader or another person can cancel or retry a run.
- A retry creates another Dream run or resubmits successful clusters.
- A cancel discards completed effects or can be repeated as a new change.
- A control receipt without executable input is replayed as if it were a job.
- A stale attempt claims success after the domain declined the transition.
- Undo of retry or cancel leaves the wrong live state or restarts completed work.
Reproduce with pytest -q tests/integration/test_yuki_operation_e2e.py.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.memory.dream.db_models import MemoryDreamClusterModel, MemoryDreamRunModel
from yuki.memory.dream.models import DreamPlanStatistics, DreamRunMode
from yuki.memory.dream.repository import DreamRepository


async def test_operation_tracks_real_dream_run(database, tmp_path):
    repo = DreamRepository(database)
    async with ManageScene(database, tmp_path) as scene:
        run = await repo.create_run(
            mode=DreamRunMode.FULL,
            statistics=DreamPlanStatistics(
                eligible_facts=2,
                ready_facts=2,
                missing_embeddings=0,
                ambiguous_bot_facts=0,
                partitions=1,
                candidate_clusters=2,
                isolated_facts=0,
                estimated_model_calls=2,
            ),
            clusters=(),
            snapshot_max_fact_id=0,
            actor_user_id=None,
            scheduled_slot=None,
        )
        now = datetime.now(UTC)
        async with database.immediate_session() as session:
            row = await session.scalar(
                select(MemoryDreamRunModel).where(MemoryDreamRunModel.public_id == run.public_id)
            )
            row.status = "partial_failed"
            for status in ("completed", "failed"):
                session.add(
                    MemoryDreamClusterModel(
                        run_id=row.id,
                        cluster_key=status,
                        partition_key="example",
                        kind="fact",
                        status=status,
                        bot_user_id="test",
                        fact_ids_json="[]",
                        fingerprint=status,
                        created_at=now,
                        updated_at=now,
                    )
                )
        key = f"dream:{run.public_id}"
        assert "failed" in await scene.admin(f"operation show {key}")
        assert "管理员" in await scene.admin(f"operation retry {key}", user=MEMBER)
        assert (await repo.get_run(run.public_id)).status.value == "partial_failed"
        await scene.say("继续失败的整理", [f"operation retry {key}"])
        assert (await repo.get_run(run.public_id)).status.value == "running"
        assert "管理员" in await scene.admin(f"operation cancel {key}", user=MEMBER)
        retry = (await scene.admin("changes operation")).split()[0]
        assert "cancelled" in await scene.admin(f"undo {retry}")
        assert (await repo.get_run(run.public_id)).status.value == "cancelled"
        cancel = (await scene.admin("changes operation")).split()[0]
        assert cancel != retry
        await scene.admin(f"undo {cancel}")
        assert (await repo.get_run(run.public_id)).status.value == "running"
        assert "cancelled" in await scene.admin(f"operation cancel {key}")
        assert "不能取消" in await scene.admin(f"operation cancel {key}")
        assert len(await repo.list_runs()) == 1
        states = sorted(c.status for c in await scene.rows(MemoryDreamClusterModel))
        assert states == ["completed", "pending"]
        assert "回执" in await scene.admin(f"operation retry {run.public_id}")
        evidence = {"runs": 1, "cluster_states": states, "state": "cancelled"}
        _save({**evidence, "undo": ["cancelled", "running"]})


def _save(evidence):
    path = Path("test-results/yuki-operation.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, indent=2))
