"""#911. Initial sync and replacement must not walk unrelated active roots.

Before changing the query or schema:
* Work can belong to the actor alone, to the private owner, or to both. Both
  paths must follow merges without duplicating cards or counting descendants.
  Never grant access to another person's unrelated entry.
* A single visible root among many unrelated active roots must still use keyed
  lookups. A direct change after the initial sync must stay a single Work frame.
* The frozen upgrade must install the same expression index as a fresh schema,
  remove only its own index on downgrade, and support upgrade again.
"""

import asyncio
import json
import sqlite3
from contextlib import aclosing, closing
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import insert
from sqlalchemy.dialects import sqlite
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_shared_local_agent_e2e import _conversation, _work, merge_persons
from tests.integration.test_work_notification_scope_e2e import readers
from tests.unit.test_client_views import decode

from yuki.client_api.works import root_work_query
from yuki.persistence.schema_guard import require_canonical_schema
from yuki.runtime.work_schema_v1 import work

INDEX = "ix_runtime_work_root_actor_state"
OUT = Path("test-results/scoped-client-sync/roots")


def save(name, data):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")


async def plan(case, person):
    query = root_work_query(person).with_only_columns(work.c.id)
    compiled = query.compile(dialect=sqlite.dialect(), compile_kwargs={"render_postcompile": True})
    params = tuple(compiled.params[key] for key in compiled.positiontup)
    async with case.database.read_session() as reader:
        conn = await reader.connection()
        return [
            row[-1]
            for row in await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + str(compiled), params)
        ]


async def test_growth_keeps_both_work_audiences(database, tmp_path):
    env, _, _, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    c = await readers(database, env)
    second = await _conversation(c, "inbound-10002-private")
    async with _work(c, c.people["actor"], c.entry) as first:
        repo = first.repository
        key = first.current["id"]
        also = await repo.accept(
            first.lease,
            source_key="both",
            source=first.source.model_copy(update={"actor_person_id": env.person}),
            goal="both",
        )
        await repo.accept(
            first.lease, source_key="child", source=first.source, goal="child", parent_work_id=key
        )
        async with database.immediate_session() as writer:
            await writer.execute(
                insert(work),
                [
                    dict(
                        id=str(uuid4()),
                        source_key=f"active-{i}",
                        conversation_id=second[0],
                        generation=1,
                        source_json=first.source.encode(),
                        goal="fixture",
                        state="running",
                        created=i + 1,
                        updated=i + 1,
                    )
                    for i in range(1024)
                ],
            )
        async with aclosing(c.views.stream(c.readers["owner"])) as stream:
            kind, snapshot = decode(await anext(stream))
            assert kind == "sync" and len(snapshot["works"]) == 2
            assert {row["work_id"] for row in snapshot["works"]} == {key, also["id"]}
            await repo.checkpoint(first.lease, key, {"move_id": "one"})
            kind, delta = decode(await asyncio.wait_for(anext(stream), 5))
            assert kind == "work" and delta["move_id"] == "one" and delta["work_id"] == key
        assert not (await c.views.sync(c.readers["idle"]))["works"]
        async with database.immediate_session() as writer:
            await merge_persons(writer, c.people["actor"], c.people["current"])
        current = await c.chat.authenticate(c.tokens["current"])
        visible = (await c.views.sync(current))["works"]
        assert len(visible) == 1025 and key in {row["work_id"] for row in visible}
        assert (await c.views.character_status(c.readers["owner"]))["mine"]["works"]["running"] == 2
        steps = await plan(c, env.person)
        save("active", dict(owner=2, merged=len(visible), plan=steps))
        assert any(INDEX in detail for detail in steps), steps
        assert any("ix_runtime_work_scope_state" in detail for detail in steps), steps


def test_root_index_upgrade_round_trip(tmp_path, monkeypatch):
    path = tmp_path / "roots.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0189")

    def schema():
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchone() is None
            return dict(
                db.execute("SELECT name,sql FROM sqlite_master WHERE tbl_name='runtime_work'")
            )

    original = schema()
    command.upgrade(cfg, "0190")
    changed = schema()
    assert changed.keys() - original.keys() == {INDEX}
    command.downgrade(cfg, "0189")
    assert schema() == original
    command.upgrade(cfg, "head")
    asyncio.run(require_canonical_schema(url))
    assert schema()[INDEX] == changed[INDEX]
    save("migration", dict(index=changed[INDEX], restored=True))
