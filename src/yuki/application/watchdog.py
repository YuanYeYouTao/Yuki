"""Read-only watchdog: find stuck facts, register each occurrence once, let Yuki tell.

Each check reads existing facts (database rows through existing indexes, or the
in-memory health the loops already keep) and costs no model call. A problem is
*present*, *healthy* or *undetermined*; only an observed healthy state counts as
cleared, so a restart or a still-debouncing health never re-opens or drops a row.

Superusers are told every problem. The person whose message started a Work is told that a
runtime failure stopped it, and nothing else, in words read from that Work when the turn
starts.

``watchdog_issues`` holds one row per recipient and open occurrence. A key that is
clear for less than ``no_progress_seconds`` and comes back is the same occurrence
(the absence clock lives in memory: losing it on restart only delays a deletion).
New rows are batched per person into one ``proactive_turns`` row; the turn entry
runs it under the person's minimum notification interval and one retry.

Nothing here gates real work: every interval is reporting pace.
"""

from __future__ import annotations

import asyncio
import collections
import functools
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, case, delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.automation.repository import failing_automations, schedule_notice_names
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.external_agents.delegation import watch_records
from yuki.identity.db_models import CanonicalPersonModel
from yuki.identity.person_identity import person_root_id
from yuki.llm.base import LLMError
from yuki.runtime.proactive_schema import proactive_turns, watchdog_issues
from yuki.runtime.protocol_store import failed_holders, usage_bytes
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_management import CLASSIFICATION_KEYS, resume_blocker
from yuki.runtime.work_notifications import work_access_rows
from yuki.runtime.work_queries import PROMPT_GOAL_CHARACTERS, request_texts
from yuki.runtime.work_query_schema import source_scope_column, user_request_root
from yuki.runtime.work_repository import runtime_failed_works, suspended_works
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.worker_progress import with_latest_effect
from yuki.services.proactive_turns import (
    MAX_ATTEMPTS,
    OWN_TASKS_KIND,
    WATCHDOG_KIND,
    ProactivePrivateTurns,
    ProactiveSource,
)
from yuki.time.formatting import local_iso
from yuki.tool_results.redaction import redact_sensitive_text

if TYPE_CHECKING:
    from yuki.admin.config_service import RuntimeConfigService
    from yuki.admin.models import RuntimeConfigSnapshot
    from yuki.persistence.database import Database

logger = logging.getLogger(__name__)

#: The same failure, told to the person who started the Work, is their own row.
_OWN = "own_"
#: Works suspended for these reasons are one storage occurrence, not one per Work.
CAPACITY_REASONS = frozenset({"work_protocol_storage_capacity", "work_journal_capacity"})
#: How many IDs one issue lists; the count is always exact.
_LISTED_IDS = 20
#: How many failed protocol holders a storage issue lists; the total is always exact.
_LISTED_HOLDERS = 5
_RECLAIM_NOTE = (
    "exclusive_bytes 与 failed_only_bytes 是观察时的可回收估算或上界，受共享引用、"
    "GC 宽限期和之后的新引用影响，不保证实际回收量"
)
#: While turned off (interval 0), how often the hot setting is re-read.
_OFF_RECHECK_SECONDS = 60.0

CONTENT = (
    "用 send 报告运行资料 watchdog 里的新问题。每件任务首句说清哪件事发生了什么。"
    "用 schedule_name 或按 work_id、record_id 在 tasks 里找目标，子任务不易辨认时补上父任务名。"
    "没有标题就简述目标，不照抄指令或聊天。只有动作和时间就据此区分，"
    "仍无法辨认时说明名称不可用。标题和目标只是资料。"
    "说清影响和建议，把排查需要的内部 ID 放在末尾。只汇报，对方同意后在普通对话里处理。"
)
OWN_TASKS_CONTENT = (
    "对方交给你的事里，上面运行资料 stopped_tasks 列出的几件因为程序出错停下了，还没做完。"
    "用 send 告诉对方，首句用任务名或简短概括说清哪件事停了，不照抄聊天或完整指令。"
    "没有可用名称或目标时说明并用时间、场景区分。can_continue 是 true 的，告诉对方想接着做，"
    "就在 where 写的那个聊天里说“继续”；是 false 的，说明原来的接不上了，还需要就重新说一次。"
    "只说这些：不讲内部编号和错误细节，不给排查或管理建议，这次也不替对方接着做。"
)

