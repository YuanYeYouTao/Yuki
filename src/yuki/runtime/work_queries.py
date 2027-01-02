"""Safe Work directory and local recent facts, without execution authority."""

from __future__ import annotations

import json
import math
from collections.abc import Collection
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Select,
    and_,
    case,
    func,
    literal,
    literal_column,
    or_,
    select,
    tuple_,
    union,
)
from sqlalchemy.sql.elements import UnaryExpression
from sqlalchemy.sql.operators import custom_op

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.identity.db_models import CanonicalPersonModel
from yuki.identity.person_identity import person_root_id, same_person_condition, same_person_ids
from yuki.persistence.models import ChatEventModel
from yuki.runtime.effect_outcomes import historical_evidence
from yuki.runtime.subagent_schema import RESULT_EVENT, children, current_result, result_revision
from yuki.runtime.work_query_schema import (
    NAMED_GOAL,
    source_scope_column,
    user_request_root,
    work_statuses,
)
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import WorkLease, WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_source import SOURCE_SCOPE_FIELDS, WorkSource
from yuki.runtime.work_tree import ancestor_work_ids, budget_root_id, descendants
from yuki.runtime.work_wait import WorkWaitRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.tool_results.access import ArtifactAccess

PROMPT_GOAL_CHARACTERS = 160
PROMPT_RECENT_STEPS = 8
# Original receipt facts a later activation needs; arguments are not stored.
PROMPT_STEP_FIELDS = (
    "tool",
    "ok",
    "pending",
    "uncertain",
    "status",
    "run_id",
    "error_code",
    "artifacts",
    "delivered",
)


async def request_texts(
    session: AsyncSession,
    work_ids: Collection[str],
    *scope: ColumnElement[bool],
    characters: int | None = None,
) -> dict[str, str]:
    """The message behind a Work that never named a goal, for display only.

    Storing it as the goal would keep that Work open after its plain final.
    """
    if not work_ids:
        return {}
    text = ChatEventModel.content
    rows = await session.execute(
        select(work.c.id, text if characters is None else func.substr(text, 1, characters))
        .join(
            ChatEventModel,
            ChatEventModel.id
            == func.json_extract(work.c.source_json, literal_column("'$.trigger_event_id'")),
        )
        .where(
            work.c.id.in_(work_ids),
            work.c.goal == "",
            ChatEventModel.suppression_status == "keeper",
            *scope,
        )
    )
    return {str(identity): content for identity, content in rows if content}


async def _failure_evidence(reader: AsyncSession, item: dict[str, Any]) -> None:
    """Only for the caller's scoped Work. A subsequent management exit is distinct."""
    if item["state"] != "failed":
        return
    code = func.json_extract(recovery.c.failure_json, "$.code")
    row = (
        (
            await reader.execute(
                select(
                    code.label("code"),
                    recovery.c.stage,
                    func.json_extract(recovery.c.failure_json, "$.diagnostics.http_status").label(
                        "http_status"
                    ),
                )
                .join(work, work.c.id == recovery.c.work_id)
                .where(
                    recovery.c.work_id == item["work_id"],
                    recovery.c.exit_reason == "failed",
                    work.c.reason == code,
                )
            )
        )
        .mappings()
        .first()
    )
    if row:
        item["failure"] = {key: value for key, value in row.items() if value is not None}


