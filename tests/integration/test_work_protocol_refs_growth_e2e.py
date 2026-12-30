"""A live Work's protocol refs follow its current journal, not every journal it ever had.

Issue #766. Contract (main-agent-runtime.md "Journal ... 按引用差额增删当前 Work 的 refs").
Failure cases, written before the change:

G1 A root Work that loops ``wait(300s)`` keeps a ref to every journal object it ever
   published: each wake's metadata (whose ``chain_links`` grows by one per wake) and
   each retired chain's items. Held bytes then grow roughly with the square of the
   wakes. They must grow at most linearly.
G2 After a save, the Work's refs differ from what its current journal holds: extra
   refs to objects no journal version reads any more (leak), or a missing ref to an
   object the current manifest names (it would be collected while still read).
G3 Releasing a retired object breaks the next activation: the following wake cannot
   load its journal (``work_journal_media_missing``/corrupt) or loses its continuity
   (``chain_links`` stops recording one ``business_resume`` per wake).
G4 Media blobs and receipts that other owners read lose their ref (effect media,
   input media): the diff releases only journal objects that the previous journal
   version held and the new one does not.
G5 A journal saved before ``held`` existed (every live Work at upgrade) or the offline
   cutover's archived journal is read with a different object set than the one its
   fields name, so the first diff releases an object it still reads.

Main, Work, WorkScheduler, the wait clock, protocol files and SQLite are real; only
model replies are scripted (no paid call). ``YUKI_766_WAKES`` (default 40) sets the
number of wakes; held and registered bytes are sampled at a quarter, half and all of
them and written to ``test-results/work-protocol-refs-growth.json``.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import chained
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider
from yuki.runtime.protocol_schema import objects, refs, usage
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import journal, work
from yuki.runtime.work_wait import WorkWaitRepository

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "work-protocol-refs-growth.json"
WAKES = int(os.environ.get("YUKI_766_WAKES", "40"))
REPORTED = (
    "wakes",
    "held_bytes",
    "held_objects",
    "registered_bytes",
    "registered_after_gc_bytes",
    "metadata_bytes",
)


def _wait(call_id: str, *, start: bool = False) -> ChatResponse:
    calls = [ToolCall(call_id, ToolFunction("wait", json.dumps({"for": [{"seconds": 300}]})))]
    if start:
        calls.insert(
            0,
            ToolCall(
                "accept",
                ToolFunction(
                    "manage_task", json.dumps({"action": "start", "goal": "Check every 5 min"})
                ),
            ),
        )
    return ChatResponse("", 0, tool_calls=tuple(calls))


def _write_artifact(samples: list[dict[str, Any]], seconds: float) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "test": "tests/integration/test_work_protocol_refs_growth_e2e.py",
                "issue": 766,
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "source_patch": subprocess.check_output(
                    ["git", "diff", "--stat", "HEAD", "--", "src"], cwd=ROOT, text=True
                ),
                "wakes": WAKES,
                "seconds": round(seconds, 1),
                "samples": [
                    {key: value for key, value in sample.items() if key in REPORTED}
                    for sample in samples
                ],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


async def _registered(database) -> int:
    async with database.read_session() as reader:
        return int(await reader.scalar(select(usage.c.byte_size).where(usage.c.id == 1)) or 0)


async def _sample(database, store, identity: str, wakes: int) -> dict[str, Any]:
    registered = await _registered(database)
    # Protocol GC as it runs once the 24 h grace has passed for released objects.
    while await store.cleanup(grace_seconds=0):
        pass
    async with database.read_session() as reader:
        held_bytes, held_objects = (
            await reader.execute(
                select(func.coalesce(func.sum(objects.c.byte_size), 0), func.count())
                .select_from(refs)
                .join(objects, objects.c.sha256 == refs.c.sha256)
                .where(refs.c.work_id == identity)
            )
        ).one()
        manifest = json.loads(
            await reader.scalar(select(journal.c.payload_json).where(journal.c.work_id == identity))
        )
        owned = set(await reader.scalars(select(refs.c.sha256).where(refs.c.work_id == identity)))
        metadata_bytes = await reader.scalar(
            select(objects.c.byte_size).where(objects.c.sha256 == manifest["metadata_ref"])
        )
    return {
        "wakes": wakes,
        "held_bytes": int(held_bytes),
        "held_objects": int(held_objects),
        "registered_bytes": registered,
        "registered_after_gc_bytes": await _registered(database),
        "metadata_bytes": int(metadata_bytes or 0),
        "manifest": manifest,
        "owned": owned,
    }


async def test_waiting_loop_holds_only_its_current_journal(database, tmp_path):
    turns = 0

    def respond(_request):
        nonlocal turns
        turns += 1
        return _wait(f"wait-{turns}", start=turns == 1)

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    repository = WorkRepository(database)
    scheduler = original_scheduler(repository, env, harness, chat)
    waits = WorkWaitRepository(repository)
    store = WorkJournal(repository).objects

    await harness.processor.handle(chained(env, "Check every 5 minutes.", "start"), MemorySender())
    async with database.read_session() as reader:
        identity = await reader.scalar(select(work.c.id))
    checkpoints = sorted({max(1, WAKES // 4), max(1, WAKES // 2), WAKES})
    samples: list[dict[str, Any]] = []
    started = time.monotonic()
    try:
        for wake in range(1, WAKES + 1):
            assert await waits.deliver_due(now=time.time() + 301 * wake) == 1, wake
            await scheduler.drain_once()
            if wake in checkpoints:
                samples.append(await _sample(database, store, identity, wake))
    finally:
        _write_artifact(samples, time.monotonic() - started)

    final = samples[-1]
    row = await repository.get(identity)
    assert row["state"] == "waiting_external" and row["model_requests"] == WAKES + 1
    # G3: every wake after a collection loaded its journal and recorded its business_resume.
    progress = (await store.hydrate(final["manifest"]))["metadata"]["progress"]
    resumes = [link for link in progress["chain_links"] if link["reason"] == "business_resume"]
    assert len(resumes) == WAKES
    # G5: the unindexed reader derives the same set from the original fields.
    legacy = {
        key: value
        for key, value in final["manifest"].items()
        if key not in {"held", "indirect_refs"}
    }
    held = await store.reads(final["manifest"])
    assert await store.reads(legacy) == held
    # G2/G4: refs are exactly the current journal's objects and media.
    assert final["owned"] == held | set(final["manifest"]["file_media"])
    # G1: linear or better; a quadratic series quadruples when the wakes double.
    half = next(sample for sample in samples if sample["wakes"] == checkpoints[-2])
    assert final["held_bytes"] * half["wakes"] <= 1.25 * half["held_bytes"] * WAKES, samples
