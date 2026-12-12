"""Compare the same web_search and read_result via fresh private and group Main turns.

Failure scenarios to check before interpreting the experiment:

* A non-send batch silently gains or loses an owner. Explicit start duplicates it.
  An unowned search loses its file or receives an unrelated Work effect.
  A bounded Memory excerpt is mistaken for a full receipt or the original.
* The model never receives the handle, its next activation cannot discover it, or
  get_tasks cannot identify the original execution and its web_search step.
* A new database engine and processor lose the bytes, accept the handle in the
  other conversation, or read_result itself reopens the old execution.
* A directory lookup leaks a protected step into another conversation.
* TTL always erases a recent Work's original, or never releases an unowned file.
* A completed execution accepts resume, a failed one loses its identity or
  cumulative usage on resume, or the scheduler repeats the external lookup.

Synthetic QQ private and mentioned group inputs from the same fixture Person.
Real processor, Main, Work, SQLite, file archive and authorization. Scripted model,
web provider and gateway. Search uses an 8192-character result budget to expose
the handle. Reopening restores the default budget so one page fits. The replay
supplies that handle even when it is absent from a new activation. The database
and processor reopen cleanly. No hard process crash is simulated. Only the
artifact expiry timestamp is aged. Resume of failed work precedes the TTL probe.
Only this archived tool and direct group mentions are covered. No model traffic,
real messages or production data. These observations are not product requirements.

From the repository root with the project environment active:
probe=docs/architecture/experiments/ownership-2026-12-12/evidence_e2e.py
PYTHONPATH=.:src python -B -m pytest -p tests.conftest -q "$probe"
Set WRITE_EVIDENCE=1 to regenerate evidence.json.
"""

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select, update
from tests import conftest
from tests.integration import test_execution_continuity_e2e as scene
from tests.support.runtime_execution import make_work_resumer
from tests.support.service_dependencies import social_service, workspace_service

from yuki.identity.routing import PresenceRouter
from yuki.persistence.database import Database
from yuki.persistence.models import MemoryToolReceiptModel, ToolArtifactModel
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import effects, journal, work
from yuki.tool_results.artifacts import ToolArtifactRepository
from yuki.tool_results.recorder import ToolReceiptRepository
from yuki.web.models import WebMode, WebSearchResponse, WebSearchSource

ARTIFACT = Path(__file__).with_name("evidence.json")
ORIGINAL = "fixture Ω " * 1000 + "SEARCH_TAIL"
CONTENT_PATH = ["sources", 0, "relevant_content"]


def model():
    replies = []
    provider = scene.ScriptedProvider(lambda _: replies.pop(0) if replies else "done")
    return provider, replies


async def invoke(harness, env, inbound, provider, replies, label, *calls):
    replies[:] = calls
    start = len(provider.entered)
    result = await harness.processor.handle(inbound(env, label, label), conftest.MemorySender())
    assert result.reason == "chat" and not replies, (result, replies)
    entered = provider.entered[start:]
    return scene._plain(entered[0]), scene._tool_results(entered[-1])


def reopen(db, env, directory, provider, web):
    settings = conftest.make_settings(
        db.url,
        runtime_work_enabled=True,
        enabled_groups_csv="20001",
        automation_enabled=True,
        web_mode=WebMode.TAVILY,
        context_compact_trigger_tokens=500000,
    )
    harness = conftest.build_harness(db, settings, provider, web_provider=web)
    chat = harness.processor._chat
    chat._tool_receipts = ToolReceiptRepository(db)
    chat._tool_artifacts = ToolArtifactRepository(
        db, directory / "originals", retention_seconds=600
    )
    router = PresenceRouter(db, env.registry)
    service = social_service(
        db,
        router,
        ScopedEventLedgerUnitOfWork(db),
        workspace=workspace_service(env.store, database=db),
    )
    service.runtime_config = chat._runtime_config
    chat._tools.social_service = service
    return harness, router


async def drain(db, harness, router):
    repo = WorkRepository(db)
    chat = harness.processor._chat
    resumer = make_work_resumer(
        repo,
        ledger=harness.ledger,
        scopes=chat._conversation_scopes,
        turns=chat._turn_coordinator,
        router=router,
        config=chat._runtime_config,
        generate_self=chat.generate_self_initiative,
        generate_wakeup=chat.generate_main_agent_wakeup,
        bindings=chat.runtime.bindings,
        concurrency=chat._concurrency,
        settings=harness.settings,
    )
    scheduler = WorkScheduler(repo, resumer.resume, chat_admission_enabled=True)
    await scheduler.drain_once()


