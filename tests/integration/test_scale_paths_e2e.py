"""Scope growth through the real ingress, original Work read boundary and upgrade.

Before implementation:
* Disabled/ended Yuki, a human, a second platform or a moved account appears as
  this platform's bot. A private event scans every group or loses its binding;
  a group event stops creating/updating membership.
* A newer unrelated actor, initiative, plugin, delegation, generation or worker
  hides a visible execution. An old actor disappears after a merge. NULL origin,
  SELF and ties change ordering. A recent unnamed item borrows the older goal's
  identity or loses its own steps. An explicit work lease escapes its subtree.
* A directory page walks the entire conversation. An empty goal tail scans the
  history on every turn. Physical plans and VM work are evidence, not timing gates.
* Index creation order changes across fresh databases. With or without ANALYZE,
  the general scope must not hide the partial one for an unnamed tail.
* Migration changes data, misses one index or leaves a fresh and upgraded DB
  different. Downgrade must discard just its own access paths.
"""

import asyncio
import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from alembic import command
from alembic.config import Config
from sqlalchemy import event, insert, select
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_shared_local_agent_e2e import _work
from tests.integration.test_work_notification_scope_e2e import readers
from tests.support.canonical_identity import ensure_presence, ensure_space
from tests.support.person_merge import merge_persons
from tests.unit.test_canonical_ingress import _Bot, _message, _stack

from yuki.identity.canonical_repository import create_presence
from yuki.identity.db_models import PresenceModel
from yuki.persistence.models import MembershipModel
from yuki.persistence.schema_guard import require_canonical_schema
from yuki.runtime.work_queries import WorkQueries
from yuki.runtime.work_schema_v1 import work

OUT = Path("test-results/scale-paths")
INDEXES = {"ix_runtime_work_named_scope", "ix_account_assignments_yuki_status"}


def save(name, sample):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(sample, indent=2) + "\n")


@contextmanager
def capture(database):
    queries = []
    engine = database.engine.sync_engine

    def before(conn, cursor, sql, parameters, context, many):
        if sql.startswith(("SELECT", "WITH")):
            queries.append((sql, parameters))

    event.listen(engine, "before_cursor_execute", before)
    try:
        yield queries
    finally:
        event.remove(engine, "before_cursor_execute", before)


def measurements(database, statements):
    path = Path(database.engine.url.database).absolute()
    result = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for sql, parameters in statements:
            plan = [r[-1] for r in db.execute("EXPLAIN QUERY PLAN " + sql, parameters)]
            steps = 0

            def step():
                nonlocal steps
                steps += 1
                return 0

            db.execute(sql, parameters).fetchall()
            db.set_progress_handler(step, 1)
            rows = db.execute(sql, parameters).fetchall()
            db.set_progress_handler(None, 0)
            result.append(dict(rows=len(rows), steps=steps, plan=plan))
    return result


def named_plans(database, statements):
    # A metadata-created DB can build these indexes in either order.
    path = Path(database.engine.url.database).absolute()
    plans = []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for name in ("ix_runtime_work_query_scope_updated", "ix_runtime_work_named_scope"):
            with closing(sqlite3.connect(":memory:")) as copy:
                db.backup(copy)
                create = copy.execute(
                    "SELECT sql FROM sqlite_master WHERE name=?", (name,)
                ).fetchone()[0]
                copy.execute(f"DROP INDEX {name}")
                copy.execute(create)
                for analyze in (False, True):
                    if analyze:
                        copy.execute("ANALYZE")
                    choices = [
                        row[-1]
                        for sql, params in statements
                        for row in copy.execute("EXPLAIN QUERY PLAN " + sql, params)
                    ]
                    plans.append(dict(last=name, analyzed=analyze, plan=choices))
    return plans


async def test_presence_and_private_ingress(database):
    registry, resolver, uow = await _stack(database)
    bot = _Bot("8000")
    now = datetime.now(UTC)
    async with database.immediate_session() as session:
        first = await ensure_presence(session, "8000")
        await ensure_presence(session, "8001")
        disabled = await ensure_presence(session, "8002")
        (await session.get(PresenceModel, disabled)).enabled = False
        old = await ensure_presence(session, "8003")
        (await session.get(PresenceModel, old)).status = "ended"
        await create_presence(session, external_account_id="8004", platform="telegram", now=now)
        for i in range(20):
            await ensure_space(session, str(6000 + i))
    registry.connect(bot, provider_id="snowluma")
    registry.bind_presence(platform="qq", external_account_id="8000", presence_id=first)
    with capture(database) as seen:
        private = await resolver.pre_admit(bot, _message(message_id="private"))
        assert not private.dropped
        assert {"8000", "8001"} <= private.yuki_account_ids
        assert not ({"8002", "8003", "8004"} & private.yuki_account_ids)
        await uow.append_inbound(private.message, private)
    group = await resolver.pre_admit(bot, _message(message_id="group", group_id="6001"))
    await uow.append_inbound(group.message, group)
    assert group.person_id == private.person_id
    async with database.read_session() as session:
        assert await session.scalar(
            select(MembershipModel).where(
                MembershipModel.canonical_person_id == group.person_id,
                MembershipModel.canonical_space_id == group.space_id,
            )
        )
    plans = measurements(database, seen)
    save("ingress", plans)
    scans = [step for q in plans for step in q["plan"] if step.startswith("SCAN ")]
    assert not any(
        step.split()[1] in {"spaces", "space_bindings", "account_assignments"} for step in scans
    ), scans


