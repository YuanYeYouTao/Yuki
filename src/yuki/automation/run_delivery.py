"""On-demand delivery observations from the original run and effect owners."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.automation.models import AutomationRunRecord
from yuki.persistence.database import Database
from yuki.persistence.models import AutomationVersionModel
from yuki.runtime.work_recovery_schema import deliveries, invocations
from yuki.runtime.work_schema_v1 import work
from yuki.social.db_models import SocialEmojiIntentModel, SocialOperationModel
from yuki.social.repository import SUMMARY_COLUMNS, delivery_summary, model_status
from yuki.social.source_keys import social_source_key


async def read_run_deliveries(
    database: Database, runs: tuple[AutomationRunRecord, ...]
) -> tuple[AutomationRunRecord, ...]:
    """Read a bounded authorized history page without changing its stored counters.

    Source keys and Work parent identities locate effects; text, timestamps and
    platform message IDs never establish ownership. Counts describe Social parts,
    while Work reservations retain their own states and message counts.
    """
    if not runs:
        return runs
    async with database.read_session() as reader:
        versions = {
            version.id: version
            for version in await reader.scalars(
                select(AutomationVersionModel).where(
                    AutomationVersionModel.id.in_(run.version_id for run in runs)
                )
            )
        }
        linked: dict[int, tuple[str, AutomationVersionModel]] = {}
        for run in runs:
            version = versions.get(run.version_id) if run.version_id is not None else None
            if version is not None and version.authority_snapshot_json:
                scene = json.loads(version.authority_snapshot_json)
                if conversation := scene.get("canonical_conversation_id"):
                    linked[run.id] = conversation, version

        page = await _read_page(reader, linked) if linked else {}
    return tuple(
        run.model_copy(
            update={
                "delivery": _summarize(run, *page[run.id])
                if run.id in page
                else {"evidence": "legacy_counter_only"}
            }
        )
        for run in runs
    )


async def _read_page(
    reader: AsyncSession, linked: dict[int, tuple[str, AutomationVersionModel]]
) -> dict[int, tuple[list[Any], list[Any], list[str]]]:
    """Resolve the whole page by indexed owners, then exact per-call lookups."""
    original = {
        row.work_id: row.run_id
        for row in await reader.execute(
            select(
                invocations.c.run_id,
                invocations.c.script_hash,
                func.json_extract(invocations.c.payload_json, "$.work_id").label("work_id"),
            ).where(invocations.c.run_id.in_(linked.keys()))
        )
        if row.work_id and row.script_hash == linked[row.run_id][1].script_hash
    }
    executions = {f"automation:{key}:{v.script_hash}": key for key, (_, v) in linked.items()}
    owner = func.json_extract(work.c.source_json, "$.automation_run_id").label("run_id")
    # The original root can also be named by the historical invocation cursor.
    roots = select(work.c.id, work.c.source_key, owner).where(
        or_(work.c.source_key.in_(executions.keys()), work.c.id.in_(original.keys())),
        func.json_extract(work.c.source_json, "$.owner") == "automation",
    )
    selected = {
        row.id: row.run_id
        for row in await reader.execute(roots)
        if row.run_id in linked
        and row.run_id in (original.get(row.id), executions.get(row.source_key))
    }
    owned = select(work.c.id, owner).where(work.c.id.in_(selected.keys())).cte(recursive=True)
    owned = owned.union_all(
        select(work.c.id, owned.c.run_id).join(owned, work.c.parent_work_id == owned.c.id)
    )
    work_ids = {row.id: row.run_id for row in await reader.execute(select(owned))}
    work_reservations: dict[int, list[Any]] = defaultdict(list)
    reservations = {}
    for item in await reader.execute(
        select(
            deliveries.c.id, deliveries.c.work_id, deliveries.c.message_count, deliveries.c.state
        ).where(deliveries.c.work_id.in_(work_ids.keys()))
    ):
        key = work_ids[item.work_id]
        reservations[item.id] = key
        work_reservations[key].append(item._mapping)
    for key, (_scene, version) in linked.items():
        for step in json.loads(version.script_json).get("steps", ()):
            executions[f"automation:{key}:{step['id']}:{version.script_hash}"] = key
    sources = {
        social_source_key(f"{linked[key][0]}:execution:{identity}"): key
        for identity, key in (executions | work_ids).items()
    }
    operations: dict[int, list[Any]] = defaultdict(list)
    captions = {}
    for item in await reader.execute(
        select(*SUMMARY_COLUMNS).where(
            or_(
                SocialOperationModel.source_turn_id.in_(sources.keys()),
                SocialOperationModel.id.in_(reservations.keys()),
            ),
            SocialOperationModel.action.in_(("send_message", "send_message_sequence")),
        )
    ):
        key = sources.get(item.source_turn_id) or reservations[item.id]
        operations[key].append(item)
        if item.action == "send_message" and item.parent_operation_id is None:
            captions[f"social-caption:{item.id}"] = key, item
    if captions:
        for item in await reader.execute(
            select(*SUMMARY_COLUMNS).where(
                SocialOperationModel.source_turn_id.in_(captions.keys()),
                SocialOperationModel.tool_call_id == "caption",
                SocialOperationModel.action == "send_file_caption",
            )
        ):
            key, parent = captions[item.source_turn_id]
            if (
                parent.source_conversation_id == item.source_conversation_id
                and parent.target_id == item.target_id
                and parent.target_kind == item.target_kind
            ):
                operations[key].append(item)
    emoji: dict[int, list[str]] = defaultdict(list)
    for item in await reader.execute(
        select(SocialEmojiIntentModel.id, SocialEmojiIntentModel.source_turn_id).where(
            SocialEmojiIntentModel.source_turn_id.in_(sources.keys()),
            SocialEmojiIntentModel.closed.is_(False),
        )
    ):
        emoji[sources[item.source_turn_id]].append(item.id)
    return {key: (operations[key], work_reservations[key], emoji[key]) for key in linked}


def _summarize(
    run: AutomationRunRecord,
    operations: list[Any],
    reservations: list[Any],
    pending_emoji: list[str],
) -> dict[str, Any]:
    physical = {
        (item.source_turn_id, item.tool_call_id): item
        for item in operations
        if item.action != "send_message_sequence"
    }
    parts = Counter(model_status(row.status) for row in physical.values())
    sequences = []
    for parent in operations:
        if parent.action != "send_message_sequence":
            continue
        facts = delivery_summary(parent, physical)
        parts["not_sent"] += sum(part.get("error") == "missing_receipt" for part in facts["parts"])
        sequences.append(
            {
                "operation_id": parent.id,
                "status": facts["status"],
                "planned_parts": facts["total"],
            }
        )
    delivery: dict[str, Any] = {
        "evidence": "source_linked_receipts",
        "confirmed_parts": parts["succeeded"],
        "failed_parts": parts["failed"],
        "unconfirmed_parts": parts["unknown"],
        "not_sent_parts": parts["not_sent"],
        "sequences": sequences,
        "pending_emoji_intent_ids": pending_emoji,
        "work_reservations": [
            {key: item[key] for key in ("id", "work_id", "state", "message_count")}
            for item in reservations
        ],
    }
    if not operations and not reservations and not pending_emoji:
        delivery["evidence"] = (
            "no_send_recorded"
            if run.result_summary.get("messages_sent_semantics")
            in {"social_successful_parts", "work_delivery_reservations"}
            and run.messages_sent == 0
            else "legacy_counter_only"
        )
        if delivery["evidence"] == "legacy_counter_only":
            delivery["confirmed_parts"] = None
    return delivery
