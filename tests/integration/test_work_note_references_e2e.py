"""A note is saved with the references its writer gave; only an artifact is looked up (#931).

Failure list, written before the change:

N1  A Work admitted from a plain message has no goal; a note citing ``goal`` is refused.
N2  A reference with an unknown prefix, a number that belongs to nothing, or free text
    refuses the whole note, or is rewritten, or is missing on the next wake.
N3  A readable artifact the note cites is no longer kept past its own expiry.
N4  Citing an artifact of another reader refuses the note, keeps that artifact, or makes
    it readable.
N5  A note saved in one response with ``wait``: either of the two does not take effect.
N6  Over-fix: a note under another reader identity, or for a closed generation, is saved.
N7  An expired artifact refuses the note at the write.
N8  Replacing the note keeps the artifact only the previous one cited.

N1, N2 and N5 use real ingress, the production executor and scheduler over a scripted
model. The others use the real control, repository and artifact store. No paid calls.
Artifact: test-results/work-note-references/cases.json.
"""

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender
from tests.integration.test_execution_continuity_e2e import _group, _private
from tests.integration.test_model_invocation_request_kind_e2e import Wire, tool
from tests.integration.test_work_note_read_check_e2e import batch, blocks, harness_for
from tests.support.canonical_identity import ensure_person
from tests.unit.test_work_owner_recovery import original_scheduler
from tests.unit.test_work_settlement_writer import _running_work

from yuki.conversation.hydrate import bump_canonical_generation
from yuki.domain.messages import ChatResponse
from yuki.persistence.models import ToolArtifactModel
from yuki.runtime.work_context_note import validate_note
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits
from yuki.tool_results.access import access_from_source
from yuki.tool_results.artifacts import ToolArtifactRepository
from yuki.tool_results.schema import artifact_refs

ODD = ["tool:1c05933f-74bc-504d-81b8-b06d780a2efd", "input:999999", "event:999999", "对方原话"]
EVIDENCE = {}


@pytest.fixture(scope="module", autouse=True)
def evidence():
    yield
    path = Path(__file__).resolve().parents[2] / "test-results/work-note-references/cases.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(EVIDENCE, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _note(*refs, text="接着核对"):
    return {"action": "update", "note": {"next_steps": [{"text": text, "refs": list(refs)}]}}


@pytest.mark.parametrize("scope", ["private", "group"])
@pytest.mark.parametrize("refs", [["goal"], ODD], ids=["goal", "unknown"])
async def test_note_survives_any_reference_and_returns_on_the_wake(database, tmp_path, scope, refs):
    """N1, N2, N5."""
    script = [
        tool("set_short_note", {"slot": 1, "text": "temporary"}, "admit"),
        batch(
            tool("manage_task", _note(*refs), "note"),
            tool("wait", {"for": [{"seconds": 300}]}, "wait"),
        ),
    ]
    if scope == "group":  # Only a private turn is admitted by its first tool batch.
        script[0] = tool("manage_task", {"action": "start", "goal": "A"}, "admit")
    env, provider, harness, chat = await harness_for(
        database, tmp_path, lambda _: script.pop(0) if script else ChatResponse("NO_REPLY", 0)
    )
    repo = WorkRepository(database)
    incoming = _private if scope == "private" else _group
    async with Wire(database, provider, "chat") as wire:
        chat.runtime.runner._models = wire.executor
        try:
            await harness.processor.handle(incoming(env, "查一下", "event-A"), MemorySender())
            async with database.read_session() as reader:
                (row,) = [dict(r) for r in (await reader.execute(select(work))).mappings()]
                wait = (await reader.execute(select(waits.c.status))).scalars().all()
            saved = json.loads(row["checkpoint_json"]).get("context_note")
            await WorkWaitRepository(repo).deliver_due(now=time.time() + 600)
            await original_scheduler(repo, env, harness, chat).drain_once()
        finally:
            await wire.writer.close()
    shown = [b["context_note"] for b in blocks(wire.sent[-1], "work_judgment")]
    EVIDENCE[f"{scope} note citing {'goal' if refs == ['goal'] else 'unknown references'}"] = {
        "goal_empty": row["goal"] == "",
        "saved_refs": saved and saved["payload"]["next_steps"][0]["refs"],
        "waits": wait,
        "shown_on_wake": shown and shown[0] and shown[0]["next_steps"][0]["refs"],
    }
    assert (row["goal"] == "") is (scope == "private")
    assert wait == ["active"]
    assert saved["payload"]["next_steps"] == _note(*refs)["note"]["next_steps"]
    assert shown[0]["next_steps"] == saved["payload"]["next_steps"]


