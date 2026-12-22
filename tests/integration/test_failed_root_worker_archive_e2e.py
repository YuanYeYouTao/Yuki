"""E2E: the seven-day worker archive keeps a failed root's recovery material (#771).

A failed root Work can still resume until its owner gives the recovery up (failed ->
cancelled through ``manage_work``). The archive used to treat every terminal root as
closed: a failed root that had started a worker lost its journal, effects, inputs, media
refs and protocol refs seven days after failing, and ``manage_work`` resume answered
``state_mismatch``, while the same failed root without a worker kept everything.

Real SQLite, the real ``WorkSession`` journal save, the real ``recover_failure`` exit,
``SubagentRepository`` start/finish/``maintain()`` and ``manage_work``; no model provider.
Facts go to ``test-results/failed-root-worker-archive-e2e.json`` with stable labels
instead of IDs or times, so two runs write the same bytes.

Failure cases written before the fix:

A1 a failed root with a failed worker, both older than seven days, loses its journal,
   effects, inputs, media refs or protocol refs to ``maintain()``;
A2 that root then cannot resume: ``manage_work`` resume answers ``state_mismatch``
   instead of queueing the same Work with its original journal and failure record;
A3 its worker is archived (``archived_at`` set, its own journal, effects or protocol refs
   gone) while the root can still resume and resume it;
A4 a failed root with a worker and a failed root without one end differently;
A5 a completed or a cancelled root no longer archives its tree after seven days (the
   journal, effects, inputs and media refs of root and worker stay, the worker stays
   unarchived);
A6 a failed root abandoned through ``manage_work`` cancel archives before seven days have
   passed since the abandonment, or never archives after them;
A7 a failed worker under a completed root is kept instead of archived;
A8 retained failed trees take the maintenance writer, or fill the 16-row archive page so
   an expired completed tree behind them is never archived.
"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update
from tests.support.social_identity_cases import social_env
from tests.support.subagents_helpers import read_results
from tests.support.work_sources import message_source

from yuki.domain.messages import ChatImage, ChatMessage
from yuki.llm.base import LLMInvalidRequestError
from yuki.runtime.protocol_schema import refs
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_schema import children, media, media_refs
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_management import WorkManagementError, manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, journal, work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_source import parse_work_source
from yuki.services.turn_transcript import TurnTranscript

ARTIFACT = (
    Path(__file__).resolve().parents[2] / "test-results" / "failed-root-worker-archive-e2e.json"
)
RESULTS: dict[str, Any] = {}
EXPIRED = 8 * 86400
OWNED = {
    "journal": journal,
    "effects": effects,
    "inputs": inputs,
    "media_refs": media_refs,
    "protocol_refs": refs,
}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    scenarios = json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_failed_root_worker_archive_e2e.py",
                "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "scenarios": RESULTS,
                "results_sha256": hashlib.sha256(scenarios.encode()).hexdigest(),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


async def _material(control: WorkControl, label: str) -> None:
    """A paid response journal with a protocol image, a tool receipt and input media."""
    repo, identity = control.repository, control.current["id"]
    session = WorkSession(control, "original")
    await session.restore(
        TurnTranscript(
            (
                ChatMessage("system", "fixed contract"),
                ChatMessage(
                    "user",
                    f"{label} original task",
                    images=(ChatImage("data:image/png;base64," + label.encode().hex()),),
                ),
            )
        )
    )
    await repo.checkpoint(control.lease, identity, None, models=2, tools=1)
    control.current = await repo.get(identity)
    key = session.call_key(f"{label}-call")
    await repo.prepare_effect(control.lease, identity, key, "tool")
    await repo.record_effect(key, "accepted", {"result": f"{label} tool result"})
    await session.save("paired")
    # Input media is published by the input preparation writer; one owned row stands for it.
    digest = hashlib.sha256(label.encode()).hexdigest()
    async with control.repository.database.immediate_session() as writer:
        await writer.execute(insert(media).values(sha256=digest, content=label.encode()))
        await writer.execute(insert(media_refs).values(work_id=identity, sha256=digest))


async def _tree(env, database, label: str, *, worker: bool = True) -> dict[str, Any]:
    """A private user's root Work that started one worker; the worker failed."""
    repo = WorkRepository(database)
    workers = SubagentRepository(repo)
    lease = await repo.acquire(env.context.conversation_id, 1)
    source = message_source(trigger_event_id=1)
    root = await repo.accept(lease, source_key=f"{label}-root", source=source, goal=label)

    async def validate():
        assert await repo.valid(lease)

    control = WorkControl(
        repo,
        lease,
        root["source_key"],
        source,
        validate,
        current=root,
        deployment=WorkDeployment(subagents_enabled=True),
    )
    await _material(control, f"{label}-root")
    child = None
    if worker:
        child = await workers.start(
            lease, root["id"], f"{label}-spawn", {"goal": label}, admission_enabled=True
        )
        child_lease = await workers.acquire(child)
        current = await repo.get(child)

        async def validate_child():
            assert await repo.valid(child_lease)

        child_control = WorkControl(
            repo,
            child_lease,
            current["source_key"],
            parse_work_source(current["source_json"]),
            validate_child,
            current=current,
            deployment=WorkDeployment(subagents_enabled=True),
        )
        await _material(child_control, f"{label}-worker")
        await child_control.recover_failure(LLMInvalidRequestError("worker request rejected"))
        # The failure retired the worker's lease; the next maintenance tick delivers
        # its result to the root's mailbox, as the scheduler does.
        await workers.maintain(None)
        assert (await repo.get(child))["state"] == "failed"
    return {
        "repo": repo,
        "workers": workers,
        "lease": lease,
        "control": control,
        "root": root["id"],
        "worker": child,
    }