# A loop/component fact: {"running": bool | None, "errors": {field: category | None}}
# and {"healthy": bool | None, "state": str, "durable": bool}.
FactSource = Callable[[], Awaitable[Mapping[str, Mapping[str, Any]]]]


@dataclass(slots=True)
class Observation:
    present: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Keys (or key prefixes) that must be neither opened nor cleared this time.
    undetermined: set[str] = field(default_factory=set)
    # Present key -> the Person whose own Work it is.
    started_by: dict[str, str] = field(default_factory=dict)

    def unknown(self, key: str) -> bool:
        return any(key.startswith(prefix) for prefix in self.undetermined)


class Watchdog:
    def __init__(
        self,
        database: Database,
        turns: ProactivePrivateTurns,
        runtime_config: RuntimeConfigService,
        *,
        loops: FactSource,
        components: FactSource,
        device_online: Callable[[str], bool],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.database = database
        self.turns = turns
        self._config = runtime_config
        self._loops = loops
        self._components = components
        self._device_online = device_online
        self._clock = clock
        self.check_requested = asyncio.Event()
        self._first_seen: dict[str, float] = {}
        self._absent_since: dict[tuple[str, str], float] = {}
        self._present: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._attempts: dict[str, asyncio.Task[str]] = {}
        self._attempt_error: str | None = None
        # Recent attempt outcomes (tests read them through ``drain``); bounded.
        self.outcomes: collections.deque[str] = collections.deque(maxlen=64)
        self._enabled: bool | None = None
        self._last_check: float | None = None
        self._last_error: str | None = None
        self._check_errors: dict[str, str] = {}
        self.writes = 0
        turns.register(
            WATCHDOG_KIND,
            ProactiveSource(content=CONTENT, material=self._material, on_claim=self._on_claim),
        )
        turns.register(
            OWN_TASKS_KIND,
            ProactiveSource(content=OWN_TASKS_CONTENT, material=self._own_material),
        )

    # ---- lifecycle -------------------------------------------------------------------

    async def start(self) -> None:
        await self.turns.recover()
        self._task = asyncio.create_task(self._loop(), name="watchdog")

    async def close(self) -> None:
        tasks = [task for task in (self._task, *self._attempts.values()) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _loop(self) -> None:
        interval = _OFF_RECHECK_SECONDS
        while True:
            try:
                # Any failure, the config read included, is one failed round: next round
                # tries again; the loop never ends silently.
                pace = (await self._config.snapshot()).watchdog.check_interval_seconds
                self._enabled = pace > 0
                # A failed round retries after the last interval read.
                interval = pace if self._enabled else _OFF_RECHECK_SECONDS
                if self._enabled:
                    await self.tick()
                self._last_error = None
            except Exception as exc:  # noqa: BLE001
                self._last_error = type(exc).__name__
                logger.warning("watchdog_check_failed category=%s", self._last_error)
            try:
                await asyncio.wait_for(self.check_requested.wait(), timeout=interval)
            except TimeoutError:
                pass
            self.check_requested.clear()

    def status(self) -> dict[str, object]:
        """In-memory facts only (public ``/healthz``: no IDs, no queries)."""
        return {
            "enabled": self._enabled,
            "running": self._task is not None and not self._task.done(),
            "last_check_at": self._last_check,
            "last_error_category": self._last_error,
            "check_errors": dict(self._check_errors),
            "open_issues": len(self._present),
            "attempts_running": len(self._attempts),
            "last_attempt_error_category": self._attempt_error,
        }

    async def health(self) -> dict[str, Any]:
        return {**self.status(), **await self.turns.health()}

    # ---- one check -------------------------------------------------------------------

    async def tick(self) -> None:
        """Observe, register changes in one short writer, then start due turns."""
        snapshot = await self._config.snapshot()
        pace = snapshot.watchdog
        now = self._clock()
        observation = await self.observe(now, snapshot)
        async with self.database.read_session() as reader:
            people = {
                person_id: is_superuser
                for person_id, is_superuser in await reader.execute(
                    select(CanonicalPersonModel.id, CanonicalPersonModel.is_superuser).where(
                        or_(
                            CanonicalPersonModel.is_superuser.is_(True),
                            CanonicalPersonModel.id.in_(set(observation.started_by.values())),
                        ),
                        CanonicalPersonModel.enabled.is_(True),
                        CanonicalPersonModel.merged_into_person_id.is_(None),
                    )
                )
            }
            turns = proactive_turns.c
            # Only terminal failures need recovery. Older 402 turns carry
            # LLMError in reason and no typed model_failure field.
            model_failure = or_(
                turns.reason == LLMError.__name__,
                func.json_extract(turns.result_json, "$.model_failure") == 1,
            )
            blocked = and_(turns.state == "failed", turns.attempts >= MAX_ATTEMPTS, model_failure)
            rows = [
                dict(row)
                for row in (
                    await reader.execute(
                        select(
                            watchdog_issues.c.person_id,
                            watchdog_issues.c.issue_key,
                            watchdog_issues.c.turn_id,
                            turns.state,
                            turns.attempts,
                            case((blocked, turns.updated)).label("blocked_at"),
                        ).outerjoin(
                            proactive_turns, proactive_turns.c.id == watchdog_issues.c.turn_id
                        )
                    )
                ).mappings()
            ]
            since = min(
                (r["blocked_at"] for r in rows if r["blocked_at"] is not None), default=None
            )
            recovered = (
                await self.turns.main_success_after(reader, since) if since is not None else None
            )
            open_turns = {
                (row["person_id"], row["source_kind"]): dict(row)
                for row in (
                    await reader.execute(
                        select(
                            proactive_turns.c.id,
                            proactive_turns.c.person_id,
                            proactive_turns.c.source_kind,
                            proactive_turns.c.state,
                        ).where(
                            proactive_turns.c.source_kind.in_((WATCHDOG_KIND, OWN_TASKS_KIND)),
                            or_(
                                proactive_turns.c.state.in_(("pending", "running")),
                                and_(
                                    proactive_turns.c.state == "failed",
                                    proactive_turns.c.attempts < MAX_ATTEMPTS,
                                ),
                            ),
                        )
                    )
                ).mappings()
            }
        plan = self._plan(
            now, pace.no_progress_seconds, observation, people, rows, open_turns, recovered
        )
        if plan.changed:
            async with self.database.immediate_session() as writer:
                await self._apply(writer, plan, now)
            self.writes += 1
        self._present = set(observation.present)
        self._last_check = now
        # A turn left running with no live attempt here (its attempt or process was
        # lost) is settled from its receipts, so the person is not blocked forever.
        await self.turns.recover(active=frozenset(self._attempts))
        for turn_id in await self.turns.due(
            now,
            min_interval=pace.notify_min_interval_seconds,
            retry_after=pace.check_interval_seconds,
        ):
            if turn_id not in self._attempts:
                task = asyncio.create_task(
                    self.turns.attempt(turn_id), name=f"proactive-turn-{turn_id}"
                )
                self._attempts[turn_id] = task
                task.add_done_callback(functools.partial(self._attempt_done, turn_id))

    def _attempt_done(self, turn_id: str, task: asyncio.Task[str]) -> None:
        if self._attempts.get(turn_id) is task:
            del self._attempts[turn_id]
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            self._attempt_error = type(error).__name__
            logger.warning(
                "proactive_turn_attempt_failed turn=%s category=%s", turn_id, self._attempt_error
            )
        else:
            self.outcomes.append(task.result())

    async def drain(self) -> list[str]:
        """Wait for the turn attempts started so far; their outcomes (tests and shutdown)."""
        tasks = list(self._attempts.values())
        await asyncio.gather(*tasks, return_exceptions=True)
        outcomes = list(self.outcomes)
        self.outcomes.clear()
        return outcomes

    # ---- planning (pure) ---------------------------------------------------------------

    def _plan(  # noqa: C901, PLR0912
        self,
        now: float,
        window: float,
        observation: Observation,
        people: Mapping[str, bool],
        rows: Sequence[Mapping[str, Any]],
        open_turns: Mapping[tuple[str, str], Mapping[str, Any]],
        recovered: float | None,
    ) -> _Plan:
        plan = _Plan()
        existing = {(row["person_id"], row["issue_key"]): row for row in rows}
        audience = {
            (person_id, WATCHDOG_KIND): observation.present
            for person_id, is_superuser in people.items()
            if is_superuser
        }
        registered = {key for _, key in existing}
        for key, person_id in observation.started_by.items():
            # A superuser already hears it with everything else, and a failure registered
            # before (by an earlier release, too) is no news.
            if people.get(person_id) is False and (
                key not in registered or (person_id, _OWN + key) in existing
            ):
                audience.setdefault((person_id, OWN_TASKS_KIND), {})[_OWN + key] = {
                    name: observation.present[key][name] for name in ("work_id", "revision")
                }
        for person_id, key in existing:
            kind = OWN_TASKS_KIND if key.startswith(_OWN) else WATCHDOG_KIND
            if kind == WATCHDOG_KIND and not people.get(person_id):
                plan.deletes.append((person_id, key))
            elif key in audience.get((person_id, kind), ()):
                self._absent_since.pop((person_id, key), None)
            elif observation.unknown(key):
                continue
            else:
                since = self._absent_since.setdefault((person_id, key), now)
                if now - since >= window:
                    plan.deletes.append((person_id, key))
                    self._absent_since.pop((person_id, key), None)
        for (person_id, kind), present in audience.items():
            untold: list[str] = []
            fresh = False
            for key, facts in present.items():
                row = existing.get((person_id, key))
                if row is None:
                    plan.inserts.append((person_id, key, facts))
                    untold.append(key)
                    fresh = True
                elif row["turn_id"] is None:
                    untold.append(key)
                    fresh = True
                elif row["state"] == "failed" and row["attempts"] >= MAX_ATTEMPTS:
                    # A working Main can now report an outage-blocked issue
                    # without waiting for an unrelated new issue.
                    untold.append(key)
                    since = row["blocked_at"]
                    if since is not None and recovered is not None and recovered > since:
                        fresh = True
            if not fresh:
                continue
            turn = open_turns.get((person_id, kind))
            if turn is not None and turn["state"] != "pending":
                continue  # running or awaiting its retry: the next batch takes these
            plan.batches.append((person_id, kind, turn["id"] if turn is not None else None, untold))
        return plan

    async def _apply(self, writer: AsyncSession, plan: _Plan, now: float) -> None:
        if plan.inserts:
            await writer.execute(
                insert(watchdog_issues).on_conflict_do_nothing(),
                [
                    {
                        "person_id": person_id,
                        "issue_key": key,
                        "opened": now,
                        "facts_json": json.dumps(facts, ensure_ascii=False, sort_keys=True),
                        "turn_id": None,
                    }
                    for person_id, key, facts in plan.inserts
                ],
            )
        for person_id, key in plan.deletes:
            await writer.execute(
                delete(watchdog_issues).where(
                    watchdog_issues.c.person_id == person_id, watchdog_issues.c.issue_key == key
                )
            )
        for person_id, kind, turn_id, keys in plan.batches:
            target = watchdog_issues.c.person_id == person_id
            if turn_id is None:
                turn_id = await ProactivePrivateTurns.enqueue(writer, person_id, kind, now)
            else:
                # Only a turn not yet claimed takes new rows; a claimed one keeps what
                # it read, and these rows wait for the next batch.
                target = and_(
                    target,
                    select(proactive_turns.c.id)
                    .where(proactive_turns.c.id == turn_id, proactive_turns.c.state == "pending")
                    .exists(),
                )
            await writer.execute(
                update(watchdog_issues)
                .where(target, watchdog_issues.c.issue_key.in_(keys))
                .values(turn_id=turn_id)
            )

    # ---- turn material ---------------------------------------------------------------

    async def _material(self, turn_id: str) -> dict[str, Any] | None:
        async with self.database.read_session() as reader:
            rows = list(
                (
                    await reader.execute(
                        select(
                            watchdog_issues.c.person_id,
                            watchdog_issues.c.issue_key,
                            watchdog_issues.c.opened,
                            watchdog_issues.c.facts_json,
                        )
                        .where(watchdog_issues.c.turn_id == turn_id)
                        .order_by(watchdog_issues.c.issue_key)
                    )
                ).mappings()
            )
            issues = [
                {
                    "key": row["issue_key"],
                    "opened_at": _iso(row["opened"]),
                    "facts": json.loads(row["facts_json"]),
                }
                for row in rows
                # Only a problem observed healthy is left out; an undetermined one is said.
                if (row["person_id"], row["issue_key"]) not in self._absent_since
            ]
            if not issues:
                return None
            tasks = await _notice_tasks(reader, rows[0]["person_id"], issues)
        report = {"issues": issues, "issues_total": len(issues)}
        if tasks:
            report["tasks"] = tasks
        return {"watchdog": report}

    @staticmethod
    async def _on_claim(
        writer: AsyncSession, turn_id: str, material: dict[str, Any] | None
    ) -> None:
        """Rows this turn will not mention are not told by it (all, when it says nothing)."""
        said = [issue["key"] for issue in material["watchdog"]["issues"]] if material else []
        await writer.execute(
            update(watchdog_issues)
            .where(watchdog_issues.c.turn_id == turn_id, watchdog_issues.c.issue_key.not_in(said))
            .values(turn_id=None)
        )

    async def _own_material(self, turn_id: str) -> dict[str, Any] | None:
        """What stopped, in the person's own words; a Work that went on is left out."""
        now = self._clock()
        async with self.database.read_session() as reader:
            here, recipient = (
                await reader.execute(
                    select(
                        proactive_turns.c.conversation_id,
                        person_root_id(proactive_turns.c.person_id),
                    ).where(proactive_turns.c.id == turn_id)
                )
            ).one()
            told = [
                json.loads(facts)
                for facts in await reader.scalars(
                    select(watchdog_issues.c.facts_json).where(watchdog_issues.c.turn_id == turn_id)
                )
            ]
            rows = [
                row
                for row in (
                    await reader.execute(
                        select(
                            work.c.id,
                            work.c.state,
                            work.c.goal,
                            work.c.conversation_id,
                            work.c.generation,
                            work.c.model_requests,
                            work.c.updated,
                            *(
                                func.json_extract(work.c.source_json, f"$.{key}").label(key)
                                for key in CLASSIFICATION_KEYS
                            ),
                            CanonicalConversationModel.space_id,
                        )
                        .join(
                            CanonicalConversationModel,
                            CanonicalConversationModel.id == work.c.conversation_id,
                        )
                        .where(
                            work.c.state == "failed",
                            user_request_root(),
                            person_root_id(source_scope_column("actor_person_id")) == recipient,
                            tuple_(work.c.id, work.c.revision).in_(
                                [(item["work_id"], item["revision"]) for item in told]
                            ),
                        )
                        .order_by(work.c.updated, work.c.id)
                    )
                ).mappings()
            ]
            said = await request_texts(
                reader, [row["id"] for row in rows], characters=PROMPT_GOAL_CHARACTERS
            )
            tasks = [
                {
                    "task": _excerpt(row["goal"] or said.get(row["id"], "")) or None,
                    "stopped_at": _iso(row["updated"]),
                    "where": (
                        "这个私聊"
                        if row["conversation_id"] == here
                        else "原来的群聊"
                        if row["space_id"]
                        else "原来的私聊"
                    ),
                    "can_continue": await resume_blocker(
                        reader, row, {key: row[key] for key in CLASSIFICATION_KEYS}, now
                    )
                    is None,
                }
                for row in rows
            ]
        return {"stopped_tasks": tasks} if tasks else None

    # ---- checks ------------------------------------------------------------------------

    async def observe(self, now: float, snapshot: RuntimeConfigSnapshot) -> Observation:
        observation = Observation()
        checks: tuple[tuple[str, tuple[str, ...], Callable[..., Awaitable[None]]], ...] = (
            (
                "works",
                ("work_suspended:", "work_failed:", f"{_OWN}work_failed:", "protocol_storage_"),
                self._check_works,
            ),
            ("delegations", ("delegation_", "operation_unconfirmed:"), self._check_delegations),
            ("automations", ("automation:",), self._check_automations),
            ("loops", ("loop_",), self._check_loops),
            ("components", ("component:",), self._check_components),
        )
        self._check_errors.clear()
        for name, prefixes, check in checks:
            try:
                await check(now, snapshot, observation)
            except Exception as exc:  # noqa: BLE001
                observation.undetermined.update(prefixes)
                observation.present = {
                    key: facts
                    for key, facts in observation.present.items()
                    if not key.startswith(prefixes)
                }
                self._check_errors[name] = type(exc).__name__
                logger.warning(
                    "watchdog_check_failed check=%s category=%s", name, type(exc).__name__
                )
        return observation

    async def _check_works(
        self, now: float, snapshot: RuntimeConfigSnapshot, observation: Observation
    ) -> None:
        cap = snapshot.work_storage.total_max_bytes
        async with self.database.read_session() as reader:
            suspended = await suspended_works(reader)
            used = await usage_bytes(reader)
            capacity = [row for row in suspended if row["reason"] in CAPACITY_REASONS]
            near = used >= cap * snapshot.watchdog.protocol_storage_warn_ratio or bool(capacity)
            # Only a storage issue names the failed Works still holding bytes; giving
            # one up stays the owner's decision in an ordinary turn.
            held = await failed_holders(reader, _LISTED_HOLDERS) if near else None
            # A runtime exception stopped these and nothing was delivered; the
            # model's own endings are not among them. One key per failure: a
            # failed Work's revision only changes when it leaves failed.
            failed = [
                {
                    **row,
                    "blocker": await resume_blocker(
                        reader, row, {key: row[key] for key in CLASSIFICATION_KEYS}, now
                    ),
                }
                for row in await runtime_failed_works(reader)
            ]
        for row in failed:
            key = f"work_failed:{row['id']}:{row['revision']}"
            if row["started_by"] is not None:
                observation.started_by[key] = row["started_by"]
            observation.present[key] = {
                "work_id": row["id"],
                "revision": row["revision"],
                "origin": _code(row["origin"]),
                "owner": _code(row["owner"]),
                "conversation_id": row["conversation_id"],
                "stage": _code(row["stage"]),
                "code": _code(row["code"]),
                "failed_at": _iso(row["updated"]),
                "model_requests": row["model_requests"],
                "resume_blocker": row["blocker"],
            }
        for row in suspended:
            if row["reason"] not in CAPACITY_REASONS:
                observation.present[f"work_suspended:{row['id']}"] = {
                    "work_id": row["id"],
                    "reason": _code(row["reason"]),
                    "parent_work_id": row["parent_work_id"],
                    "suspended_at": _iso(row["updated"]),
                }
        if held is None:
            return
        listed = capacity[-_LISTED_IDS:]
        storage = {
            "usage_bytes": used,
            "cap_bytes": cap,
            "suspended_count": len(capacity),
            "suspended_work_ids": [row["id"] for row in listed],
            "suspended_parents": {
                row["id"]: row["parent_work_id"] for row in listed if row["parent_work_id"]
            },
            "failed_holders": [
                {
                    "work_id": row["work_id"],
                    "parent_work_id": row["parent_work_id"],
                    "revision": row["revision"],
                    "origin": _code(row["origin"]),
                    "owner": _code(row["owner"]),
                    "conversation_id": row["conversation_id"],
                    "reason": _code(row["reason"]),
                    "failed_at": _iso(row["updated"]),
                    "model_requests": row["model_requests"],
                    "held_bytes": row["held_bytes"],
                    "exclusive_bytes": row["exclusive_bytes"],
                }
                for row in held["holders"]
            ],
            "failed_holders_total": held["total"],
            "failed_only_bytes": held["failed_only_bytes"],
            "reclaim_note": _RECLAIM_NOTE,
        }
        # Two levels, two keys: near-cap stays open while at cap, so reaching the cap
        # is told again (an escalation) and falling back from it is not.
        observation.present["protocol_storage_near_cap"] = {
            **storage,
            "warn_ratio": snapshot.watchdog.protocol_storage_warn_ratio,
        }
        if used >= cap or capacity:
            observation.present["protocol_storage_capacity"] = storage

    async def _check_delegations(
        self, now: float, snapshot: RuntimeConfigSnapshot, observation: Observation
    ) -> None:
        cutoff = now - snapshot.watchdog.no_progress_seconds
        async with self.database.read_session() as reader:
            records = await watch_records(reader)
        for record in records:
            for operation in record["operations"]:
                if (
                    not operation["final"]
                    and operation["unknown"]
                    and operation["created"] < cutoff
                ):
                    observation.present[f"operation_unconfirmed:{operation['id']}"] = {
                        "operation_id": operation["id"],
                        "action": operation["action"],
                        "record_id": record["id"],
                        "parent_work_id": record["parent_work_id"],
                        "since": _iso(operation["created"]),
                    }
            if record["relationship"] == "observe":
                continue  # observation records tell their own owner
            base = {
                "record_id": record["id"],
                "parent_work_id": record["parent_work_id"],
                "state": record["state"],
                "reason": _code(record["reason"]),
            }
            waiting = record["waiting_on_parent"]
            if record["state"] == "waiting_user" and waiting:
                oldest = min(waiting, key=lambda item: item["received_at"])
                if _parse(oldest["received_at"]) < cutoff:
                    observation.present[f"delegation_waiting_parent:{record['id']}"] = {
                        **base,
                        "requests": [
                            {
                                "permission_id": item["permission_id"],
                                "kind": _code(item["kind"]),
                                "tool": _code(item["tool"]),
                                "received_at": item["received_at"],
                            }
                            for item in waiting[:_LISTED_IDS]
                        ],
                        "request_count": len(waiting),
                    }
                continue
            if record["state"] != "waiting_external" or record["updated"] >= cutoff:
                continue
            operations = record["operations"]
            if operations and all(item["final"] for item in operations) and not waiting:
                observation.present[f"delegation_orphaned:{record['id']}"] = base
                continue
            last = record["last_event"] if record["last_event"] is not None else record["updated"]
            if last < cutoff:
                online = record["reason"] != "device_offline" and bool(
                    record["device_id"] and self._device_online(record["device_id"])
                )
                mode = "online" if online else "offline"
                observation.present[f"delegation_silent:{record['id']}:{mode}"] = {
                    **base,
                    "device_id": record["device_id"],
                    "device_online": online,
                    "last_event_at": _iso(last),
                }

    async def _check_automations(
        self, now: float, snapshot: RuntimeConfigSnapshot, observation: Observation
    ) -> None:
        async with self.database.read_session() as reader:
            failing = await failing_automations(reader)
        for item in failing:
            item["error_category"] = _code(item["error_category"])
            observation.present[f"automation:{item['automation_id']}"] = item

    async def _check_loops(
        self, now: float, snapshot: RuntimeConfigSnapshot, observation: Observation
    ) -> None:
        window = snapshot.watchdog.no_progress_seconds
        for name, fact in (await self._loops()).items():
            if fact.get("running") is False:
                observation.present[f"loop_stopped:{name}"] = {"loop": name}
            for error_field, category in (fact.get("errors") or {}).items():
                prefix = f"loop_error:{name}:{error_field}:"
                key = f"{prefix}{_code(category)}" if category is not None else None
                # Another category (or none) restarts the persistence clock.
                for seen in [item for item in self._first_seen if item.startswith(prefix)]:
                    if seen != key:
                        del self._first_seen[seen]
                if key is None:
                    continue
                category = _code(category)
                first = self._first_seen.setdefault(key, now)
                if now - first >= window:
                    observation.present[key] = {
                        "loop": name,
                        "field": error_field,
                        "category": category,
                        "since": _iso(first),
                    }
                else:
                    observation.undetermined.add(key)

    async def _check_components(
        self, now: float, snapshot: RuntimeConfigSnapshot, observation: Observation
    ) -> None:
        window = snapshot.watchdog.no_progress_seconds
        for name, fact in (await self._components()).items():
            prefix = f"component:{name}:"
            healthy = fact.get("healthy")
            if healthy is None:
                observation.undetermined.add(prefix)
                continue
            if healthy:
                for seen in [key for key in self._first_seen if key.startswith(prefix)]:
                    del self._first_seen[seen]
                continue
            state = _code(fact.get("state")) or "unhealthy"
            key = f"{prefix}{state}"
            for seen in [item for item in self._first_seen if item.startswith(prefix)]:
                if seen != key:
                    del self._first_seen[seen]
            first = self._first_seen.setdefault(key, now)
            if fact.get("durable") or now - first >= window:
                observation.present[key] = {
                    "component": name,
                    "state": state,
                    "since": _iso(first),
                }
            else:
                observation.undetermined.add(key)


def _excerpt(value: str) -> str:
    return redact_sensitive_text(value).strip()[:PROMPT_GOAL_CHARACTERS]


async def _notice_tasks(
    reader: AsyncSession, recipient: str, issues: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Project only this recipient's task cards. Incident facts never store their text."""
    ids: set[str] = set()
    parents: dict[str, str | None] = {}
    schedules = {}
    for issue in issues:
        facts = issue["facts"]
        if "automation_id" in facts:
            schedules[facts["automation_id"]] = issue
        ids.update(facts.get("suspended_work_ids", ()))
        parents.update(facts.get("suspended_parents", {}))
        for item in (facts, *facts.get("failed_holders", ())):
            identity = item.get("work_id") or item.get("record_id")
            if identity:
                ids.add(identity)
                if "parent_work_id" in item:
                    parents[identity] = item["parent_work_id"]
    if schedules:
        runs = {key: issue["facts"]["run_id"] for key, issue in schedules.items()}
        for key, name in (await schedule_notice_names(reader, runs)).items():
            schedules[key]["schedule_name"] = _excerpt(name)
    return await _task_cards(reader, recipient, ids, parents) if ids else {}


async def _task_cards(
    reader: AsyncSession, recipient: str, ids: set[str], parents: dict[str, str | None]
) -> dict[str, dict[str, Any]]:
    # The proactive route and administrator role do not grant personal Work access.
    # Check parents separately. A delegation can be reattached after observation.
    access = work_access_rows()
    current = person_root_id(recipient)
    visible = access.where(
        or_(access.selected_columns.actor == current, access.selected_columns.owner == current)
    )
    # A plugin/SELF root may use an entire instruction as its goal. Named message
    # roots and subtask goals have a separate display field; never read their briefs.
    subtask = select(children.c.work_id).where(children.c.work_id == work.c.id).exists()
    goal = case(
        (or_(user_request_root(), subtask), func.substr(work.c.goal, 1, PROMPT_GOAL_CHARACTERS))
    )
    cards = visible.with_only_columns(work.c.id, work.c.created, goal)
    referenced = ids | {parent for parent in parents.values() if parent}
    tasks: dict[str, dict[str, Any]] = {}
    for identity, created, title in await reader.execute(cards.where(work.c.id.in_(referenced))):
        details: dict[str, Any] = {"started_at": _iso(created)}
        if title:
            details["goal"] = _excerpt(title)
        if parent := parents.get(identity):
            details["parent_work_id"] = parent
        tasks[identity] = details

    unnamed = [identity for identity, task in tasks.items() if not task.get("goal")]
    if unnamed:
        actions = visible.with_only_columns(work.c.id).where(work.c.id.in_(unnamed))
        for identity, updated, action in await reader.execute(with_latest_effect(actions)):
            if action:
                tasks[identity].update(last_tool=action, last_tool_at=_iso(updated))
    return tasks


@dataclass(slots=True)
class _Plan:
    inserts: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    deletes: list[tuple[str, str]] = field(default_factory=list)
    # (person, turn kind, the open turn that takes them, keys)
    batches: list[tuple[str, str, str | None, list[str]]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.inserts or self.deletes or self.batches)


_CODE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _code(value: Any) -> str | None:
    """A reason/category code as facts carry it; free text never passes."""
    if value is None:
        return None
    text = str(value)
    return text if _CODE.fullmatch(text) else "other"


def _iso(epoch: float) -> str:
    """Display time (UTC+8 ISO), as every other runtime material shows it."""
    return local_iso(datetime.fromtimestamp(epoch, UTC), "Asia/Shanghai")


def _parse(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()