async def original_turn(db, directory, web, inbound, explicit, fail):
    provider, replies = model()
    env, harness, chat, _ = await scene._private_scene(
        db,
        directory,
        provider,
        web_mode=WebMode.TAVILY,
        context_compact_trigger_tokens=500000,
        agent_tool_result_max_characters=8192,
    )
    chat._tool_artifacts = ToolArtifactRepository(
        db, directory / "originals", retention_seconds=600
    )
    chat._tools._web_provider = web
    chat._tool_receipts = ToolReceiptRepository(db)
    calls = []
    if explicit:
        calls.append(scene._call("manage_task", {"action": "start", "goal": "lookup"}, "start"))
    calls.append(scene._call("web_search", {"query": "fixture"}, "search"))
    if fail:
        calls.append(scene._call("manage_task", {"action": "fail", "text": "interrupted"}, "fail"))
    _, results = await invoke(harness, env, inbound, provider, replies, "lookup", *calls)
    search = results["search"]
    assert search["truncated"] and "SEARCH_TAIL" not in str(search)
    handle = search["artifact_handle"]
    rows = await scene._rows(db, work)
    assert len(rows) == int(explicit or inbound is scene._private)
    owner = rows[0] if rows else None
    if owner:
        assert owner["state"] == ("failed" if fail else "completed")
    receipts = await scene._rows(db, effects)
    async with db.read_session() as reader:
        excerpt = await reader.scalar(
            select(MemoryToolReceiptModel.result_excerpt).where(
                MemoryToolReceiptModel.tool_name == "web_search"
            )
        )
        artifact = await reader.get(ToolArtifactModel, handle)
        assert artifact.work_id == (owner["id"] if owner else None)
        access = json.loads(artifact.access_json)
        assert access["actor_person_id"] == env.person
        receipt = next((row for row in receipts if row["effect_key"] == artifact.effect_key), None)
    assert bool(receipt) == bool(owner)
    if owner:
        assert owner["id"] == receipt["work_id"] and owner["id"] == provider.ownership[-1]
    facts = {
        "works": len(rows),
        "host_admission": bool(
            owner and json.loads(owner["checkpoint_json"]).get("admission") == "host_execution"
        ),
        "state": owner["state"] if owner else None,
        "journal_phases": [row["phase"] for row in await scene._rows(db, journal)],
        "artifact_access_matches_person": access["actor_person_id"] == env.person,
        "artifact_work_effect": receipt["state"] if receipt else None,
        "receipt_has_handle": bool(receipt and handle in receipt["receipt_json"]),
        "memory_excerpt_present": bool(excerpt),
        "memory_excerpt_has_tail": "SEARCH_TAIL" in (excerpt or ""),
        "memory_excerpt_has_handle": handle in (excerpt or ""),
    }
    return env, owner, handle, facts


async def resumed_turn(db, harness, router, env, inbound, provider, replies, owner, handle):
    _, results = await invoke(
        harness,
        env,
        inbound,
        provider,
        replies,
        "continue fixture",
        scene._call("manage_task", {"action": "resume", "id": owner["id"]}, "resume"),
    )
    repo = WorkRepository(db)
    queued = await repo.get(owner["id"])
    if owner["state"] == "completed":
        assert queued["state"] == "completed"
        return {"refused": results["resume"]["error"]}
    assert queued["state"] == "queued"
    start = len(provider.entered)
    await drain(db, harness, router)
    final = await repo.get(owner["id"])
    assert final["state"] == "completed"
    assert final["model_requests"] > owner["model_requests"]
    assert provider.ownership[start] == owner["id"]
    return {
        "state_after_resume_call": queued["state"],
        "state_after_scheduler": final["state"],
        "original_owner_at_next_request": provider.ownership[start] == owner["id"],
        "original_handle_at_next_request": handle in scene._plain(provider.entered[start]),
        "model_requests": [owner["model_requests"], final["model_requests"]],
    }