async def _end_root(database, tree: dict[str, Any], how: str) -> None:
    repo, lease, identity = tree["repo"], tree["lease"], tree["root"]
    if how in {"failed", "abandoned"}:
        await tree["control"].recover_failure(LLMInvalidRequestError("provider rejected"))
        assert (await repo.get(identity))["state"] == "failed"
    if how == "completed":
        await read_results(repo, lease, identity)
        await repo.accept_control(lease, identity, {"action": "complete", "call_key": "done"})
        current = await repo.get(identity)
        await repo.transition(lease, identity, current["revision"], "completed")
    if how in {"cancelled", "abandoned"}:
        revision = (await repo.get(identity))["revision"]
        async with database.immediate_session() as writer:
            await manage_work(writer, identity, revision, "cancel")
    await repo.release(lease)


async def _age(database, *identities: str) -> None:
    async with database.immediate_session() as writer:
        await writer.execute(
            update(work).where(work.c.id.in_(identities)).values(updated=time.time() - EXPIRED)
        )


async def _owned(database, identity: str) -> dict[str, int]:
    async with database.read_session() as reader:
        return {
            name: int(
                await reader.scalar(
                    select(func.count()).select_from(table).where(table.c.work_id == identity)
                )
            )
            for name, table in OWNED.items()
        }


async def _archived(database, identity: str) -> bool:
    async with database.read_session() as reader:
        return (
            await reader.scalar(
                select(children.c.archived_at).where(children.c.work_id == identity)
            )
        ) is not None


async def _resume(database, identity: str) -> Any:
    async with database.read_session() as reader:
        revision = await reader.scalar(select(work.c.revision).where(work.c.id == identity))
    try:
        async with database.immediate_session() as writer:
            next_revision, state = await manage_work(writer, identity, revision, "resume")
    except WorkManagementError as exc:
        return exc.code
    assert next_revision == revision + 1
    return state


