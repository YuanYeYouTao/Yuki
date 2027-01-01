"""#792. Paid protocol ownership and private source retirement.

Failure cases before changing the journal:
- A group request retaining another person's visible history, or a checkpoint
  covering that history, can still hydrate private text after confirmed erasure.
- Retiring a shared prefix also releases an independent Work's object, destroys
  unobserved execution evidence, or loses the original Work and wait.
- Unrelated, later group posts rewrite a valid original chain or free its objects.
- Removing the stale transcript fabricates another request, corrupts a journal,
  resets budgets or allows a second invocation when the wait wakes.
- An interrupted original response loses its pending call IDs, paused state,
  original chain, sequence or original dispatch/input facts.
"""

import json
import time
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update
from tests.integration.test_execution_continuity_e2e import _group
from tests.integration.test_group_forget_scope_e2e import MARKER, post
from tests.integration.test_model_invocation_request_kind_e2e import Wire
from tests.integration.test_work_note_read_check_e2e import (
    OTHER,
    SCRIPT_A,
    calls_per_label,
    facts,
    harness_for,
    write_note,
)
from tests.support.person_forget import delete_person
from tests.support.public_history import _publish_checkpoint
from tests.support.work_sources import message_source
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse
from yuki.persistence.people_repository import PeopleRepository
from yuki.runtime.protocol_schema import refs
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import journal, work
from yuki.runtime.work_wait import WorkWaitRepository


@pytest.fixture
def evidence(request):
    result = {}
    yield result
    folder = Path("test-results/group-forget-scope")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{request.node.name}.json").write_text(json.dumps(result, indent=2))


@pytest.mark.parametrize("order", ["visible", "summary", "later", "legacy"])
async def test_protocol_erasure(database, tmp_path, evidence, order):
    script = list(SCRIPT_A)

    def respond(_):
        return script.pop(0) if script else ChatResponse("NO_REPLY", 0)

    env, provider, harness, chat = await harness_for(database, tmp_path, respond)
    repo = WorkRepository(database)
    store = WorkJournal(repo).objects
    scope = env.context.conversation_id
    async with Wire(database, provider, "chat") as wire:
        chat.runtime.runner._models = wire.executor
        try:
            if order != "later":
                event = await post(database, env)
                if order == "summary":
                    await _publish_checkpoint(database, scope, event.id, MARKER)
            row = await write_note(harness, _group, env, database)
            if order == "later":
                await post(database, env)
            original = await facts(database, scope)
            key = row["id"]
            stmt = select(journal).where(journal.c.work_id == key)
            async with database.read_session() as reader:
                prior = (await reader.execute(stmt)).one()
            manifest = json.loads(prior.payload_json)
            values = await store.hydrate(manifest)
            digests = await store.reads(manifest)
            sensitive = {d for d in digests if MARKER.encode() in await store.get_bytes(d)}
            assert bool(sensitive) == (order != "later")
            other = next(d for d in manifest["transcript"]["items"] if d not in sensitive)
            async with database.immediate_session() as writer:
                if order == "legacy":
                    values["pending"] = [
                        {"id": "paid", "name": "send", "arguments": json.dumps({"text": MARKER})}
                    ]
                    values["metadata"]["progress"]["provider_pause_replay"] = True
                    values["metadata"]["progress"]["interrupted_dispatch"] = True
                    await writer.execute(
                        update(journal)
                        .where(journal.c.work_id == key)
                        .values(payload_json=json.dumps(values), phase="response")
                    )
                await writer.execute(
                    insert(work).values(
                        id="shared-owner",
                        conversation_id=scope,
                        generation=1,
                        source_key="shared-owner",
                        source_json=message_source(actor_person_id=env.person).encode(),
                        state="running",
                        goal="independent",
                        created=time.time(),
                        updated=time.time(),
                    )
                )
                await writer.execute(insert(refs).values(work_id="shared-owner", sha256=other))
            assert await delete_person(PeopleRepository(database), OTHER)
            async with database.read_session() as reader:
                saved = (await reader.execute(stmt)).one()
                retained = set(
                    await reader.scalars(select(refs.c.sha256).where(refs.c.work_id == key))
                )
                assert await reader.scalar(
                    select(refs.c.work_id).where(
                        refs.c.work_id == "shared-owner", refs.c.sha256 == other
                    )
                )
            recovered = await store.hydrate(json.loads(saved.payload_json))
            evidence.update(
                private_copy=MARKER in str(recovered),
                released=not retained.intersection(sensitive),
                same_request=saved.payload_json == prior.payload_json,
                same_chain=saved.chain_id == prior.chain_id,
            )
            assert not evidence["private_copy"] and evidence["same_chain"]
            assert evidence["same_request"] == (order == "later")
            if order == "legacy":
                assert saved.phase == "response"
                assert recovered["pending"][0]["id"] == "paid"
                assert recovered["metadata"]["sequence"] == values["metadata"]["sequence"]
                assert recovered["metadata"]["progress"]["provider_pause_replay"]
                assert recovered["metadata"]["progress"]["interrupted_dispatch"]
                return
            assert evidence["released"]
            await store.cleanup()
            assert await store.get_bytes(other)
            for digest in sensitive:
                with pytest.raises(FileNotFoundError):
                    await store.get_bytes(digest)
            boundary = len(wire.sent)
            assert await WorkWaitRepository(repo).deliver_due(now=time.time() + 600) == 1
            await original_scheduler(repo, env, harness, chat).drain_once()
            rows = await facts(database, scope)
            assert calls_per_label(original["effects"]) == calls_per_label(rows["effects"])
            assert wire.sent[boundary:] and all(
                MARKER not in str(x["request"].messages) for x in wire.sent[boundary:]
            )
        finally:
            await wire.writer.close()
