"""Retire a paid prefix only when its original read set includes erased evidence."""

from __future__ import annotations

import json
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ColumnElement, Select, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.persistence.database import Database
from yuki.runtime.protocol_schema import objects, refs
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_media import references
from yuki.runtime.work_schema_v1 import effects, journal, work


def surviving_journals(conversations: tuple[str, ...], removed: tuple[str, ...]) -> Select[Any]:
    """Closed Works with no protocol owner can already have been collected."""
    owned = select(refs.c.work_id).where(refs.c.work_id == journal.c.work_id).exists()
    return (
        select(journal.c.work_id, work.c.conversation_id, journal.c.payload_json)
        .join(work, work.c.id == journal.c.work_id)
        .where(
            work.c.conversation_id.in_(conversations),
            work.c.id.not_in(removed),
            owned | func.json_type(journal.c.payload_json, "$.metadata").is_not(None),
        )
    )


def media_evidence(identities: tuple[str, ...]) -> Select[Any]:
    ref = func.json_extract(effects.c.receipt_json, "$.media_result_ref")
    return select(effects.c.effect_key, effects.c.work_id, ref).where(
        effects.c.work_id.in_(identities), ref.is_not(None)
    )


def _affected(metadata: dict[str, Any], erased: set[int], local: list[int]) -> bool:
    guard = metadata.get("source_guard") or {}
    version = guard.get("version") or {}
    if not erased.isdisjoint(version.get("visible_event_ids", ())):
        return True
    if not erased.isdisjoint(map(int, guard.get("additional_events", ()))):
        return True
    if not version.get("selected_summary_text"):
        return False
    index = bisect_right(local, version["starts_after_event_id"])
    return index < len(local) and local[index] <= version["selected_summary_coverage"]


def _pending_fact(call: dict[str, Any]) -> dict[str, str]:
    """A source-change audit looks up original effects and cannot dispatch arguments."""
    from yuki.runtime.effect_outcomes import readonly_call_signature
    from yuki.runtime.work_journal import admission_action

    fact = {"id": call["id"], "name": call["name"]}
    if "readonly_result_key" in call:
        fact["readonly_result_key"] = call["readonly_result_key"]
        fact["readonly_call_signature"] = readonly_call_signature(call["name"], call["arguments"])
    if action := admission_action(call):
        fact["admission_action"] = action
    return fact


def _retired(
    manifest: dict[str, Any], metadata: dict[str, Any], pending: list[dict[str, Any]]
) -> str:
    progress = metadata.get("progress") or {}
    return json.dumps(
        {
            "format": "source_changed",
            "model_route": manifest.get("model_route"),
            "metadata": {
                **{
                    field: metadata[field]
                    for field in ("sequence", "handoff_work_id", "input_ids")
                    if field in metadata
                },
                "progress": {
                    field: True
                    for field in ("provider_pause_replay", "interrupted_dispatch")
                    if progress.get(field)
                },
            },
            "pending": [_pending_fact(call) for call in pending],
        }
    )


@dataclass(frozen=True)
class RetiredPrefix:
    work_id: str
    payload: str
    digests: frozenset[str]


async def retirements(
    database: Database,
    rows: tuple[tuple[Any, ...], ...],
    evidence: tuple[tuple[Any, ...], ...],
    erased: set[int],
    local_events: dict[str, set[int]],
) -> tuple[RetiredPrefix, ...]:
    """Resolve metadata and reference sets under the privacy reader, before promotion."""
    store = ProtocolStore(database)
    result = []
    media: dict[str, list[str]] = defaultdict(list)
    for _, owner, digest in evidence:
        media[owner].append(digest)
    ordered = {owner: sorted(ids) for owner, ids in local_events.items()}
    for identity, conversation, raw in rows:
        manifest = json.loads(raw)
        external = manifest.get("format") == "protocol_objects_v1"
        metadata = await store.get(manifest["metadata_ref"]) if external else manifest["metadata"]
        if not _affected(metadata, erased, ordered[conversation]):
            continue
        pending = (
            await store.get(manifest["pending_ref"]) if external else manifest.get("pending", [])
        )
        released = await store.reads(manifest)
        released.update(manifest.get("file_media", ()))
        # A pixel can belong to the original, independently receipted effect too.
        for digest in media.get(identity, ()):
            released.discard(digest)
            released.difference_update(references(await store.get(digest)))
        result.append(
            RetiredPrefix(identity, _retired(manifest, metadata, pending), frozenset(released))
        )
    return tuple(result)


async def retire_prefixes(session: AsyncSession, retired: tuple[RetiredPrefix, ...]) -> None:
    for item in retired:
        await session.execute(
            update(journal)
            .where(journal.c.work_id == item.work_id)
            .values(payload_json=item.payload)
        )
        digests = select(
            func.json_each(json.dumps(sorted(item.digests))).table_valued("value").c.value
        )
        await release_private_refs(
            session, (refs.c.work_id == item.work_id) & refs.c.sha256.in_(digests)
        )


async def release_private_refs(session: AsyncSession, selection: ColumnElement[bool]) -> None:
    """Queue newly unowned objects for the ordinary fenced collector, without its grace delay."""
    released = list(await session.scalars(delete(refs).where(selection).returning(refs.c.sha256)))
    if released:
        digests = select(func.json_each(json.dumps(released)).table_valued("value").c.value)
        await session.execute(
            update(objects)
            .where(
                objects.c.sha256.in_(digests),
                ~select(refs.c.sha256).where(refs.c.sha256 == objects.c.sha256).exists(),
            )
            .values(deleting=True)
        )