async def test_failed_root_with_a_worker_keeps_its_recovery_material_and_resumes(
    database, tmp_path
):
    env = await social_env(database, tmp_path)
    with_worker = await _tree(env, database, "with-worker")
    await _end_root(database, with_worker, "failed")
    alone = await _tree(env, database, "alone", worker=False)
    await _end_root(database, alone, "failed")
    await _age(database, with_worker["root"], with_worker["worker"], alone["root"])
    before = {
        "root": await _owned(database, with_worker["root"]),
        "worker": await _owned(database, with_worker["worker"]),
        "alone": await _owned(database, alone["root"]),
    }
    # The root with a worker also holds the worker's result notice in its mailbox.
    assert all(before["root"].values()) and before["alone"] == {**before["root"], "inputs": 0}
    assert before["worker"]["journal"] and before["worker"]["protocol_refs"]

    await with_worker["workers"].maintain(None)

    after = {
        "root": await _owned(database, with_worker["root"]),
        "worker": await _owned(database, with_worker["worker"]),
        "alone": await _owned(database, alone["root"]),
    }
    worker_archived = await _archived(database, with_worker["worker"])
    outcome = {
        "with_worker": await _resume(database, with_worker["root"]),
        "alone": await _resume(database, alone["root"]),
    }
    RESULTS["A1_A4_failed_root"] = {
        "root_owned_before": before["root"],
        "root_owned_after": after["root"],
        "worker_owned_after": after["worker"],
        "worker_archived": worker_archived,
        "alone_owned_after": after["alone"],
        "resume": outcome,
    }
    assert after == before  # A1, A3, A4
    assert not worker_archived  # A3
    assert outcome == {"with_worker": "queued", "alone": "queued"}  # A2, A4


@pytest.mark.parametrize("how", ["completed", "cancelled", "abandoned"])
async def test_closed_root_still_archives_its_tree_after_seven_days(database, tmp_path, how):
    env = await social_env(database, tmp_path)
    tree = await _tree(env, database, how)
    await _end_root(database, tree, how)
    root, worker = tree["root"], tree["worker"]
    # The worker failed long ago; the root closed just now.
    await _age(database, worker)
    await tree["workers"].maintain(None)
    recent = {
        "root": await _owned(database, root),
        "worker_archived": await _archived(database, worker),
    }
    assert recent["root"]["journal"] == 1 and not recent["worker_archived"]  # A6

    await _age(database, root)
    await tree["workers"].maintain(None)
    expired = {
        "root": await _owned(database, root),
        "worker": await _owned(database, worker),
        "worker_archived": await _archived(database, worker),
    }
    async with database.read_session() as reader:
        states = dict(
            (
                await reader.execute(
                    select(work.c.id, work.c.state).where(work.c.id.in_((root, worker)))
                )
            ).all()
        )
    RESULTS[f"A5_A7_{how}_root"] = {
        "recent_root_owned": recent["root"],
        "recent_worker_archived": recent["worker_archived"],
        "expired_root_owned": expired["root"],
        "expired_worker_owned": expired["worker"],
        "expired_worker_archived": expired["worker_archived"],
        "states": {"root": states[root], "worker": states[worker]},
    }
    # A5, A6, A7: the closed tree releases every owned row; the failed worker is archived.
    assert expired["worker_archived"]
    assert set(expired["root"].values()) == {0} and set(expired["worker"].values()) == {0}
    assert states[worker] == "failed"
    assert states[root] == ("completed" if how == "completed" else "cancelled")


async def test_retained_failed_trees_neither_take_the_writer_nor_block_a_closed_tree(
    database, tmp_path, monkeypatch
):
    env = await social_env(database, tmp_path)
    failed = []
    for index in range(17):
        tree = await _tree(env, database, f"page-{index:02}")
        await _end_root(database, tree, "failed")
        failed.append(tree)
    closed = await _tree(env, database, "page-closed")
    await _end_root(database, closed, "completed")
    await _age(
        database, *(item for tree in (*failed, closed) for item in (tree["root"], tree["worker"]))
    )

    await closed["workers"].maintain(None)
    closed_archived = await _archived(database, closed["worker"])
    retained = [
        not await _archived(database, tree["worker"])
        and (await _owned(database, tree["root"]))["journal"] == 1
        for tree in failed
    ]

    original_writer = database.immediate_session
    taken: list[str] = []

    @asynccontextmanager
    async def recorded_writer():
        taken.append("writer")
        async with original_writer() as writer:
            yield writer

    monkeypatch.setattr(database, "immediate_session", recorded_writer)
    await closed["workers"].maintain(None)
    RESULTS["A8_page_and_writer"] = {
        "failed_trees": len(failed),
        "failed_trees_retained": sum(retained),
        "closed_tree_archived": closed_archived,
        "writers_for_retained_trees": len(taken),
    }
    assert closed_archived and all(retained)
    assert taken == []