async def test_visible_latest_across_origins(database, tmp_path):
    env, _, _, _ = await scene._private_scene(
        database, tmp_path, scene.ScriptedProvider(lambda _: "unused")
    )
    case = await readers(database, env)
    actor, alias, other = (case.people[k] for k in ("actor", "current", "idle"))
    async with _work(case, actor, case.entry) as ctl:
        async with database.immediate_session() as session:
            await merge_persons(session, alias, actor)
        queries = WorkQueries(ctl.repository)
        stamp = time.time() + 1

        def seed(i, goal, **changes):
            source = ctl.source.as_json() | changes
            return dict(
                id=str(uuid4()),
                conversation_id=ctl.lease.conversation_id,
                generation=1,
                source_key=str(uuid4()),
                source_json=json.dumps(source),
                goal=goal,
                state="completed",
                created=stamp,
                updated=stamp + i,
            )

        async def recent(lease=ctl.lease, source=ctl.source):
            async with database.read_session() as reader:
                return await queries.recent(reader, lease, source)

        assert await recent(replace(ctl.lease, generation=2)) == {}
        previous = ctl.current["id"]
        named = seed(1, "merged", actor_person_id=alias, origin=None)
        newer = [seed(2, "", origin="autonomous_group"), seed(2, "")]
        latest = max(newer, key=lambda row: row["id"])
        async with database.immediate_session() as session:
            await session.execute(insert(work), [named, *newer])
        initial = await recent()
        assert initial["recent_work"]["work_id"] == named["id"]
        assert initial["recent_execution"]["work_id"] == latest["id"]
        assert (await recent(replace(ctl.lease, work_id=previous)))["recent_work"][
            "work_id"
        ] == previous
        with capture(database) as before:
            await recent()
        samples = {"initial": measurements(database, before)}
        noise = [seed(3 + i, "other", actor_person_id=other) for i in range(1024)]
        for key in (
            "plugin_id",
            "delegation_id",
            "initiative_run_id",
            "principal_kind",
            "execution_boundary",
        ):
            noise.append(seed(2000, "invisible", **{key: "elsewhere"}))
        noise.append(seed(2001, "other generation") | {"generation": 2})
        async with database.immediate_session() as session:
            await session.execute(insert(work), noise)
        with capture(database) as after:
            assert await recent() == initial
        samples["unrelated"] = measurements(database, after)
        assert (
            await recent(source=ctl.source.model_copy(update={"actor_person_id": alias})) == initial
        )
        self_scope = {"actor_person_id": None, "principal_kind": "self"}
        self_item = seed(2002, "self", **self_scope)
        tail = [seed(3000 + i, "") for i in range(1024)]
        async with database.immediate_session() as session:
            await session.execute(insert(work), [self_item, *tail])
        assert (await recent(source=ctl.source.model_copy(update=self_scope)))["recent_work"][
            "work_id"
        ] == self_item["id"]
        with capture(database) as more:
            final = await recent()
        assert final["recent_execution"]["work_id"] == tail[-1]["id"]
        assert final["recent_work"] == initial["recent_work"]
        samples["unnamed"] = measurements(database, more)
        save("recent", samples)
        plans = named_plans(database, more)
        save("named-plans", plans)
        for choice in plans:
            assert any("ix_runtime_work_named_scope" in step for step in choice["plan"]), choice


def test_scope_upgrade_preserves_data(tmp_path, monkeypatch):
    path = tmp_path / "db.sqlite"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "0190")

    def indexes():
        with closing(sqlite3.connect(path)) as db:
            assert not db.execute("pragma foreign_key_check").fetchall()
            return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='index'"))

    before = indexes()
    command.upgrade(cfg, "0191")
    assert indexes().keys() - before.keys() == INDEXES
    command.upgrade(cfg, "head")
    changed = indexes()
    command.downgrade(cfg, "0190")
    assert indexes() == before
    command.upgrade(cfg, "head")
    asyncio.run(require_canonical_schema(url))
    assert indexes() == changed
    save("upgrade", {k: changed[k] for k in INDEXES})