class WorkQueries:
    def __init__(self, repository: WorkRepository) -> None:
        self.repository = repository

    @staticmethod
    def native_access(source: WorkSource) -> Select[Any]:
        """Native records follow the delegating Person across conversations."""
        return (
            select(work.c.id)
            .join(children, children.c.work_id == work.c.id)
            .where(
                children.c.executor_json.is_not(None),
                same_person_condition(
                    source_scope_column("actor_person_id"), source.actor_person_id
                ),
            )
        )

    async def worker_progress(
        self,
        reader: AsyncSession,
        lease: WorkLease,
        source: WorkSource,
        ids: list[str],
        *,
        limit: int,
        cursor: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Read only Yuki workers whose original steps this caller can read."""
        from yuki.runtime.worker_progress import read_progress

        local = (
            self._scoped(
                select(work.c.id, work.c.parent_work_id),
                lease,
                source,
                local=True,
                include_workers=True,
            )
            .join(children, children.c.work_id == work.c.id)
            .where(
                work.c.id.in_(ids),
                work.c.parent_work_id.is_not(None),
                children.c.executor_json.is_(None),
            )
        )
        return await read_progress(reader, local, limit, cursor)

    async def _published_results(
        self,
        session: AsyncSession,
        lease: WorkLease,
        source: WorkSource,
        items: list[dict[str, Any]],
    ) -> None:
        """Current child results on this page, under the single-item read scopes.

        The revision is the one each result was really published at, not a watermark a
        restore moved without a new result.
        """
        page = {item["work_id"]: item for item in items}
        local = self._scoped(
            select(work.c.id), lease, source, local=True, include_workers=True
        ).where(work.c.id.in_(page))
        native = self.native_access(source).where(work.c.id.in_(page))
        # Only a native result published from a receipt carries an encoded card.
        # Read that exact revision, never the last event of a possibly newer turn.
        result = children.c.result_json
        failure = case(
            (
                (work.c.state == "failed")
                & func.json_extract(result, f"$.{RESULT_EVENT}").is_not(None),
                func.json_extract(func.json_extract(result, "$.text"), "$.native_error"),
            )
        )
        query = (
            select(children.c.work_id, result_revision, failure)
            .join(work, work.c.id == children.c.work_id)
            .where(
                children.c.work_id.in_(page),
                current_result,
                or_(
                    children.c.executor_json.is_(None) & children.c.work_id.in_(local),
                    children.c.work_id.in_(native),
                ),
            )
        )
        for child, revision, error in await session.execute(query):
            item = page[child]
            item["result_ref"] = {"revision": revision, "get_tasks": {"id": child}}
            if error:
                item["progress"]["native_error"] = json.loads(error)

    @staticmethod
    def own_scope(
        source: WorkSource, scope_fields: tuple[str, ...] = SOURCE_SCOPE_FIELDS
    ) -> list[ColumnElement[bool]]:
        """Works whose stored authority is this caller's own."""
        return [
            same_person_condition(source_scope_column(key), value)
            if key == "actor_person_id" and value
            else source_scope_column(key).is_(value)
            for key, value in source.scope().items()
            if key in scope_fields
        ]

    @staticmethod
    def _query(
        lease: WorkLease,
        source: WorkSource,
        *,
        local: bool = False,
        include_workers: bool = False,
    ) -> Select[Any]:
        creator = source_scope_column("actor_user_id")
        person = func.json_extract(work.c.source_json, literal_column("'$.actor_person_id'"))
        principal = source_scope_column("principal_kind")
        query = (
            select(
                work.c.id.label("work_id"),
                work.c.goal,
                work.c.state,
                work.c.revision,
                work.c.parent_work_id,
                func.substr(work.c.reason, 1, 128).label("reason"),
                work.c.created.label("created_at"),
                work.c.updated.label("updated_at"),
                work.c.model_requests,
                work.c.tool_calls,
                work.c.sent_messages,
                work.c.conversation_id,
                work.c.generation,
                creator.label("creator_user_id"),
                person_root_id(person).label("creator_person_id"),
                case(
                    (principal == "self", "SELF"),
                    else_=CanonicalPersonModel.display_name,
                ).label("creator_display_name"),
                case(
                    (principal == "self", "self"),
                    (or_(person != "", creator != ""), "person"),
                    else_="unknown",
                ).label("creator_kind"),
                source_scope_column("origin").label("origin"),
            )
            .select_from(work)
            .outerjoin(
                CanonicalPersonModel,
                CanonicalPersonModel.id == person_root_id(person),
            )
        )
        return WorkQueries._scoped(
            query, lease, source, local=local, include_workers=include_workers
        )

    @staticmethod
    def _scoped(
        query: Select[Any],
        lease: WorkLease,
        source: WorkSource,
        *,
        local: bool,
        include_workers: bool = False,
        scope_fields: tuple[str, ...] = SOURCE_SCOPE_FIELDS,
    ) -> Select[Any]:
        # Directory metadata uses the same read scope for Main and children.
        # Mutation callers request local=True and retain source/tree authority.
        if local:
            query = query.where(
                work.c.conversation_id == lease.conversation_id,
                work.c.generation == lease.generation,
                select(CanonicalConversationModel.id)
                .where(
                    CanonicalConversationModel.id == lease.conversation_id,
                    CanonicalConversationModel.generation == lease.generation,
                )
                .exists(),
                *WorkQueries.own_scope(source, scope_fields),
            )
        if local and lease.work_id:
            query = query.where(work.c.id.in_(descendants(lease.work_id, include_self=True)))
        elif not include_workers:
            query = query.where(
                ~select(children.c.work_id).where(children.c.work_id == work.c.id).exists()
            )
        return query

    async def directory_entry(
        self,
        reader: AsyncSession,
        lease: WorkLease,
        source: WorkSource,
        work_id: str,
        *,
        local: bool = False,
    ) -> dict[str, Any] | None:
        query = self._query(lease, source, local=local, include_workers=True)
        row = (await reader.execute(query.where(work.c.id == work_id))).mappings().first()
        return dict(row) if row else None

    async def get(  # noqa: C901
        self,
        lease: WorkLease,
        source: WorkSource,
        work_id: str,
        *,
        local: bool = False,
        include_progress: bool = False,
        note_access: ArtifactAccess | None = None,
        limit: int = 8,
        cursor: str | None = None,
    ) -> dict[str, Any] | None:
        async with self.repository.database.read_session() as session:
            result = await self.directory_entry(session, lease, source, work_id, local=local)
            if result is not None:
                await self._name_requests(session, lease, source, [result])
                result["ancestor_work_ids"] = await ancestor_work_ids(session, work_id)
                result["budget_root_id"] = await budget_root_id(session, work_id)
                if include_progress:
                    result.update(
                        observed_at=datetime.now(UTC).isoformat(),
                        status_scope="work",
                        query_scope="work",
                    )
                    authorized = await session.scalar(
                        self._scoped(
                            select(work.c.id), lease, source, local=True, include_workers=True
                        ).where(work.c.id == work_id)
                    )
                    if authorized is None:
                        result.update(
                            progress_available=False,
                            progress_reason="original_private_source_not_authorized",
                        )
                    else:
                        await _failure_evidence(session, result)
                        if type(limit) is not int or not 1 <= limit <= 50:
                            raise ValueError("invalid_work_query_limit")
                        query = select(effects).where(effects.c.work_id == work_id)
                        if cursor is not None:
                            try:
                                stamp, key = json.loads(cursor)
                                if not math.isfinite(float(stamp)) or not isinstance(key, str):
                                    raise ValueError
                            except (ValueError, TypeError) as exc:
                                raise ValueError("invalid_work_progress_cursor") from exc
                            query = query.where(
                                tuple_(effects.c.updated, effects.c.effect_key) < (stamp, key)
                            )
                        page = (
                            (
                                await session.execute(
                                    query.order_by(
                                        effects.c.updated.desc(), effects.c.effect_key.desc()
                                    ).limit(limit + 1)
                                )
                            )
                            .mappings()
                            .all()
                        )

                        from yuki.runtime.work_control import READ_ONLY_CONTROLS

                        steps = []
                        for step in page[:limit]:
                            receipt = json.loads(step["receipt_json"])
                            evidence = historical_evidence(
                                receipt, state=step["state"], kind=step["kind"]
                            )
                            steps.append(
                                {
                                    **evidence,
                                    "effect_key": step["effect_key"],
                                    "created_at": step["created"],
                                    "updated_at": step["updated"],
                                    # A read-only query's result is an earlier view of
                                    # these same steps, not a fact of its own; nesting
                                    # it would re-embed every previous view.
                                    **(
                                        {}
                                        if evidence.get("tool") in READ_ONLY_CONTROLS
                                        else {"result": receipt.get("result")}
                                    ),
                                }
                            )
                        stored, owner_source = (
                            await session.execute(
                                select(work.c.checkpoint_json, work.c.source_json).where(
                                    work.c.id == work_id
                                )
                            )
                        ).one()
                        checkpoint = json.loads(stored) if stored else {}
                        from yuki.runtime.work_context_note import readable_note

                        # The queried Work's note, judged for the current caller as
                        # the automatic material judges it.
                        note = (
                            await readable_note(
                                session, checkpoint.get("context_note"), owner_source, note_access
                            )
                            if note_access is not None
                            else None
                        )
                        # A root's internal final or finish text is not a delivery receipt.
                        # Children publish their results through their own read contract.
                        if (
                            cursor is None
                            and result["parent_work_id"] is None
                            and result["state"] == "completed"
                            and checkpoint.get("sync_result")
                        ):
                            result["completion_text"] = checkpoint["sync_result"]
                        last = page[limit - 1] if len(page) > limit else None
                        result.update(
                            progress_available=True,
                            steps=steps,
                            context_note=None if note is None else {"payload": note},
                            history_order="desc",
                            history_scope="original_work_effects",
                            cursor_parameter="cursor",
                            next_cursor=json.dumps([last["updated"], last["effect_key"]])
                            if last
                            else None,
                        )
        if result is not None:
            waiting = await WorkWaitRepository(self.repository).describe(work_id)
            if waiting is not None:
                result["wait"] = waiting
        return result

    async def handling(
        self,
        session: AsyncSession,
        lease: WorkLease,
        source: WorkSource,
        observer: str,
        event_ids: Collection[int],
    ) -> dict[int, list[dict[str, Any]]]:
        """Which Works took each direct request, and what they last did about it."""
        trigger = func.json_extract(work.c.source_json, literal_column("'$.trigger_event_id'"))
        took = union(
            select(trigger.label("event_id"), work.c.id.label("work_id")).where(
                trigger.in_(event_ids), user_request_root()
            ),
            # An aside belongs to the Work that read it, until it is passed on.
            select(inputs.c.event_id, inputs.c.work_id).where(
                inputs.c.event_id.in_(event_ids),
                inputs.c.kind == "message",
                or_(
                    inputs.c.disposition.is_(None),
                    inputs.c.disposition.not_in(("transferred", "withdrawn")),
                ),
            ),
        ).subquery()
        # Everyone in a private chat serves its one counterpart. In a group,
        # another member's steps stay with the reads that member's Work allows.
        own = self._scoped(select(work.c.id), lease, source, local=True)
        private = self._private(lease)
        rows = await session.execute(
            select(
                took.c.event_id,
                work.c.id,
                work.c.state,
                func.substr(work.c.goal, 1, PROMPT_GOAL_CHARACTERS).label("goal"),
                or_(private, work.c.id.in_(own)).label("readable"),
            )
            .join(work, work.c.id == took.c.work_id)
            .where(
                work.c.id != observer,
                work.c.conversation_id == lease.conversation_id,
                work.c.generation == lease.generation,
            )
            .order_by(took.c.event_id, work.c.created, work.c.id)
        )
        found: dict[int, list[dict[str, Any]]] = {}
        for row in rows.all():
            found.setdefault(row.event_id, []).append(
                {
                    "work_id": row.id,
                    "state": row.state,
                    **({"goal": row.goal} if row.goal else {}),
                    **(
                        {"recent_steps": await self._recent_steps(session, row.id)}
                        if row.readable
                        else {}
                    ),
                }
            )
        return found

    @staticmethod
    def _private(lease: WorkLease) -> ColumnElement[bool]:
        return (
            select(CanonicalConversationModel.id)
            .where(
                CanonicalConversationModel.id == lease.conversation_id,
                CanonicalConversationModel.kind == "private",
            )
            .exists()
        )

    async def _name_requests(
        self,
        session: AsyncSession,
        lease: WorkLease,
        source: WorkSource,
        items: Collection[dict[str, Any]],
    ) -> None:
        """Quote the request of an unnamed Work where its words were said, or to its author."""
        unnamed = [
            item["work_id"] for item in items if not (item.get("goal") or item.get("goal_excerpt"))
        ]
        if not unnamed:
            return
        texts = await request_texts(
            session,
            unnamed,
            or_(
                work.c.conversation_id == lease.conversation_id,
                and_(
                    self._private(lease),
                    same_person_condition(
                        source_scope_column("actor_person_id"), source.actor_person_id
                    ),
                ),
            ),
            characters=PROMPT_GOAL_CHARACTERS,
        )
        for item in items:
            if item["work_id"] in texts:
                item["request"] = texts[item["work_id"]]

    @staticmethod
    async def _recent_steps(session: AsyncSession, work_id: str) -> list[dict[str, Any]]:
        steps = (
            (
                await session.execute(
                    select(effects)
                    .where(effects.c.work_id == work_id)
                    .order_by(effects.c.updated.desc(), effects.c.effect_key.desc())
                    .limit(PROMPT_RECENT_STEPS)
                )
            )
            .mappings()
            .all()
        )
        return [
            {
                key: value
                for key, value in historical_evidence(
                    json.loads(step["receipt_json"]), state=step["state"], kind=step["kind"]
                ).items()
                if key in PROMPT_STEP_FIELDS
            }
            for step in steps
        ]

    @staticmethod
    def _recent_ranges(lease: WorkLease, source: WorkSource) -> Any:
        """Walk distinct index prefixes, including NULL, without listing origins."""
        actor = source.actor_person_id
        ids = (same_person_ids(actor) if actor else select(literal(actor).label("id"))).cte()
        origin = source_scope_column("origin")
        owner = source_scope_column("actor_person_id")

        def next_origin(identity: Any, after: Any = None) -> Any:
            query = (
                select(func.min(origin))
                .select_from(work)
                .where(
                    work.c.conversation_id == lease.conversation_id,
                    work.c.generation == lease.generation,
                    owner.is_(identity),
                )
            )
            if after is not None:
                query = query.where(origin > after)
            return query.correlate_except(work).scalar_subquery()

        # Unary + drops the Person column's TEXT affinity without converting
        # values. Otherwise SQLite cannot seek the JSON expression index.
        key: UnaryExpression[Any] = UnaryExpression(ids.c.id, operator=custom_op("+"))
        ranges = select(key.label("actor"), next_origin(key).label("origin")).cte(recursive=True)
        # MIN returns NULL once at the end, also visiting old missing origins.
        return ranges.union_all(
            select(ranges.c.actor, next_origin(ranges.c.actor, ranges.c.origin)).where(
                ranges.c.origin.is_not(None)
            )
        )

    async def recent(
        self, session: AsyncSession, lease: WorkLease, source: WorkSource
    ) -> dict[str, Any]:
        """Latest goal and latest steps share one snapshot and authorization.

        Keep a single bounded page of steps, always on its real owner. If the
        newest execution has no goal, also show the last actual goal by ID.
        """
        ranges = self._recent_ranges(lease, source)
        order = work.c.updated.desc(), work.c.id.desc()
        # Keep all scope and subtree checks inside each seek, before LIMIT.
        candidates = (
            self._scoped(
                select(work.c.id),
                lease,
                source,
                local=True,
                # The original IDs of this person and each actual origin are
                # already the driving keys. No second root lookup per Work.
                scope_fields=tuple(
                    key for key in SOURCE_SCOPE_FIELDS if key not in ("origin", "actor_person_id")
                ),
            )
            .where(
                source_scope_column("actor_person_id").is_(ranges.c.actor),
                source_scope_column("origin").is_(ranges.c.origin),
            )
            .order_by(*order)
            .limit(1)
            .correlate(ranges)
        )

        def latest(query: Select[Any]) -> Select[Any]:
            winners = select(query.scalar_subquery()).select_from(ranges)
            return (
                select(
                    work.c.id.label("work_id"),
                    func.substr(work.c.goal, 1, PROMPT_GOAL_CHARACTERS).label("goal_excerpt"),
                    (func.length(work.c.goal) <= PROMPT_GOAL_CHARACTERS).label("goal_complete"),
                    work.c.state,
                )
                .where(work.c.id.in_(winners))
                .order_by(*order)
                .limit(1)
            )

        row = (await session.execute(latest(candidates))).mappings().first()
        if row is None:
            return {}
        named = (
            row
            if row["goal_excerpt"]
            else (await session.execute(latest(candidates.where(NAMED_GOAL)))).mappings().first()
        )
        execution = {"work_id": row["work_id"], "state": row["state"]}
        if row is not named:
            await self._name_requests(session, lease, source, [execution])
        steps = await self._recent_steps(session, row["work_id"])
        result = {}
        if named is not None:
            goal = dict(named)
            await _failure_evidence(session, goal)
            if goal["goal_complete"]:
                goal.pop("goal_complete")
            result["recent_work"] = goal
        if row is named:
            recent = result["recent_work"]
        else:
            recent = execution
            await _failure_evidence(session, recent)
            result["recent_execution"] = recent
        recent["recent_steps"] = steps
        return result

    @staticmethod
    def _cursor(cursor: str) -> tuple[float, str]:
        try:
            if type(cursor) is not str or len(cursor) > 256:
                raise ValueError
            updated, identity = cursor.split(":", 1)
            stamp = float(updated)
            if not math.isfinite(stamp) or stamp < 0 or str(UUID(identity)) != identity:
                raise ValueError
            return stamp, identity
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("invalid_work_query_cursor") from exc

    async def list(
        self,
        lease: WorkLease,
        source: WorkSource,
        *,
        limit: int = 8,
        status: str = "active",
        cursor: str | None = None,
        parent_work_id: str | None = None,
    ) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("invalid_work_query_limit")
        if status not in {"active", "terminal", "all"}:
            raise ValueError("invalid_work_query_status")
        query = self._query(lease, source, include_workers=parent_work_id is not None)
        if parent_work_id is not None:
            query = query.where(work.c.parent_work_id == parent_work_id)
        else:
            # Unnamed failures, waits and live work remain discoverable.
            query = query.where(
                or_(work.c.goal != "", work.c.state.not_in(("completed", "cancelled")))
            )
        child = work.alias("task_child")
        query = query.add_columns(
            select(child.c.id)
            .where(child.c.parent_work_id == work.c.id)
            .exists()
            .label("has_children")
        )
        if cursor is not None:
            updated, identity = self._cursor(cursor)
            query = query.where(tuple_(work.c.updated, work.c.id) < (updated, identity))
        async with self.repository.database.read_session() as session:
            # Different status pages share one read snapshot. Taking
            # at most N+1 from each disjoint state preserves the exact global
            # top N without sorting every historical row matching an IN list.
            candidates = (None,) if status == "all" else work_statuses(status)
            rows: list[dict[str, Any]] = []
            for state in candidates:
                page = query if state is None else query.where(work.c.state == state)
                result = await session.execute(
                    page.order_by(work.c.updated.desc(), work.c.id.desc()).limit(limit + 1)
                )
                rows.extend(dict(row) for row in result.mappings().all())
            rows.sort(key=lambda row: (row["updated_at"], row["work_id"]), reverse=True)
            items = rows[:limit]
            await self._name_requests(session, lease, source, items)
            if parent_work_id is not None and items:
                from yuki.external_agents.progress import progress

                ids = [row["work_id"] for row in items]
                # State, result references and reports belong to one read snapshot.
                # Directory visibility alone grants no access to either executor.
                reports = await progress(
                    session,
                    self.native_access(source).where(work.c.id.in_(ids)),
                    limit=1,
                    directory=True,
                )
                reports.update(await self.worker_progress(session, lease, source, ids, limit=1))
                for item in items:
                    item["progress"] = reports.get(item["work_id"], {})
                    item["progress"].pop("next_cursor", None)
                await self._published_results(session, lease, source, items)
        next_cursor = None
        if len(rows) > limit:
            last = items[-1]
            next_cursor = f"{last['updated_at']}:{last['work_id']}"
        return {"works": items, "next_cursor": next_cursor}
