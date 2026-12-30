"""Read only synthetic Work pages through the real paired App. Cases in README.md."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from statistics import median
from uuid import uuid4

import pytest
from sqlalchemy import insert
from tests.integration.test_client_work_lists_e2e import (
    admin_fixture,
    app_fixture,
    record,
    replay,
    requests,
    seeded,
    setup_views,
    threads,
)

from yuki.client_api.sessions import ClientSessions
from yuki.external_agents.db_models import AgentInstanceModel
from yuki.runtime.work_schema_v1 import work

admin = admin_fixture
app_env = app_fixture
OUT = Path("test-results/work-pages-acceptance")
N = 240
DEEP = 192
SIZES = (12, 24)
STATES = ("completed", "failed", "cancelled")
REPORT = {"sqlite": sqlite3.sqlite_version, "plans": [], "pages": [], "delegations": []}


@pytest.fixture(scope="module", autouse=True)
def report():
    yield
    OUT.mkdir(exist_ok=True, parents=True)
    (OUT / "sample.json").write_text(json.dumps(REPORT, indent=2) + "\n")


def row(template, rank, offset, tied):
    # Descending ties sort the hidden rows immediately before their visible neighbour.
    key = f"item-{N + 400 - rank:05d}-{offset:02d}"
    return {
        **template,
        "id": key,
        "source_key": key,
        "state": STATES[rank % len(STATES)],
        "updated": 1700000000.0 if tied else 1700000000.0 - rank,
    }


def page_steps(path, reads, ids):
    """Identify the exact page SELECT by its full ordered IDs including the lookahead."""
    selected = []
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        for statement, params in reads:
            cursor = db.execute(statement, params)
            columns = [c[0] for c in cursor.description]
            if "id" in columns and [r[columns.index("id")] for r in cursor] == ids:
                selected.append((statement, params))
    assert len(selected) == 1
    return replay(path, selected)[0]


async def measure(database, read, sql, url, expected, first, *, ids=None):
    times = [first["ms"]]
    for _ in range(4):
        data, sample = await read(url)
        assert data == expected
        times.append(sample["ms"])
    path = database.engine.url.database
    steps, plans = replay(path, sql)
    if plans not in REPORT["plans"]:
        REPORT["plans"].append(plans)
    return {
        "reads": sample["reads"],
        "bytes": sample["bytes"],
        "median_ms": median(times),
        "max_ms": max(times),
        "all_vm": steps,
        "plan": REPORT["plans"].index(plans),
        **({"page_vm": page_steps(path, sql, ids)} if ids else {}),
    }


@pytest.mark.parametrize("tied", [False, True])
async def test_pages(database, app_env, tied):
    device, *_ = await setup_views(app_env, database)
    own = (await seeded(app_env, database)).row
    foreign = (await seeded(app_env, database, account="1002")).row
    read, sql = requests(app_env, database, device)
    visible = [row(own, i, 0, tied) for i in range(N)]
    ids = [item["id"] for item in visible]
    pages = {}

    async def stage(name, added):
        async with database.immediate_session() as writer:
            await writer.execute(insert(work), added)
        for size in SIZES:
            url = f"works?group=ended&origin=all&limit={size}"
            cursor = None
            for start in range(0, N, size):
                target = f"{url}&before={cursor}" if cursor else url
                data, stats = await read(target)
                assert [item["work_id"] for item in data["works"]] == ids[start : start + size]
                assert pages.setdefault((size, start), data) == data
                cursor = data["next_before"]
                assert bool(cursor) == (start + size < N)
                if start in (0, DEEP):
                    sample = await measure(
                        database, read, sql, target, data, stats, ids=ids[start : start + size + 1]
                    )
                    REPORT["pages"].append(
                        dict(tied=tied, stage=name, limit=size, offset=start, **sample)
                    )

    await stage("dense", visible)
    await stage("older", [row(foreign, i, 0, tied) for i in range(N, N + 400)])
    await stage("one", [row(foreign, i, 1, tied) for i in range(N)])
    await stage("sixteen", [row(foreign, i, j, tied) for i in range(N) for j in range(2, 17)])
    await stage("newer", [row(foreign, i, 0, tied) for i in range(-400, 0)])


def profile(path, reads):
    def run(db, statement, params):
        steps = 0

        def step():
            nonlocal steps
            steps += 1
            return 0

        db.set_progress_handler(step, 1)
        rows = db.execute(statement, params).fetchall()
        db.set_progress_handler(None, 1)
        plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + statement, params)]
        return rows, steps, plan

    uri = f"file:{path}?mode=ro"
    with (
        closing(sqlite3.connect(uri, uri=True)) as db,
        closing(sqlite3.connect(":memory:")) as trial,
    ):
        with closing(sqlite3.connect(uri, uri=True)) as source:
            source.backup(trial)
        trial.execute(
            "CREATE INDEX trial_main ON canonical_conversations(identity_binding_id) "
            "WHERE identity_binding_id IS NOT NULL AND thread_id IS NULL"
        )
        for statement, params in reads:
            rows, steps, plan = run(db, statement, params)
            other, trial_steps, trial_plan = run(trial, statement, params)
            assert rows == other
            yield (
                statement,
                {
                    "steps": steps,
                    "rows": len(rows),
                    "plan": plan,
                    "trial_steps": trial_steps,
                    "trial_plan": trial_plan,
                },
            )


@pytest.mark.parametrize(("cards", "scope"), [(1, "app"), (5, "app"), (5, "acp")])
async def test_threads(database, app_env, cards, scope):
    device, _, principal, _ = await setup_views(app_env, database)
    root = await seeded(app_env, database)
    read, sql = requests(app_env, database, device)
    async with database.immediate_session() as writer:
        await writer.execute(
            insert(AgentInstanceModel).values(
                id="instance",
                device_id=principal.device_id,
                local_id="local",
                catalog_json='{"label":"Test agent","capabilities":["send"]}',
            )
        )
    ids = [
        await record(database, root.row, principal, role)
        for role in (["delegate"] * 4 + ["observe"])[:cards]
    ]
    first = None
    scans = []
    sessions = ClientSessions(app_env.identity)
    previous = 0
    for count in (0, 48, 480):
        if scope == "acp":
            for _ in range(previous, count):
                result = await sessions.create(principal, str(uuid4()))
                assert not result["replay"] and result["binding_id"] != principal.binding_id
            previous = count
        elif count:
            await threads(database, principal, count)
        url = "delegations?group=active"
        data, stats = await read(url)
        assert [item["work_id"] for item in data["delegations"]] == sorted(ids)
        if first is None:
            first = data
        assert first == data
        sample = await measure(database, read, sql, url, data, stats)
        scans.append(list(profile(database.engine.url.database, sql)))
        assert sum(item[1]["steps"] for item in scans[-1]) == sample["all_vm"]
        REPORT["delegations"].append(dict(scope=scope, threads=count, cards=len(ids), **sample))
    growing = []
    for section in zip(*scans, strict=True):
        statements, metrics = zip(*section, strict=True)
        if len({x["steps"] for x in metrics}) > 1:
            assert len(set(statements)) == 1
            growing.append(
                {
                    "steps": [x["steps"] for x in metrics],
                    "rows": [x["rows"] for x in metrics],
                    "plan": metrics[-1]["plan"],
                    "trial_steps": [x["trial_steps"] for x in metrics],
                    "trial_plan": metrics[-1]["trial_plan"],
                }
            )
    REPORT.setdefault("variable_reads", {})[f"{scope}-{cards}"] = growing
