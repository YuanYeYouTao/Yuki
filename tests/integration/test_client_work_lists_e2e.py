"""Work and delegation pages through real App pairing, SQLite and ASGI (#978, #980, #981).

Failure cases, before implementing the read paths:
* A conversation not owning the Work multiplies rows, consumes the limit or leaks work
  across persons. Children become roots, observers disappear or states get mixed.
* Equal times across states or origins skip/repeat work on a deep cursor. An irrelevant
  older page or newer active records increase the cost of selecting the same ended page.
* Each ordinary Work causes an empty card read, or each executor a separate set of reads.
* Batched cards associate requests, session IDs or background tasks with the wrong Work.
  Observations, unowned waits, a resolved request, late progress after a result and
  revoked shares must still agree with the original get_tasks projection.
* Empty pages, missing native events and ordinary detail must stay readable.

Artifacts under test-results/client-work-lists/ give reads, query plans, VM steps,
response bytes, time and public result counts. Timings are observations only.
"""

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from sqlalchemy import insert, update
from tests.integration.test_sse_shared_snapshot_e2e import add_history, capture_reads, replay
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_app_messages import app_env as app_fixture
from tests.unit.test_client_api import bearer
from tests.unit.test_client_views import setup_views
from tests.unit.test_client_works import seeded

from yuki.client_api.responses import Delegation
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.hydrate import ensure_canonical_conversation
from yuki.external_agents.db_models import (
    AgentEventModel,
    AgentGrantModel,
    AgentInstanceModel,
    AgentOperationModel,
    AgentSessionModel,
)
from yuki.external_agents.delegation import Delegations
from yuki.runtime.subagent_schema import RESULT_EVENT, children
from yuki.runtime.work_schema_v1 import work

admin = admin_fixture
app_env = app_fixture
OUT = Path(__file__).resolve().parents[2] / "test-results" / "client-work-lists"


def artifact(name, data):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")


def requests(env, database, device):
    sql = capture_reads(database)

    async def read(path):
        sql.clear()
        t = time.monotonic()
        response = await env.client.get(f"/client/v1/{path}", headers=bearer(device["token"]))
        elapsed = 1000 * (time.monotonic() - t)
        assert response.status_code == 200, response.text
        return response.json()["data"], dict(
            reads=len(sql), ms=round(elapsed, 2), bytes=len(response.content)
        )

    return read, sql


async def test_ended_page_visits_only_the_needed_ordered_ranges(app_env, database):
    device, _, pr, _ = await setup_views(app_env, database)
    root = await seeded(app_env, database)
    read, sql = requests(app_env, database, device)
    costs = {}

    async def page(key):
        obj, stats = await read("works?group=ended&limit=12")
        assert len(obj["works"]) == 12 and obj["next_before"]
        steps, plans = replay(database.engine.url.database, sql)
        costs[key] = {**stats, "steps": steps, "plans": plans}
        artifact("ended", costs)
        return obj

    await add_history(database, root.row, 0, 60)
    async with database.immediate_session() as wr:
        for start, state in ((0, "failed"), (20, "cancelled")):
            await wr.execute(
                update(work)
                .where(
                    work.c.source_key.in_(
                        [f"history-{index:05d}" for index in range(start, start + 20)]
                    )
                )
                .values(state=state)
            )
        await wr.execute(
            update(work)
            .where(work.c.source_key.in_([f"history-{i:05d}" for i in range(0, 60, 2)]))
            .values(conversation_id=pr.conversation_id)
        )
    for origin, expected in (
        ("all", list(range(60))),
        ("this_entry", list(range(0, 60, 2))),
        ("other", list(range(1, 60, 2))),
    ):
        ids = []
        path = f"works?group=ended&origin={origin}&limit=7"
        next_page = path
        while next_page:
            data, _ = await read(next_page)
            ids.extend(item["work_id"] for item in data["works"])
            assert len(ids) <= len(expected)
            next_page = f"{path}&before={data['next_before']}" if data["next_before"] else None
        assert ids == [f"history-{i:05d}" for i in reversed(expected)]
    first = await page("original")
    await add_history(database, {**root.row, "updated": root.row["updated"] - 1}, 60, 460)
    assert first == await page("older")
    await add_history(database, {**root.row, "updated": root.row["updated"] + 1}, 460, 860)
    async with database.immediate_session() as wr:
        await wr.execute(
            update(work)
            .where(work.c.source_key >= "history-00460", work.c.source_key < "history-00860")
            .values(state="running")
        )
    assert first == await page("newer_active")
    # Visiting every new row would cost at least one VM instruction per row.
    # SQL may take a different branch at the end of an index range.
    assert costs["older"]["steps"] - costs["original"]["steps"] < 460 - 60
    assert costs["newer_active"]["steps"] - costs["older"]["steps"] < 860 - 460


async def test_ordinary_pages_have_no_per_work_round_trip(app_env, database):
    device, *_ = await setup_views(app_env, database)
    root = await seeded(app_env, database)
    read, _ = requests(app_env, database, device)
    stats = {}
    for start, end in ((0, 1), (1, 50)):
        await add_history(database, root.row, start, end)
        stats[end] = {}
        for path, n in (("works?group=ended", end), ("home", end + 1), ("home?works=active", 1)):
            data, stats[end][path] = await read(path)
            assert len(data["works"]) == n
            assert all(w.get("delegation") is None for w in data["works"])
    artifact("ordinary", stats)
    for path, before in stats[1].items():
        assert stats[50][path]["reads"] == before["reads"]