async def _scene(database, tmp_path):
    repository, lease, control = await _running_work(database, tmp_path)
    access = access_from_source(lease.conversation_id, lease.generation, control.source)
    control.bind_context_access(access)
    store = ToolArtifactRepository(database, tmp_path / "originals", retention_seconds=60)

    async def write(content, reader=access):
        return await store.write_artifact(
            provider_id="fixture",
            tool_name="read",
            content=content,
            media_type="text/plain",
            access=reader,
        )

    async def save(key, *refs):
        return json.loads(await control.execute("manage_task", _note(*refs, text=key), key))

    async def state():
        async with database.read_session() as reader:
            kept = set(await reader.scalars(select(artifact_refs.c.handle_id)))
        row = await repository.get(control.current["id"])
        note = json.loads(row["checkpoint_json"]).get("context_note")
        return kept, note and note["payload"]["next_steps"][0]

    return control, access, store, write, save, state


async def _expire(database):
    async with database.immediate_session() as writer:
        await writer.execute(
            update(ToolArtifactModel).values(expires_at=datetime.now(UTC) - timedelta(days=1))
        )


async def test_note_keeps_only_the_artifacts_its_reader_may_read(database, tmp_path):
    """N3, N4, N7, N8."""
    _control, access, store, write, save, state = await _scene(database, tmp_path)
    mine, other = await write("mine"), await write("other", replace(access, read_scope="other"))
    cited = [f"artifact:{mine}", f"artifact:{other}", "artifact:missing"]

    first = await save("first", *cited)
    kept, step = await state()
    await _expire(database)
    removed = await store.cleanup()
    readable = await store.read(mine, access=access)
    denied = await store.read(other, access=access)
    assert "error" not in first and step == {"text": "first", "refs": cited}
    assert kept == {mine}
    assert removed == 1 and readable["content"] == "mine"
    assert denied is None or denied["error_code"] == "artifact_not_authorized"

    late = await write("late")
    await _expire(database)
    second = await save("second", f"artifact:{late}")
    kept_after, step = await state()
    assert "error" not in second and step["text"] == "second"
    assert kept_after == set()
    EVIDENCE["artifact references"] = {
        "kept": len(kept),
        "other_reader_denied": denied is None or denied["error_code"],
        "kept_after_replacement_with_an_expired_one": len(kept_after),
        "files_removed_while_cited": removed,
    }


async def test_note_still_belongs_to_its_reader_and_generation(database, tmp_path):
    """N6."""
    control, access, _store, _write, save, state = await _scene(database, tmp_path)
    async with database.immediate_session() as writer:
        stranger = await ensure_person(writer, "30001")
    control.bind_context_access(replace(access, actor_person_id=stranger))
    foreign = await save("foreign", "goal")
    control.bind_context_access(access)
    async with database.immediate_session() as writer:
        await bump_canonical_generation(writer, access.conversation_id, event_id=1, force=True)
    with pytest.raises(ValueError) as closed:
        await validate_note(control, _note("goal")["note"])
    EVIDENCE["still refused"] = {
        "another reader": foreign["error"],
        "closed generation": str(closed.value),
    }
    assert foreign["error"] == "work_context_note_actor_mismatch"
    assert str(closed.value) == "work_context_note_source_changed"
    assert (await state())[1] is None
