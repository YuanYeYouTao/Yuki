"""Person-authorized views and inputs on the original durable Work."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, TypedDict
from uuid import uuid4

from sqlalchemy import and_, func, literal_column, or_, select, tuple_, union, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.authority.json_types import JsonValue
from yuki.client_api.agent_target import (
    AgentTarget,
    authorize_target,
    input_content,
    stored_target,
    target_record,
    target_segments,
)
from yuki.client_api.agent_target import (
    input_payload as agent_request_payload,
)
from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.client_api.identity import ClientIdentityService, ClientPrincipal, fingerprint
from yuki.client_api.pagination import cursor, decode_cursor
from yuki.client_api.work_projection import (
    public_step,
    step_operation,
    step_position,
    steps_token,
    wait_view,
    wait_views,
)
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
)
from yuki.external_agents.answers import original_answer, settlement
from yuki.external_agents.db_models import (
    AgentEventModel,
    AgentInstanceModel,
    AgentOperationModel,
)
from yuki.external_agents.delegation import Delegations, executor_of
from yuki.gateway.providers.app.ingress import AppGateway
from yuki.identity.canonical_uow import InboundPreparation
from yuki.identity.db_models import IdentityBindingModel, PresenceModel, SpaceBindingModel
from yuki.identity.ingress import IngressPreAdmit
from yuki.identity.person_identity import person_family_condition, same_person_id
from yuki.identity.person_state import ObservationChanged
from yuki.persistence.commit_hints import mark_change, scope_commit
from yuki.persistence.database import write_failure_committed
from yuki.persistence.history_search import prepare_terms
from yuki.persistence.models import ChatEventModel
from yuki.runtime.subagent_schema import children as executor_records
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_management import WorkManagementError, manage_work
from yuki.runtime.work_notifications import mark_works, work_readers
from yuki.runtime.work_queries import request_texts
from yuki.runtime.work_query_schema import root_actor_column, work_statuses
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_reply_receipts import temporary_answers
from yuki.runtime.work_repository import TERMINAL, WorkLease, WorkRepository, encode_json
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_source import WorkSource, parse_work_source
from yuki.social.db_models import SocialOperationModel

if TYPE_CHECKING:
    from yuki.external_agents.service import ExternalAgentService

logger = logging.getLogger(__name__)


def _values(values: Iterable[Any]) -> Any:
    requested = func.json_each(json.dumps(tuple(dict.fromkeys(values)))).table_valued("value")
    return select(requested.c.value)


def shown_goal(goal: str, request: str | None) -> dict[str, str | None]:
    """An unnamed Work is titled by its request; goal_source keeps the two apart."""
    if goal:
        return {"goal": goal, "goal_source": "goal"}
    return {"goal": request or "", "goal_source": "request" if request else None}


def _audiences(person_id: str) -> tuple[Any, Any]:
    return (
        person_family_condition(root_actor_column(), person_id),
        and_(
            CanonicalConversationModel.kind == "private",
            person_family_condition(CanonicalConversationModel.person_id, person_id),
        ),
    )


def work_access(person_id: str) -> Any:
    return or_(*_audiences(person_id))


def _visible_works(person_id: str) -> Any:
    return (
        select(work)
        .join(CanonicalConversationModel, CanonicalConversationModel.id == work.c.conversation_id)
        .where(work_access(person_id))
    )


def _roots(person_id: str) -> Any:
    # Nearly every Work is a root. Keep SQLite on the ordered state index.
    return _visible_works(person_id).where(func.likely(work.c.parent_work_id.is_(None)))


def _states(group: str) -> tuple[str, ...]:
    return work_statuses("terminal" if group == "ended" else "active")


def root_work_query(
    person_id: str, group: str = "active", *, identities: set[str] | None = None
) -> Any:
    states = work.c.state.in_(_states(group))
    if identities is not None:
        return _roots(person_id).where(states, work.c.id.in_(identities))
    if group == "ended":
        # Preserve the ordered state/updated range for history and recent failures.
        return _roots(person_id).where(states)
    # OR across the join scans every active Work. Drive the two indexed lookups
    # independently. IN retains a root once even when both audiences include it.
    actor, private = _audiences(person_id)
    entries = select(CanonicalConversationModel.id).where(private)
    ids = select(work.c.id).where(states)
    candidates = union_all(
        ids.where(func.likely(work.c.parent_work_id.is_(None)), actor),
        ids.where(
            func.likely(work.c.parent_work_id.is_(None)), work.c.conversation_id.in_(entries)
        ),
    )
    return select(work).where(work.c.id.in_(candidates))


async def personal_work(session: AsyncSession, person_id: str, identity: str) -> dict[str, Any]:
    query = _visible_works(person_id).where(work.c.id == identity)
    row = (await session.execute(query)).mappings().first()
    if row is None:
        raise ClientError("not_found")
    return dict(row)


async def _input_work(session: AsyncSession, person_id: str, identity: str) -> dict[str, Any]:
    """Select the original input owner without decoding the Work's private source."""
    row = (
        (
            await session.execute(
                select(work.c.id, work.c.conversation_id, work.c.generation, work.c.state)
                .join(
                    CanonicalConversationModel,
                    CanonicalConversationModel.id == work.c.conversation_id,
                )
                .where(
                    work.c.id == identity,
                    person_family_condition(
                        func.json_extract(work.c.source_json, "$.actor_person_id"), person_id
                    ),
                )
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise ClientError("not_found")
    return dict(row)


async def input_result(
    session: AsyncSession,
    principal: ClientPrincipal,
    target: str,
    result: dict[str, Any],
    request_id: str,
    bound: str,
) -> None:
    event = await session.get(ChatEventModel, result["event_id"])
    mailbox = (
        (
            await session.execute(
                select(inputs).where(
                    inputs.c.id == result["input_id"],
                    inputs.c.work_id == target,
                    inputs.c.event_id == result["event_id"],
                )
            )
        )
        .mappings()
        .first()
    )
    if (
        event is None
        or mailbox is None
        or not event.author_person_id
        or not await same_person_id(session, event.author_person_id, principal.person_id)
        or event.canonical_conversation_id != principal.conversation_id
        or event.origin != "work_input"
        or event.direction != "inbound"
        or event.suppression_status != "keeper"
        or event.origin_key != principal.message_key(request_id)
        or mailbox["source_key"] != f"client-input:{principal.message_key(request_id)}"
        or fingerprint(
            "client.work_input",
            target,
            agent_request_payload(
                json.loads(event.segments_json)[0]["data"]["text"].strip(),
                stored_target(json.loads(event.segments_json)),
            ),
        )
        != bound
    ):
        raise ClientError("not_found")
    payload = json.loads(mailbox["payload_json"])
    device = (
        await session.get(ClientDeviceModel, payload.get("device_id"))
        if payload.get("device_id")
        else None
    )
    if (
        payload.get("text") != event.content
        or payload.get("origin") != "client_input"
        or payload.get("source_conversation_id") != event.canonical_conversation_id
        or device is None
        or not await same_person_id(session, device.person_id, principal.person_id)
    ):
        raise ClientError("not_found")


class _EventWorks(TypedDict):
    work_ids: list[str]
    work_card_revisions: dict[str, int]


class ClientWorks:
    def __init__(
        self,
        identity: ClientIdentityService,
        gateway: AppGateway | Mapping[str, AppGateway],
        *,
        external_agents: ExternalAgentService | None,
        computer: Any = None,
    ) -> None:
        self.identity = identity
        self.external_agents = external_agents
        self.gateways = dict(gateway) if isinstance(gateway, Mapping) else {"app": gateway}
        self.database = identity.database
        self.repository = WorkRepository(self.database)
        self.computer = computer

    async def linked_for_events(
        self,
        session: AsyncSession,
        person_id: str,
        event_ids: Iterable[int],
    ) -> dict[int, _EventWorks]:
        ids = tuple(event_ids)
        if not ids:
            return {}
        trigger = func.json_extract(work.c.source_json, literal_column("'$.trigger_event_id'"))
        domain = func.json_extract(
            effects.c.receipt_json, literal_column("'$.invocation.original_domain_ref'")
        )
        delivered = (
            select(SocialOperationModel.id, SocialOperationModel.event_id)
            .join(ChatEventModel, ChatEventModel.id == SocialOperationModel.event_id)
            .where(
                ChatEventModel.id.in_(_values(ids)),
                ChatEventModel.direction == "outbound",
                ChatEventModel.author_kind == "yuki",
                ChatEventModel.suppression_status == "keeper",
                SocialOperationModel.status == "succeeded",
            )
            .subquery("page_delivered_operations")
        )
        links = union(
            select(trigger.label("event_id"), work.c.id.label("work_id")).where(
                trigger.in_(_values(ids))
            ),
            select(delivered.c.event_id, deliveries.c.work_id).join(
                deliveries, deliveries.c.id == delivered.c.id
            ),
            select(delivered.c.event_id, effects.c.work_id).join(
                effects, domain == "social:" + delivered.c.id
            ),
        ).subquery("page_work_links")
        rows = await session.execute(
            select(
                links.c.event_id,
                work.c.id,
                work.c.revision,
                func.json_extract(work.c.checkpoint_json, "$.admission"),
            )
            .join(work, work.c.id == links.c.work_id)
            .join(
                CanonicalConversationModel, CanonicalConversationModel.id == work.c.conversation_id
            )
            .where(work_access(person_id))
            .order_by(links.c.event_id, work.c.created, work.c.id)
        )
        linked = rows.all()
        answers = await temporary_answers(session, (item[1] for item in linked))
        result: dict[int, _EventWorks] = {
            identity: {"work_ids": [], "work_card_revisions": {}} for identity in ids
        }
        for event_id, work_id, revision, admission in linked:
            if event_id not in answers:
                result[event_id]["work_ids"].append(work_id)
                # The message itself represents its implicit Host execution in chat.
                if admission != "host_execution":
                    result[event_id]["work_card_revisions"][work_id] = revision
        return result

    @staticmethod
    async def _origins(
        session: AsyncSession, rows: list[dict[str, Any]]
    ) -> tuple[dict[str, dict[str, Any]], dict[str, WorkSource]]:
        sources = {row["id"]: parse_work_source(row["source_json"]) for row in rows}
        conversations = {
            row.id: row
            for row in await session.scalars(
                select(CanonicalConversationModel).where(
                    CanonicalConversationModel.id.in_(
                        _values(row["conversation_id"] for row in rows)
                    )
                )
            )
        }
        presences = {
            row.id: row
            for row in await session.scalars(
                select(PresenceModel).where(
                    PresenceModel.id.in_(
                        _values(
                            source.presence_id for source in sources.values() if source.presence_id
                        )
                    )
                )
            )
        }
        bindings = {
            row.id: row
            for row in await session.scalars(
                select(IdentityBindingModel).where(
                    IdentityBindingModel.id.in_(
                        _values(
                            row.identity_binding_id
                            for row in conversations.values()
                            if row.identity_binding_id
                        )
                    )
                )
            )
        }
        space_bindings: dict[str | None, SpaceBindingModel] = {
            row.id: row
            for row in await session.scalars(
                select(SpaceBindingModel).where(
                    SpaceBindingModel.id.in_(
                        _values(
                            row.space_binding_id
                            for row in conversations.values()
                            if row.space_binding_id
                        )
                    )
                )
            )
        }
        origins = {}
        for row in rows:
            conversation = conversations[row["conversation_id"]]
            source = sources[row["id"]]
            presence = presences.get(source.presence_id) if source.presence_id else None
            binding: IdentityBindingModel | SpaceBindingModel | None = (
                bindings.get(conversation.identity_binding_id)
                if conversation.identity_binding_id
                else None
            )
            if conversation.kind == "space":
                binding = space_bindings.get(conversation.space_binding_id)
            origins[row["id"]] = {
                "conversation_id": conversation.id,
                "kind": conversation.kind,
                "binding_id": binding.id if binding else None,
                "platform": presence.platform
                if presence
                else binding.platform
                if binding
                else None,
                "display_name": binding.display_name if binding else "",
                "space_id": conversation.space_id,
            }
        return origins, sources

    @staticmethod
    async def _roots(session: AsyncSession, ids: tuple[str, ...]) -> dict[str, str]:
        lineage = (
            select(work.c.id.label("origin"), work.c.id, work.c.parent_work_id)
            .where(work.c.id.in_(_values(ids)))
            .cte("client_work_ancestors", recursive=True)
        )
        parent = work.alias("client_parent")
        lineage = lineage.union_all(
            select(lineage.c.origin, parent.c.id, parent.c.parent_work_id).join(
                parent, parent.c.id == lineage.c.parent_work_id
            )
        )
        return {
            str(row[0]): str(row[1])
            for row in (
                await session.execute(
                    select(lineage.c.origin, lineage.c.id).where(lineage.c.parent_work_id.is_(None))
                )
            ).all()
        }

    @staticmethod
    async def _results(
        session: AsyncSession, ids: tuple[str, ...]
    ) -> dict[str, dict[int, dict[str, Any]]]:
        domain = func.json_extract(
            effects.c.receipt_json, literal_column("'$.invocation.original_domain_ref'")
        )
        links = union(
            select(deliveries.c.work_id, deliveries.c.id.label("operation_id")).where(
                deliveries.c.work_id.in_(_values(ids))
            ),
            select(effects.c.work_id, func.substr(domain, 8).label("operation_id")).where(
                effects.c.work_id.in_(_values(ids)), domain.like("social:%")
            ),
        ).subquery("client_work_social")
        result_rows = (
            await session.execute(
                select(
                    links.c.work_id,
                    ChatEventModel.id,
                    ChatEventModel.canonical_conversation_id,
                    ChatEventModel.content,
                    ChatEventModel.segments_json,
                )
                .select_from(links)
                .join(SocialOperationModel, SocialOperationModel.id == links.c.operation_id)
                .join(ChatEventModel, ChatEventModel.id == SocialOperationModel.event_id)
                .where(
                    SocialOperationModel.status == "succeeded",
                    ChatEventModel.direction == "outbound",
                    ChatEventModel.author_kind == "yuki",
                    ChatEventModel.suppression_status == "keeper",
                )
                .order_by(ChatEventModel.id)
            )
        ).all()
        results: dict[str, dict[int, dict[str, Any]]] = {}
        answers = await temporary_answers(session, ids)
        for event in result_rows:
            if event.id in answers:
                continue
            results.setdefault(event.work_id, {})[event.id] = {
                "event_id": event.id,
                "conversation_id": event.canonical_conversation_id,
                "text": event.content,
                "artifacts": [
                    part["data"]
                    for part in json.loads(event.segments_json)
                    if isinstance(part.get("data"), dict) and part["data"].get("artifact_id")
                ],
            }
        return results

    async def event_cards(
        self, session: AsyncSession, linked: dict[int, _EventWorks]
    ) -> dict[str, dict[str, Any]]:
        """Only the already authorized, displayed works on this page, in its read snapshot."""
        ids = tuple(
            dict.fromkeys(key for item in linked.values() for key in item["work_card_revisions"])
        )
        if not ids:
            return {}
        rows = [
            dict(row)
            for row in (
                await session.execute(
                    select(
                        work.c.id,
                        work.c.conversation_id,
                        work.c.state,
                        work.c.revision,
                        work.c.goal,
                        work.c.updated,
                        work.c.source_json,
                    ).where(work.c.id.in_(_values(ids)))
                )
            ).mappings()
        ]
        origins, _ = await self._origins(session, rows)
        roots = await self._roots(session, ids)
        results = await self._results(session, ids)
        titles = await request_texts(session, [row["id"] for row in rows if not row["goal"]])
        delegations = await Delegations(self.database).cards(session, ids)
        waiting = await wait_views(session, ids, self.computer.run_kind if self.computer else None)
        cards = {}
        for row in rows:
            identity = row["id"]
            delivered = results.get(identity, {})
            cards[identity] = {
                "work_id": identity,
                "root_id": roots[identity],
                "state": row["state"],
                "revision": row["revision"],
                "goal": shown_goal(row["goal"], titles.get(identity))["goal"],
                "updated_at": row["updated"],
                "source": origins[identity],
                "wait": waiting.get(identity),
                "delegation_state": delegations.get(identity, {}).get("state"),
                "question": next(reversed(delivered.values()))["text"]
                if row["state"] == "waiting_user" and delivered
                else None,
                "artifacts": [
                    {
                        key: item[key]
                        for key in ("artifact_id", "version", "filename", "name")
                        if key in item
                    }
                    for result in delivered.values()
                    for item in result["artifacts"]
                    if item.get("version")
                ],
            }
        return cards

    async def public_many(
        self, session: AsyncSession, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if not rows:
            return []
        ids = tuple(row["id"] for row in rows)
        origins, sources = await self._origins(session, rows)
        roots = await self._roots(session, ids)
        results = await self._results(session, ids)
        titles = await request_texts(session, ids, characters=240)
        from yuki.runtime.work_moves import move_view, moves

        location_rows = (
            await session.execute(
                select(moves, CanonicalConversationModel, IdentityBindingModel)
                .join_from(
                    moves,
                    work,
                    work.c.id == moves.c.work_id,
                )
                .join_from(
                    moves,
                    CanonicalConversationModel,
                    CanonicalConversationModel.id == moves.c.conversation_id,
                )
                .outerjoin_from(
                    CanonicalConversationModel,
                    IdentityBindingModel,
                    CanonicalConversationModel.identity_binding_id == IdentityBindingModel.id,
                )
                .where(
                    moves.c.work_id.in_(_values(roots.values())),
                    moves.c.id == func.json_extract(work.c.checkpoint_json, "$.move_id"),
                )
            )
        ).mappings()
        locations = {item["work_id"]: item for item in location_rows}
        root_budgets = {
            row["root_id"]: row
            for row in (
                await session.execute(
                    select(budgets).where(budgets.c.root_id.in_(_values(roots.values())))
                )
            ).mappings()
        }
        children = {
            str(row[0]): int(row[1])
            for row in (
                await session.execute(
                    select(work.c.parent_work_id, func.count())
                    .where(work.c.parent_work_id.in_(_values(ids)))
                    .group_by(work.c.parent_work_id)
                )
            ).all()
        }
        step_counts = {
            row[0]: (row[1], f"{row[1]}:{row[2]}")
            for row in await session.execute(
                select(effects.c.work_id, func.count(), func.max(effects.c.updated))
                .where(effects.c.work_id.in_(_values(ids)), effects.c.kind == "tool")
                .group_by(effects.c.work_id)
            )
        }
        cards = await Delegations(self.database).cards(session, ids)
        projections = []
        for row in rows:
            origin = origins[row["id"]]
            source = sources[row["id"]]
            root = roots[row["id"]]
            budget = root_budgets.get(root)
            delivered = list(results.get(row["id"], {}).values())
            projection = {
                "work_id": row["id"],
                "conversation_id": row["conversation_id"],
                "generation": row["generation"],
                "state": row["state"],
                "revision": row["revision"],
                **shown_goal(row["goal"][:240], titles.get(row["id"])),
                "trigger_event_id": source.trigger_event_id,
                # How the Work was admitted, when recorded: "host_execution" is the Host's own
                # admission of a private request's tool execution.
                "admission": json.loads(row["checkpoint_json"]).get("admission"),
                "reason": row["reason"],
                "step_count": step_counts.get(row["id"], (0, "0:0"))[0],
                "steps_token": step_counts.get(row["id"], (0, "0:0"))[1],
                "source": origin,
                "result_delivery": origin,
                "waiting_kind": "user"
                if row["state"] == "waiting_user"
                else "external"
                if row["state"] == "waiting_external"
                else None,
                "waiting_question": delivered[-1]
                if row["state"] == "waiting_user" and delivered
                else None,
                "child_count": children.get(row["id"], 0),
                "budget": {
                    "root_id": root,
                    "models": budget["models"] if budget else row["model_requests"],
                    "model_limit": budget["model_limit"] if budget else None,
                    "tools": budget["tools"] if budget else row["tool_calls"],
                    "tool_limit": budget["tool_limit"] if budget else None,
                },
                "results": delivered,
                "updated_at": row["updated"],
            }
            if root in locations:
                chosen = locations[root]
                projection["move"] = move_view(chosen)
                entry = chosen[CanonicalConversationModel]
                target_binding = chosen[IdentityBindingModel]
                projection["result_delivery"] = {
                    "conversation_id": entry.id,
                    "kind": entry.kind,
                    "binding_id": entry.identity_binding_id,
                    "platform": target_binding.platform if target_binding else None,
                    "display_name": target_binding.display_name if target_binding else "",
                    "space_id": None,
                }
            if self.computer is not None:
                projection["help_requested"] = self.computer.help_for(row["id"])
            projection["parent_work_id"] = row["parent_work_id"]
            if row["id"] in cards:
                projection["delegation"] = cards[row["id"]]
            projections.append(projection)
        return projections

    async def delegations(
        self, principal: ClientPrincipal, group: str = "active"
    ) -> dict[str, Any]:
        """Every delegation and observation of this person, across all their devices."""
        async with self.database.read_session() as session:
            principal = await self.identity.require_principal(session, principal)
            query = (
                _visible_works(principal.person_id)
                .join(executor_records, executor_records.c.work_id == work.c.id)
                .where(
                    executor_records.c.executor_json.is_not(None),
                    work.c.state.not_in(TERMINAL)
                    if group == "active"
                    else work.c.state.in_(TERMINAL),
                )
                .order_by(work.c.updated.desc(), work.c.id)
                .limit(200)
            )
            rows = [dict(row) for row in (await session.execute(query)).mappings()]
            return {"delegations": await self.public_many(session, rows)}

    async def answer_receipt(
        self, principal: ClientPrincipal, identity: str, permission_id: str, request_id: str
    ) -> dict[str, str]:
        async with self.database.read_session() as session:
            current = await self.identity.require_principal(session, principal)
            await personal_work(session, current.person_id, identity)
            return await original_answer(
                session,
                current.person_id,
                f"client-answer:{current.device_id}:{request_id}",
                permission_id,
                work_id=identity,
            )

    async def answer(  # noqa: C901
        self,
        principal: ClientPrincipal,
        identity: str,
        permission_id: str,
        request_id: str,
        option_id: str | None,
        response: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """The device's person answers a native request directly (Q2): no Main, no model.

        The answer is the same original respond registration Yuki would make; the
        connector consumes a native request once, so whoever answers first wins.
        """
        service = self.external_agents
        if service is None:
            raise ClientError("unavailable")
        async with self.database.read_session() as session:
            principal = await self.identity.require_principal(session, principal)
            await personal_work(session, principal.person_id, identity)
            executor = await executor_of(session, identity)
            try:
                event = await session.get(AgentEventModel, int(permission_id))
            except ValueError:
                event = None
            operation = (
                await session.get(AgentOperationModel, event.operation_id)
                if event is not None and event.operation_id is not None
                else None
            )
        unowned = None
        if executor is not None and event is not None and event.operation_id is None:
            from yuki.external_agents.subtasks import unowned_session

            unowned = await unowned_session(self.database, identity, event)
        if (
            executor is None
            or event is None
            or (unowned is None and (operation is None or operation.work_id != identity))
        ):
            raise ClientError("not_found")
        if executor["relationship"] == "observe":
            # Observation never answers, not even for the person: handle it in the terminal.
            raise ClientError("observe_only")
        payload = json.loads(event.payload_json).get("payload") or {}
        # A wait no operation received is answered on its session, deny only (the
        # service enforces it); an owned request on its original operation.
        native: dict[str, Any] = {"action": "respond", "permission_id": permission_id}
        if unowned is not None:
            native["session_id"] = unowned
        else:
            assert operation is not None
            native["operation_id"] = operation.id
        if response is not None:
            native["response"] = response
        elif option_id is not None:
            native["option_id"] = option_id
        else:
            raise ClientError("validation_error")
        request = f"client-answer:{principal.device_id}:{request_id}"
        try:
            result = await service.execute(
                native,
                request,
                principal.person_id,
                provenance={
                    "origin": "client_api",
                    "answered_via": "desktop",
                    "answer_event_id": permission_id,
                    **({"unowned_work_id": identity} if unowned is not None else {}),
                    "answer_request": {"kind": event.kind, "tool": payload.get("tool")},
                },
                owner_work_id=None if unowned is not None else identity,
            )
        except ValueError as error:
            raise ClientError(getattr(error, "code", None) or str(error)) from error
        refusal = result.get("error")
        if refusal and result.get("executed") is False:
            # Nothing was written to the device; no operation exists to report.
            raise ClientError(str(refusal.get("code") if isinstance(refusal, dict) else refusal))
        return {
            "work_id": identity,
            "permission_id": permission_id,
            "operation_id": str(result.get("operation_id", request)),
            "status": str(result.get("status", "unknown")),
            "settlement": settlement(result),
            "replay": False,
        }

    async def get(self, principal: ClientPrincipal, identity: str) -> dict[str, Any]:
        async with self.database.read_session() as session:
            principal = await self.identity.require_principal(session, principal)
            row = await personal_work(session, principal.person_id, identity)
            result = (await self.public_many(session, [row]))[0]
            result.update(
                shown_goal(row["goal"], (await request_texts(session, [identity])).get(identity)),
                wait=await wait_view(
                    session, identity, self.computer.run_kind if self.computer else None
                ),
            )
            return result

    async def list(
        self, principal: ClientPrincipal, group: str, origin: str, before: str | None, limit: int
    ) -> dict[str, Any]:
        if (
            group not in {"active", "ended"}
            or origin not in {"all", "this_entry", "other"}
            or limit < 1
        ):
            raise ClientError("validation_error")
        async with self.database.read_session() as session:
            current = await self.identity.require_principal(session, principal)
            query = _roots(current.person_id)
            if origin != "all":
                query = query.where(
                    work.c.conversation_id == current.conversation_id
                    if origin == "this_entry"
                    else work.c.conversation_id != current.conversation_id
                )
            if before:
                value = decode_cursor(before)
                if (
                    not isinstance(value, list)
                    or len(value) != 2
                    or type(value[0]) not in (float, int)
                    or not math.isfinite(value[0])
                    or not isinstance(value[1], str)
                ):
                    raise ClientError("validation_error")
                query = query.where(tuple_(work.c.updated, work.c.id) < tuple(value))
            # Merge disjoint ordered state ranges so the cursor and page limit
            # can stop the read without sorting all older Works.
            states = _states(group)
            roots = union_all(*(query.where(work.c.state == state) for state in states)).subquery()
            page = (
                select(roots).order_by(roots.c.updated.desc(), roots.c.id.desc()).limit(limit + 1)
            )
            rows = (await session.execute(page)).mappings().all()
            selected = rows[:limit]
            return {
                "works": await self.public_many(session, [dict(row) for row in selected]),
                "next_before": cursor([selected[-1]["updated"], selected[-1]["id"]])
                if len(rows) > limit
                else None,
            }

    async def steps(
        self, principal: ClientPrincipal, identity: str, after: str | None, limit: int
    ) -> dict[str, Any]:
        if limit < 1:
            raise ClientError("validation_error")
        async with self.database.read_session() as session:
            current = await self.identity.require_principal(session, principal)
            row = await personal_work(session, current.person_id, identity)
            # An opaque presentation ID is not a capability. Resource ACL remains above.
            namespace = identity.encode()
            query = select(effects).where(effects.c.work_id == identity, effects.c.kind == "tool")
            if after:
                created, key = await step_position(session, identity, after, namespace)
                query = query.where(
                    tuple_(effects.c.created, effects.c.effect_key) > (created, key)
                )
            rows = list(
                (
                    await session.execute(
                        query.order_by(effects.c.created, effects.c.effect_key).limit(limit + 1)
                    )
                ).mappings()
            )
            selected = rows[:limit]
            children = (
                await session.execute(
                    select(work.c.id, work.c.goal, work.c.state, work.c.revision)
                    .where(work.c.parent_work_id == identity)
                    .order_by(work.c.created, work.c.id)
                )
            ).mappings()
            _, token = await steps_token(session, identity)
            # Reading a Work does not grant its agent operations: a reference is shown
            # only for operations of a computer that belongs to the viewer's person.
            referenced = {
                operation
                for item in selected
                if (operation := step_operation(json.loads(item["receipt_json"]))) is not None
            }
            readable = (
                frozenset(
                    await session.scalars(
                        select(AgentOperationModel.id)
                        .join(
                            AgentInstanceModel,
                            AgentInstanceModel.id == AgentOperationModel.instance_id,
                        )
                        .join(
                            ClientDeviceModel, ClientDeviceModel.id == AgentInstanceModel.device_id
                        )
                        .where(
                            AgentOperationModel.id.in_(_values(referenced)),
                            person_family_condition(ClientDeviceModel.person_id, current.person_id),
                        )
                    )
                )
                if referenced
                else frozenset()
            )
            return {
                "steps": [public_step(item, namespace, readable) for item in selected],
                "next_after": cursor(
                    [selected[-1]["created"], public_step(selected[-1], namespace)["step_id"]]
                )
                if len(rows) > limit
                else None,
                "children": [
                    {
                        "work_id": item["id"],
                        "goal": item["goal"],
                        "state": item["state"],
                        "revision": item["revision"],
                    }
                    for item in children
                ],
                "wait": await wait_view(
                    session, identity, self.computer.run_kind if self.computer else None
                ),
                "steps_token": token,
                "work_revision": row["revision"],
            }

    async def _record(
        self,
        session: AsyncSession,
        principal: ClientPrincipal,
        request_id: str,
        operation: str,
        target: str,
        bound: str,
        result: dict[str, JsonValue],
        *,
        resource: str,
        problem: str | None = None,
    ) -> None:
        await self.identity.receipts.record_personal_command(
            session,
            principal_id=principal.device_id,
            principal_kind="device",
            person_id=principal.person_id,
            request_id=request_id,
            operation=operation,
            operation_ref=target,
            payload_hash=bound,
            resource_id=resource,
            result=result,
            problem_code=problem,
            request_person_id=principal.request_person_id,
            request_conversation_id=principal.request_conversation_id,
        )

    async def _replay_input(
        self,
        session: AsyncSession,
        principal: ClientPrincipal,
        identity: str,
        request_id: str,
        bound: str,
    ) -> dict[str, Any] | None:
        previous = await self.identity.replay(
            session, principal.device_id, request_id, bound, principal=principal
        )
        if previous is not None:
            await input_result(session, principal, identity, previous, request_id, bound)
        return previous

    async def submit(  # noqa: C901, PLR0912
        self,
        principal: ClientPrincipal,
        identity: str,
        request_id: str,
        body: str,
        agent_target: AgentTarget | None = None,
    ) -> dict[str, Any]:
        body = body.strip()
        if not body and agent_target is None:
            raise ClientError("validation_error")
        operation = "client.work_input"
        bound = fingerprint(operation, identity, agent_request_payload(body, agent_target))
        original_body = body
        # Rendered from the original operation's record; authorization of a new
        # input happens below, after a replay of the original request is answered.
        body = input_content(body, agent_target, await target_record(self.database, agent_target))
        canonical_event_id = str(uuid4())
        while True:
            lease = None
            outcome: dict[str, Any] | ClientError | None = None
            try:
                async with self.database.read_session() as reader:
                    principal = await self.identity.require_principal(reader, principal)
                    row = await _input_work(reader, principal.person_id, identity)
                    previous = await self._replay_input(
                        reader, principal, identity, request_id, bound
                    )
                    if previous is not None:
                        return previous
                await authorize_target(self.database, principal.person_id, agent_target)
                waiting = row["state"] in {"waiting_user", "waiting_external", "suspended"}
                if waiting:
                    lease = await self.repository.acquire(row["conversation_id"], row["generation"])
                    if lease is None:
                        raise ClientError("unavailable")
                binding = None
                async with self.database.read_session() as reader:
                    binding = await reader.get(IdentityBindingModel, principal.binding_id)
                assert binding is not None
                gateway = self.gateways[principal.platform]
                message = gateway.message(
                    binding,
                    request_id,
                    body,
                    (
                        {"type": "text", "data": {"text": original_body}},
                        {"type": "work_input", "data": {"work_id": identity}},
                        *target_segments(agent_target),
                    ),
                    conversation_id=principal.conversation_id,
                    thread_id=principal.thread_id,
                )
                admitted = await gateway.processor._canonical_ingress.pre_admit(
                    gateway.handle, message
                )
                if admitted.dropped:
                    raise ClientError("unauthenticated")

                prepared_terms = await asyncio.to_thread(prepare_terms, admitted.message.text)

                input_payload = {
                    "text": body,
                    "origin": "client_input",
                    "source_conversation_id": principal.conversation_id,
                    "device_id": principal.device_id,
                }
                encoded_payload = encode_json(input_payload)
                prepared_inbound = await gateway.processor._canonical_uow.prepare_inbound(
                    admitted.message,
                    admitted,
                    canonical_event_id=canonical_event_id,
                    origin="work_input",
                    prepared_terms=prepared_terms,
                )

                async def record_input(
                    writer: AsyncSession,
                    source: IngressPreAdmit = admitted,
                    input_terms: tuple[str, ...] = prepared_terms,
                    input_lease: WorkLease | None = lease,
                    request_principal: ClientPrincipal = principal,
                    request_gateway: AppGateway = gateway,
                    inbound_preparation: InboundPreparation = prepared_inbound,
                    input_payload_json: str = encoded_payload,
                ) -> dict[str, Any] | ClientError | None:
                    current_principal = await self.identity.require_principal(
                        writer, request_principal
                    )
                    current = await _input_work(writer, current_principal.person_id, identity)
                    previous = await self._replay_input(
                        writer, current_principal, identity, request_id, bound
                    )
                    if previous is not None:
                        return previous
                    if current["state"] in TERMINAL:
                        details: dict[str, JsonValue] = {"state": current["state"]}
                        await self._record(
                            writer,
                            current_principal,
                            request_id,
                            operation,
                            identity,
                            bound,
                            details,
                            resource=identity,
                            problem="precondition_failed",
                        )
                        return ClientError("precondition_failed", details=details)
                    else:
                        waiting = current["state"] in {
                            "waiting_user",
                            "waiting_external",
                            "suspended",
                        }
                        if waiting and input_lease is None:
                            return None
                        readers = await work_readers(writer, identity, parents=True)
                        appended = await request_gateway.processor._canonical_uow.append_inbound(
                            source.message,
                            source,
                            session=writer,
                            origin="work_input",
                            prepared_terms=input_terms,
                            prepared=inbound_preparation,
                        )
                        payload = {
                            "text": body,
                            "origin": "client_input",
                            "source_conversation_id": current_principal.conversation_id,
                            "device_id": current_principal.device_id,
                        }
                        input_id = await self.repository.enqueue(
                            current["conversation_id"],
                            current["generation"],
                            f"client-input:{current_principal.message_key(request_id)}",
                            kind="message",
                            event_id=appended.event.id,
                            work_id=identity,
                            ready=True,
                            payload=payload,
                            prepared_payload=input_payload_json,
                            session=writer,
                            resume=(input_lease, payload)
                            if waiting and input_lease is not None
                            else None,
                        )
                        result: dict[str, JsonValue] = {
                            "event_id": appended.event.id,
                            "input_id": input_id,
                        }
                        await self._record(
                            writer,
                            current_principal,
                            request_id,
                            operation,
                            identity,
                            bound,
                            result,
                            resource=str(appended.event.id),
                        )
                        mark_works(writer, readers, delivery=True)
                        mark_change(
                            writer, "delivery", conversation=current_principal.conversation_id
                        )
                        scope_commit(writer)
                        return {**result, "replay": False}

                async with self.database.immediate_session() as writer:
                    outcome = await record_input(writer)
            except BaseException as original_error:
                if lease is not None:
                    try:
                        await self.repository.release(lease)
                    except asyncio.CancelledError:
                        raise
                    except Exception as cleanup_error:  # noqa: BLE001
                        original_error.add_note(
                            f"client input lease release failed: {type(cleanup_error).__name__}"
                        )
                if (
                    isinstance(original_error, ObservationChanged)
                    and write_failure_committed(original_error) is False
                ):
                    continue
                raise
            else:
                if lease is not None:
                    try:
                        await self.repository.release(lease)
                    except asyncio.CancelledError:
                        raise
                    except Exception as cleanup_error:
                        if outcome is None:
                            raise
                        # The original input, event and UUID receipt are committed.
                        # This short borrowed lease can expire without replaying them.
                        logger.warning(
                            "client_work_input_lease_release_failed category=%s",
                            type(cleanup_error).__name__,
                        )
                if isinstance(outcome, ClientError):
                    raise outcome
                if outcome is not None:
                    return outcome

    async def move(
        self,
        principal: ClientPrincipal,
        identity: str,
        request_id: str,
        conversation_id: str,
        previous_id: str | None,
    ) -> dict[str, Any]:
        from yuki.runtime.work_moves import commit_move, prepare_move

        operation = "client.work_move"
        bound = fingerprint(
            operation, identity, {"conversation_id": conversation_id, "previous_id": previous_id}
        )
        async with self.database.read_session() as reader:
            principal = await self.identity.require_principal(reader, principal)
            prior = await self.identity.replay(
                reader, principal.device_id, request_id, bound, principal=principal
            )
            if prior is not None:
                return prior
            plan = await prepare_move(
                reader,
                identity=identity,
                actor=principal.person_id,
                destination=conversation_id,
                previous=previous_id,
                command_key=f"client:{principal.request_scope}:{request_id}",
            )
        async with self.database.immediate_session() as writer:
            principal = await self.identity.require_principal(writer, principal)
            prior = await self.identity.replay(
                writer, principal.device_id, request_id, bound, principal=principal
            )
            if prior is not None:
                return prior
            failure = None
            try:
                result = await commit_move(writer, plan)
            except ClientError as exc:
                if exc.code != "version_conflict":
                    raise
                result = {"work_id": identity}
                failure = exc
            await self._record(
                writer,
                principal,
                request_id,
                operation,
                identity,
                bound,
                result,
                resource=identity,
                problem=failure.code if failure else None,
            )
        if failure:
            raise failure
        return {**result, "replay": False}

    async def cancel(
        self, principal: ClientPrincipal, identity: str, request_id: str, revision: int
    ) -> dict[str, Any]:
        operation = "client.work_cancel"
        bound = fingerprint(operation, identity, {"expected_revision": revision})
        failure = None
        async with self.database.immediate_session() as writer:
            principal = await self.identity.require_principal(writer, principal)
            row = await personal_work(writer, principal.person_id, identity)
            previous = await self.identity.replay(
                writer, principal.device_id, request_id, bound, principal=principal
            )
            if previous is not None:
                return previous
            try:
                new_revision, state = await manage_work(
                    writer, identity, revision, "cancel", reason="person_cancelled"
                )
                result: dict[str, JsonValue] = {
                    "work_id": identity,
                    "state": state,
                    "revision": new_revision,
                }
                await self._record(
                    writer,
                    principal,
                    request_id,
                    operation,
                    identity,
                    bound,
                    result,
                    resource=identity,
                )
            except WorkManagementError as exc:
                details: dict[str, JsonValue] = {"state": row["state"], "revision": row["revision"]}
                await self._record(
                    writer,
                    principal,
                    request_id,
                    operation,
                    identity,
                    bound,
                    details,
                    resource=identity,
                    problem=exc.code,
                )
                failure = ClientError(exc.code, details=details)
        if failure is not None:
            raise failure
        return {**result, "replay": False}
