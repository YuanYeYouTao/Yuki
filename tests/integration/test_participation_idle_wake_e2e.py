"""#786: idle participation scopes wake on input or their idle due time, not on every tick.

Failure cases, listed before the change:
1. Between idle due times, a tick over N idle scopes issues a main-DB SQL count that does not
   grow with N and saves no controller snapshot.
2. New inbound input in an idle scope is hydrated on the very next tick; the other idle
   scopes stay untouched.
3. A scope with open work (here a queued Jev observation) keeps advancing every tick.
4. An idle scope still advances once its idle interval elapses, so configuration, bindings,
   Yuki's own sends (600 s receipt window) and intrinsic sampling catch up; the interval
   stays well inside that window.
5. Intrinsic sampling over the longer gap is one draw over the real elapsed time:
   last_sample_at is carried to the advance time, not reset or replayed.
6. A newly loaded scope advances on its first tick.

Artifact: ``test-results/participation-idle-wake/sql-per-tick.json`` (per-tick SQL statements
and snapshot saves for 6 and 12 idle groups).
"""

import json
import time
from pathlib import Path

from tests.conftest import make_settings
from tests.support.canonical_identity import ensure_space
from tests.support.projection_sql_counts import capture_sql
from tests.support.semantic_participation_host_helpers import _event_and_route, _host, _message

from yuki.admin.config_service import RuntimeConfigService

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "participation-idle-wake"


class Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return time.time() + self.offset


async def _idle_scopes(database, tmp_path, groups, base):
    """Groups whose last human message is older than the 600 s event window."""
    host, _ = await _host(database, tmp_path, observer=True)
    host.runtime_config = RuntimeConfigService(
        settings=make_settings(database.url, conversation_semantic_participation_enabled=True),
        database=database,
    )
    clock = Clock()
    host._clock = clock
    async with database.immediate_session() as session:
        for index in range(groups):
            await ensure_space(session, str(base + index), name=f"idle-{index}")
    items = []
    for index in range(groups):
        event = await _event_and_route(
            database, host.ledger, group=str(base + index), age_seconds=900
        )
        items.append(await host._session(await host._scene(event.canonical_conversation_id)))
    saves = []
    original_save = host._store.save

    async def save(payload, *, expected_revision):
        saves.append(expected_revision)
        return await original_save(payload, expected_revision=expected_revision)

    host._store.save = save
    return host, items, clock, saves


async def _tick(host, database, saves):
    host._last_discovery_at = time.time()  # discovery is a separate fixed 10 s read
    saves.clear()
    with capture_sql(database) as statements:
        await host.tick()
    return {"sql": len(statements), "snapshot_saves": len(saves)}


def _clocks(items):
    return [
        (
            item.controller.state.now,
            item.controller.state.last_sample_at,
            item.controller.state.sample_sequence,
        )
        for item in items
    ]


async def _measure(database, tmp_path, groups, base):
    host, items, clock, saves = await _idle_scopes(database, tmp_path, groups, base)
    try:
        first = await _tick(host, database, saves)
        assert not any(item.controller.state.pending for item in items)
        assert not any(item.observation.queue.pending for item in items)
        before = _clocks(items)
        idle = [await _tick(host, database, saves) for _ in range(3)]
        untouched = _clocks(items) == before
        clock.offset += 61
        due = await _tick(host, database, saves)
        # One intrinsic draw covers the whole idle gap: last_sample_at moved from the
        # previous advance straight to this one, with a single sequence step.
        advanced = all(
            now > previous_now and sample == now and draws == previous_draws + 1
            for (now, sample, draws), (previous_now, _, previous_draws) in zip(
                _clocks(items), before, strict=True
            )
        )
    finally:
        await host.close()
    return {
        "groups": groups,
        "first_tick": first,
        "idle_ticks": idle,
        "idle_due_tick": due,
        "untouched_between_due_times": untouched,
        "advanced_when_due": advanced,
    }


async def test_idle_tick_cost_does_not_grow_with_groups(database, tmp_path):
    six = await _measure(database, tmp_path, 6, 3000)
    twelve = await _measure(database, tmp_path, 12, 4000)
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "sql-per-tick.json").write_text(
        json.dumps({"6": six, "12": twelve}, indent=2), encoding="utf-8"
    )
    for result in (six, twelve):
        assert result["untouched_between_due_times"] and result["advanced_when_due"]
        assert all(tick["snapshot_saves"] == 0 for tick in result["idle_ticks"])
        assert result["first_tick"]["snapshot_saves"] == result["groups"]
        assert result["idle_due_tick"]["snapshot_saves"] == result["groups"]
    assert [tick["sql"] for tick in six["idle_ticks"]] == [
        tick["sql"] for tick in twelve["idle_ticks"]
    ]


async def test_new_input_wakes_only_its_scope_and_open_work_keeps_ticking(database, tmp_path):
    host, items, _clock, saves = await _idle_scopes(database, tmp_path, 6, 3000)
    try:
        await _tick(host, database, saves)
        quiet = _clocks(items[1:])
        fresh = await _event_and_route(database, host.ledger, group="3000", age_seconds=0)
        woken = items[0]
        assert woken.scene.conversation_id == fresh.canonical_conversation_id
        host.observe_context(_message(fresh), direct=False)
        await _tick(host, database, saves)
        assert f"event:{fresh.id}" in woken.controller.state.events
        assert woken.observation.queue.pending
        assert _clocks(items[1:]) == quiet
        woken_at = woken.controller.state.now
        await _tick(host, database, saves)
        assert woken.controller.state.now > woken_at
        assert _clocks(items[1:]) == quiet
    finally:
        await host.close()