async def threads(database, pr, count):
    async with database.immediate_session() as wr:
        conv = await wr.get(CanonicalConversationModel, pr.conversation_id)
        for i in range(count):
            await ensure_canonical_conversation(
                wr,
                kind="private",
                primary_scope_key=f"test-{i}",
                person_id=pr.person_id,
                identity_binding_id=pr.binding_id,
                presence_id=conv.entry_presence_id,
                thread_id=f"thread-{i}",
            )


async def record(database, parent, pr, relationship, *, ended=False, grant=None):
    identity = str(uuid4())
    session_id = str(uuid4())
    native = f"native-{identity}"
    observe = relationship == "observe"
    now = datetime(2025, 1, 1, tzinfo=UTC)
    executor = dict(
        device_id=pr.device_id,
        instance_id="instance",
        agent_label="Synthetic",
        relationship=relationship,
        grant_id=grant,
    )
    async with database.immediate_session() as wr:
        await wr.execute(
            insert(work).values(
                {
                    **parent,
                    "id": identity,
                    "source_key": identity,
                    "parent_work_id": None if observe else parent["id"],
                    "state": "completed" if ended else "waiting_user",
                }
            )
        )
        result = {"state": "completed", RESULT_EVENT: identity} if ended else {}
        await wr.execute(
            insert(children).values(
                work_id=identity,
                source_key=identity,
                brief_json="{}",
                executor_json=json.dumps(executor),
                result_json=json.dumps(result),
                notified_revision=parent["revision"],
            )
        )
        await wr.execute(
            insert(AgentSessionModel).values(
                id=session_id, instance_id="instance", native_id=native
            )
        )
        await wr.execute(
            insert(AgentOperationModel).values(
                id=identity,
                instance_id="instance",
                work_id=identity,
                session_id=session_id,
                actor_person_id=pr.person_id,
                source_json=json.dumps({"grant_id": grant}),
                action="watch" if observe else "prompt",
                payload_hash="",
                command_json="{}",
                created_at=now,
            )
        )

        async def emit(key, kind, body, late=False, unowned=False):
            await wr.execute(
                insert(AgentEventModel).values(
                    device_id=pr.device_id,
                    event_id=key + identity,
                    operation_id=None if unowned else identity,
                    kind=kind,
                    payload_json=json.dumps({"payload": body}),
                    instance_id="instance",
                    native_session_id=native,
                    created_at=now + timedelta(seconds=int(late)),
                )
            )

        await emit("", "completed" if ended else "progress", {})
        await emit("task", "progress", {"native_task": {"task_id": "open"}}, late=True)
        if not ended:
            await emit("1", "permission", {"native_request_id": "ask"})
            await emit("2", "question", {"native_request_id": "resolved"})
            await emit("3", "progress", {"permission_resolved": "resolved"})
            if not observe and not grant:
                await emit(
                    "4",
                    "permission",
                    {"native_request_id": "unowned", "unowned": True},
                    unowned=True,
                )
    return identity


async def test_delegations_keep_original_card_facts_without_repeated_rows(app_env, database):
    device, _, pr, _ = await setup_views(app_env, database)
    root = await seeded(app_env, database)
    stranger = await seeded(app_env, database, account="1002")
    read, _ = requests(app_env, database, device)
    async with database.immediate_session() as wr:
        await wr.execute(
            insert(AgentInstanceModel).values(
                id="instance",
                device_id=pr.device_id,
                local_id="local",
                catalog_json='{"label":"Test agent","capabilities":["send"]}',
            )
        )
        await wr.execute(
            insert(AgentGrantModel).values(
                id="revoked",
                instance_id="instance",
                owner_person_id=pr.person_id,
                grantee_person_id=pr.person_id,
                label="test",
                request_id=str(uuid4()),
                created_at=datetime(2024, 1, 1, tzinfo=UTC),
                revoked_at=datetime(2025, 1, 1, tzinfo=UTC),
            )
        )
    await record(database, stranger.row, pr, "observe")
    data, _ = await read("delegations?group=active")
    assert not data["delegations"]
    selected = []
    stats = {}

    async def compare(group, expected, key):
        data, stats[key] = await read(f"delegations?group={group}")
        visible = data["delegations"]
        stats[key]["distinct"] = len({x["work_id"] for x in visible})
        stats[key]["returned"] = len(visible)
        artifact("delegations", stats)
        assert [x["work_id"] for x in visible] == sorted(expected)
        async with database.read_session() as reader:
            for row in visible:
                card = await Delegations(database).card(reader, row["work_id"])
                public = Delegation.model_validate({k: card[k] for k in Delegation.model_fields})
                assert row["delegation"] == public.model_dump(mode="json")
        return {item["work_id"]: item["delegation"] for item in visible}

    for n in range(4):
        selected.append(await record(database, root.row, pr, "delegate"))
        if n == 0:
            cards = await compare("active", selected, "single")
            assert [q["answer_at"] for q in cards[selected[0]]["pending"]] == [
                "yuki_or_user",
                "deny_only",
            ]
    await compare("active", selected, "more")
    observed = await record(database, root.row, pr, "observe")
    selected.append(observed)
    await threads(database, pr, 48)
    cards = await compare("active", selected, "threads")
    assert cards[observed]["pending"][0]["answer_at"] == "native_terminal"
    revoked = await record(database, root.row, pr, "delegate", grant="revoked")
    active = await compare("active", [*selected, revoked], "revoked")
    assert not active[revoked]["pending"] and "后台任务" not in active[revoked]["status_line"]
    ended = await record(database, root.row, pr, "delegate", ended=True)
    terminal = await compare("ended", [ended], "ended")
    assert "之后收到 1 条进展" in terminal[ended]["status_line"]
    assert stats["single"]["reads"] == stats["more"]["reads"]
