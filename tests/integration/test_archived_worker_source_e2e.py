"""E2E: an archived worker's released source is still a Work source every reader can load.

The seven-day worker archive (``SubagentRepository.maintain``) releases a terminal
worker's recovery material and stores ``source_json = '{}'``; production holds such rows
for completed and cancelled workers. The typed Work source parser refused ``{}``, so any
reader that loaded an archived worker row raised: the Desktop Work, conversation and
delegation listings answered 500.

Real SQLite, the real ``SubagentRepository`` start / fail / ``maintain()`` archive, then
each reader that can load an archived worker row; no model provider. Facts go to
``test-results/archived-worker-source-e2e.json`` with stable labels instead of IDs or
times, so two runs write the same bytes.

Failure cases written before the fix:

R1 the archived row does not parse, or parses to a source that names a person, account,
   principal, presence, conversation, generation or origin (it authorizes nothing);
R2 the parsed source does not encode back to the stored ``{}`` bytes;
R3 ``ClientWorks.public_many`` raises for a page holding the archived worker, or the
   worker loses its Conversation, binding or state in the projection;
R4 a legacy artifact owned by the archived worker becomes readable, or the check raises;
R5 ``RuntimeEffectQueries.inspect_native_operation`` raises instead of answering None;
R6 ``authorize_record`` raises a parse error instead of ``subtask_not_owned``;
R7 a non-empty stored source naming no owner or origin is taken as released instead of
   failing to parse.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from tests.integration.test_failed_root_worker_archive_e2e import (
    _age,
    _archived,
    _end_root,
    _tree,
)
from tests.support.social_identity_cases import social_env

from yuki.client_api.works import ClientWorks
from yuki.external_agents.subtasks import authorize_record
from yuki.runtime.effect_queries import RuntimeEffectQueries
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import parse_work_source
from yuki.tool_results.access import ArtifactAccess
from yuki.tool_results.artifacts import ToolArtifactRepository

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "archived-worker-source-e2e.json"
RESULTS: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    scenarios = json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_archived_worker_source_e2e.py",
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


@pytest.mark.parametrize("how", ["completed", "cancelled"])
async def test_archived_worker_source_reads_as_released_for_every_reader(database, tmp_path, how):
    env = await social_env(database, tmp_path)
    tree = await _tree(env, database, how)
    await _end_root(database, tree, how)
    root, worker = tree["root"], tree["worker"]
    await _age(database, root, worker)
    await tree["workers"].maintain(None)
    assert await _archived(database, worker)
    async with database.read_session() as reader:
        rows = {
            row["id"]: dict(row)
            for row in (
                await reader.execute(select(work).where(work.c.id.in_((root, worker))))
            ).mappings()
        }
    stored = rows[worker]["source_json"]
    assert stored == "{}"  # the archive's own write

    released = parse_work_source(stored)  # R1
    named = {
        name: getattr(released, name)
        for name in (
            "origin",
            "actor_person_id",
            "actor_user_id",
            "principal_kind",
            "presence_id",
            "conversation_id",
            "generation",
            "work_id",
            "parent_work_id",
        )
    }
    assert all(value is None for value in named.values())
    assert released.encode() == stored and released.as_json() == {}  # R2

    async with database.read_session() as reader:  # R3
        projected = await ClientWorks(
            SimpleNamespace(database=database), {}, external_agents=None
        ).public_many(reader, [rows[root], rows[worker]])
    listed = {item["work_id"]: item for item in projected}
    # Neither source names a presence: both project their Conversation and binding.
    assert listed[worker]["source"] == listed[root]["source"]
    assert listed[worker]["state"] == rows[worker]["state"]
    assert listed[worker]["conversation_id"] == rows[root]["conversation_id"]

    async with database.read_session() as reader:  # R4
        readable = await ToolArtifactRepository._authorized(
            reader,
            SimpleNamespace(access_json=None, work_id=worker),
            ArtifactAccess(
                conversation_id=rows[worker]["conversation_id"],
                generation=rows[worker]["generation"],
                actor_person_id=env.person,
            ),
        )
    assert readable is False

    inspected = await RuntimeEffectQueries(database).inspect_native_operation(  # R5
        work_id=worker, operation_key="archived-call", action="cancel"
    )
    assert inspected is None

    with pytest.raises(ValueError, match=r"^subtask_not_owned$"):  # R6
        await authorize_record(tree["control"], worker)

    for stray in ('{"generation": 1}', '{"worker": true}', "[]"):  # R7
        with pytest.raises(ValidationError):
            parse_work_source(stray)

    RESULTS[f"archived_{how}_worker"] = {
        "root_state": rows[root]["state"],
        "worker_state": rows[worker]["state"],
        "stored_source": stored,
        "parsed_variant": type(released).__name__,
        "named_fields": named,
        "listing_states": {
            "root" if work_id == root else "worker": item["state"]
            for work_id, item in listed.items()
        },
        "listing_worker_source_kind": listed[worker]["source"]["kind"],
        "legacy_artifact_readable": readable,
        "native_inspection": inspected,
        "authorize_record": "subtask_not_owned",
    }
