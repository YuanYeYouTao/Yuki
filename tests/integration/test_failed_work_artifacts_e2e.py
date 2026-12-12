"""Recoverable original tool results on the seven-day worker archive boundary.

Failure cases, before changing artifact retention:
A. An expired unreferenced control survives, or expired originals and work-note
   references disappear before a failed root resumes. Check with/without a worker.
B. Failed child and its note escape the recovery scope of a failed ancestor.
C. Cleanup keeps a failed child forever after the root ended or recovery was
   abandoned, or releases it before the ordinary seven-day grace period ends.
D. A generation change makes a failed root permanently unusable, yet archived
   files remain pinned. New retention must not override source checks.

The #771 fixture supplies the real SQLite Work tree, paid journal, failure
recovery, cancellation and archive writers. We publish originals through the
artifact store and work-note references through its normal add_refs transaction.
Only timestamps are aged. Each case reports stable file counts, reads and bytes.
"""

import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update
from tests.integration.test_failed_root_worker_archive_e2e import (
    _age,
    _archived,
    _end_root,
    _resume,
    _tree,
)
from tests.support.social_identity_cases import social_env

from yuki.conversation.hydrate import bump_canonical_generation
from yuki.persistence.models import ToolArtifactModel
from yuki.tool_results.access import ArtifactAccess
from yuki.tool_results.artifacts import ToolArtifactRepository


@pytest.fixture
def evidence(tmp_path, request):
    directory = Path(os.environ.get("YUKI_ARTIFACT_RECOVERY_DIR", tmp_path))
    directory.mkdir(parents=True, exist_ok=True)
    record = {}
    yield record
    (directory / f"{request.node.name}.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


async def originals(database, tmp_path, how, worker=True):
    env = await social_env(database, tmp_path)
    tree = await _tree(env, database, "retention", worker=worker)
    access = ArtifactAccess(env.context.conversation_id, 1, env.person)
    store = ToolArtifactRepository(database, tmp_path / "originals", retention_seconds=60)

    async def write(label, work_id=None):
        return await store.write_artifact(
            provider_id="fixture",
            tool_name="read",
            content=label,
            media_type="text/plain",
            work_id=work_id,
            access=access,
        )

    await write("orphan")
    handles = {}
    for label in ("root", "worker") if worker else ("root",):
        handles[label] = await write(label, tree[label])
        note = await write(label + "-reference")
        handles[label + "-reference"] = note
        async with database.immediate_session() as writer:
            await store.add_refs(writer, "work_note", tree[label], (note,))
    await _end_root(database, tree, how)
    async with database.immediate_session() as writer:
        await writer.execute(
            update(ToolArtifactModel).values(expires_at=datetime.now(UTC) - timedelta(days=1))
        )
    return store, tree, handles, access


async def count_files(database, tmp_path):
    async with database.read_session() as reader:
        sizes = list(await reader.scalars(select(ToolArtifactModel.byte_size)))
    files = list((tmp_path / "originals").glob("*.json"))
    assert len(files) == len(sizes)
    assert sum(sizes) == sum(path.stat().st_size for path in files)
    return {"files": len(files), "bytes": sum(sizes)}


@pytest.mark.parametrize("worker", [False, True])
async def test_resumable_failed_root_keeps_each_original(database, tmp_path, worker, evidence):
    store, tree, handles, access = await originals(database, tmp_path, "failed", worker)
    await _age(database, tree["root"], tree["worker"])
    await tree["workers"].maintain(None)
    evidence["removed"] = await store.cleanup()
    evidence["retained"] = await count_files(database, tmp_path)
    evidence["resume"] = await _resume(database, tree["root"])
    readable = []
    for label, handle in handles.items():
        page = await store.read(handle, access=access)
        if page and page.get("content") == label:
            readable.append(label)
    evidence["readable"] = readable
    assert evidence["removed"] == 1
    assert evidence["resume"] == "queued"
    assert readable == list(handles)
    other = replace(access, read_scope="another-scope")
    denied = await store.read(handles["root"], access=other)
    assert denied["error_code"] == "artifact_not_authorized"


@pytest.mark.parametrize("how", ["abandoned", "completed", "cancelled"])
async def test_closed_root_releases_even_failed_child(database, tmp_path, how, evidence):
    store, tree, handles, _ = await originals(database, tmp_path, how)
    await _age(database, tree["worker"])
    await tree["workers"].maintain(None)
    evidence["recent_removed"] = await store.cleanup()
    await _age(database, tree["root"])
    await tree["workers"].maintain(None)
    evidence["expired_removed"] = await store.cleanup()
    evidence["archived"] = await _archived(database, tree["worker"])
    evidence["retained"] = await count_files(database, tmp_path)
    assert evidence["recent_removed"] == 1
    assert evidence["archived"]
    assert evidence["expired_removed"] == len(handles)
    assert evidence["retained"]["files"] == 0


async def test_obsolete_generation_does_not_pin_failed_root(database, tmp_path, evidence):
    store, tree, handles, access = await originals(database, tmp_path, "failed")
    async with database.immediate_session() as writer:
        await bump_canonical_generation(writer, access.conversation_id, event_id=1, force=True)
    await _age(database, tree["root"], tree["worker"])
    evidence["resume"] = await _resume(database, tree["root"])
    evidence["removed"] = await store.cleanup()
    evidence["retained"] = await count_files(database, tmp_path)
    assert evidence["resume"] == "precondition_failed"
    assert evidence["removed"] == len(handles) + 1
    assert evidence["retained"]["files"] == 0