async def discovery(harness, env, inbound, other, provider, replies, owner, handle):
    first_input, results = await invoke(
        harness,
        env,
        inbound,
        provider,
        replies,
        "lookup history",
        scene._call("get_tasks", {"status": "all"}, "list"),
    )
    tasks = results["list"]["tasks"]
    assert len(tasks) == int(bool(owner))
    facts = {
        "first_fresh_input_has_handle": handle in first_input,
        "first_fresh_input_has_work": bool(owner and owner["id"] in first_input),
        "get_tasks_all_count": len(tasks),
    }
    if tasks:
        task_id = tasks[0]["id"]
        assert task_id == owner["id"]
        for where, label in ((inbound, "same_history"), (other, "other_history")):
            _, results = await invoke(
                harness,
                env,
                where,
                provider,
                replies,
                label,
                scene._call("get_tasks", {"id": task_id}, label),
            )
            details = results[label]
            search = [step for step in details.get("steps", []) if step["tool"] == "web_search"]
            assert details["id"] == task_id and bool(search) == (where is inbound)
            assert (handle in str(details)) == (where is inbound)
            facts[label] = {
                "get_tasks_has_id": details["id"] == task_id,
                "get_tasks_has_search": bool(search),
                "get_tasks_has_handle": handle in str(details),
            }
    return facts


async def inspect_reopened(db, directory, env, web, inbound, owner, handle):
    provider, replies = model()
    harness, router = reopen(db, env, directory, provider, web)
    other = scene._group if inbound is scene._private else scene._private
    facts = await discovery(harness, env, inbound, other, provider, replies, owner, handle)
    assert len(await scene._rows(db, work)) == int(bool(owner))
    if owner:
        facts["resume"] = await resumed_turn(
            db, harness, router, env, inbound, provider, replies, owner, handle
        )

    async def read(where, label):
        _, results = await invoke(
            harness,
            env,
            where,
            provider,
            replies,
            label,
            scene._call(
                "read_result", {"handle": handle, "path": CONTENT_PATH, "limit": 40000}, label
            ),
        )
        return results[label]

    page = await read(inbound, "same")
    assert page.get("value") == ORIGINAL, str(page)[:300]
    facts["read_result_sha256"] = hashlib.sha256(page["value"].encode()).hexdigest()
    facts["read_result_new_work"] = len(await scene._rows(db, work)) - int(bool(owner))
    if owner:
        assert provider.ownership[-1] != owner["id"]
    denied = await read(other, "other")
    assert "value" not in denied and "error" in denied, denied
    facts["other_conversation"] = denied["error"]
    async with db.immediate_session() as writer:
        await writer.execute(
            update(ToolArtifactModel)
            .where(ToolArtifactModel.handle_id == handle)
            .values(expires_at=datetime(2000, 1, 1, tzinfo=UTC))
        )
    expired = await read(inbound, "aged")
    facts["after_ttl"] = expired.get("error", "readable")
    assert (expired.get("value") == ORIGINAL) == bool(owner), str(expired)[:200]
    return facts


async def scenario(directory, template, inbound, explicit, fail):
    directory.mkdir()
    path = directory / "test.db"
    shutil.copyfile(template, path)
    url = f"sqlite+aiosqlite:///{path}"
    source = WebSearchSource(
        "source", "fixture", "https://example.com/test", "example.com", "", ORIGINAL
    )
    web = SimpleNamespace(
        search=AsyncMock(return_value=WebSearchResponse("fixture", (source,), None, 0))
    )
    db = Database(url)
    try:
        env, owner, handle, initial = await original_turn(
            db, directory, web, inbound, explicit, fail
        )
    finally:
        await db.close()
    reopened = Database(url)
    try:
        after = await inspect_reopened(reopened, directory, env, web, inbound, owner, handle)
        assert web.search.await_count == 1
        return {"initial": initial, "reopened": after, "web_calls": web.search.await_count}
    finally:
        await reopened.close()


async def test_result_ownership(tmp_path, _database_template):
    facts = {}
    for label, inbound in (("private", scene._private), ("group", scene._group)):
        for explicit in (False, True):
            for fail in (False, True):
                if fail and not explicit and label == "group":
                    continue
                key = (
                    f"{label}/{'explicit' if explicit else 'ordinary'}/{'fail' if fail else 'done'}"
                )
                facts[key] = await scenario(
                    tmp_path / key.replace("/", "-"), _database_template, inbound, explicit, fail
                )
    evidence = {
        "fixture_content_sha256": hashlib.sha256(ORIGINAL.encode()).hexdigest(),
        "cases": facts,
    }
    rendered = json.dumps(evidence, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if os.environ.get("WRITE_EVIDENCE") == "1":
        ARTIFACT.write_text(rendered, encoding="utf-8")
    assert ARTIFACT.read_text(encoding="utf-8") == rendered
