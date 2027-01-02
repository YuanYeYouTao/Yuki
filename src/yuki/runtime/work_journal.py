"""Private bounded protocol checkpoints, separate from conversation evidence.

Opaque provider items retain their order and are never logged or fed into memory.
Media is stored separately by immutable content hash and hydrated on demand.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, fields
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert

from yuki.capabilities.media import MediaResultText, result_images
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import (
    ChatImage,
    ChatMessage,
    FunctionCallOutput,
    ProviderContinuation,
    ToolCall,
    ToolFunction,
)
from yuki.execution_trace.phases import collect_phase_metrics
from yuki.llm.request_media import replay_images, replay_slots
from yuki.persistence.commit_hints import notify_only
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.subagent_schema import media, media_refs
from yuki.runtime.work_media import externalize, hydrate, references
from yuki.runtime.work_repository import WorkConflict, WorkLease, WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, journal, work
from yuki.services.context_boundary import Publication
from yuki.services.turn_transcript import TurnTranscript

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.admin.models import WorkStorageRuntimeConfig
    from yuki.runtime.work_control import WorkControl
    from yuki.runtime.work_source_guard import WorkSourceGuard


def _continuation(value: dict[str, Any]) -> ProviderContinuation:
    payload = value["payload"]
    return ProviderContinuation(
        provider=value["provider"],
        protocol=value["protocol"],
        profile_id=value.get("profile_id", ""),
        payload=tuple(payload) if isinstance(payload, list) else payload,
    )


def _checkpoint(transcript: TurnTranscript, *, detached: bool) -> dict[str, Any] | None:
    """Only the private wrapper stores provenance. The payload owns the pixels."""
    checkpoint = transcript.continuation
    if checkpoint is None:
        return None
    # The on-disk writer already copies nested JSON in the original wire order.
    encoded = (
        asdict(checkpoint)
        if detached
        else {field.name: getattr(checkpoint, field.name) for field in fields(checkpoint)}
    )
    sources = transcript.replay_media
    if sources.positions:
        originals = {
            str(index): [
                {k: v for k, v in asdict(image).items() if k != "data_url" and v is not None}
                for image in sources.entry(sources.positions[index]).images
            ]
            for index, _ in replay_slots(checkpoint)
            if index in sources.positions
        }
        if originals:
            encoded["media_sources"] = originals
    return encoded


def _restore_checkpoint(transcript: TurnTranscript, value: dict[str, Any]) -> None:
    checkpoint = _continuation(value)
    restored = {}
    if sources := value.get("media_sources"):
        for index, text, urls in replay_images(checkpoint):
            if (original := sources.get(str(index))) is not None:
                restored[index] = ChatMessage(
                    "user",
                    text,
                    images=tuple(
                        ChatImage(url, **source) for url, source in zip(urls, original, strict=True)
                    ),
                )
    transcript.accept(checkpoint, restored=restored)


def encode_transcript(transcript: TurnTranscript) -> dict[str, Any]:
    request = transcript.request(checkpoint=True)
    items = [ProtocolStore._encoded_record(item) for item in (*request.messages, *request.items)]
    return {
        "chain_id": transcript.chain_id,
        "messages_count": len(request.messages),
        "items": items,
        "continuation": _checkpoint(transcript, detached=True),
    }


def decode_transcript(value: dict[str, Any]) -> TurnTranscript:
    items: list[ChatMessage | FunctionCallOutput] = []
    for encoded in value["items"]:
        data = dict(encoded["value"])
        # Older protocol objects stored the same hint inline as a JSON list.
        if (span := encoded.get("chat_span", data.get("chat_span"))) is not None:
            data["chat_span"] = tuple(span)
        if encoded["kind"] == "result":
            items.append(FunctionCallOutput(**data))
            continue
        data["images"] = tuple(ChatImage(**image) for image in data.get("images", ()))
        data["tool_calls"] = tuple(
            ToolCall(id=call["id"], type=call["type"], function=ToolFunction(**call["function"]))
            for call in data.get("tool_calls", ())
        )
        if data.get("response_item"):
            data["response_item"] = _continuation(data["response_item"])
        items.append(ChatMessage(**data))
    count = value["messages_count"]
    # A journal can already include a paid assistant response and a partly
    # paired batch. Its messages are not a new activation's initial context.
    transcript = TurnTranscript(())
    for item in items[:count]:
        if isinstance(item, ChatMessage):
            transcript.append(item)
    transcript.chain_id = value["chain_id"]
    if value.get("continuation"):
        _restore_checkpoint(transcript, value["continuation"])
    for item in items[count:]:
        if isinstance(item, ChatMessage):
            transcript.append(item)
        else:
            transcript.append_result(item.call_id, item.output)
    return transcript


class JournalUnavailable(RuntimeError):
    """A missing/corrupt checkpoint is not an authorized context reset."""

    def __init__(self, code: str, *, dispatched_input_ids: tuple[int, ...] | None = ()) -> None:
        super().__init__(code)
        self.dispatched_input_ids = dispatched_input_ids


@dataclass(frozen=True)
class JournalSnapshot:
    reason: str
    record: dict[str, Any] | None = None
    previous_chain: str | None = None
    portable_search: tuple[dict[str, str], ...] = ()
    portable_search_truncated: bool = False
    pending_calls: tuple[dict[str, str], ...] = ()
    pending_sequence: int = 0
    task_material: dict[str, Any] | None = None
    handoff_work_id: str | None = None
    provider_paused: bool = False
    dispatched_input_ids: tuple[int, ...] = ()
    interrupted_dispatch: bool = False
    unobserved_receipts: tuple[int, ...] = ()


def admission_action(call: dict[str, Any]) -> str | None:
    """Resolve current and legacy start calls, including a retired chain's audit fact."""
    if call["name"] not in {"manage_task", "task_control"}:
        return None
    action = call.get("admission_action")
    if action is None:
        try:
            arguments = json.loads(call.get("arguments", ""))
        except (TypeError, ValueError):
            return None
        if isinstance(arguments, dict):
            action = arguments.get("action")
    return action if isinstance(action, str) and action in {"start", "accept"} else None


def _requires_settlement(payload: dict[str, Any]) -> bool:
    """An incompatible transcript may settle old calls, never start a new request."""
    metadata = payload["metadata"]
    if payload.get("pending"):
        return bool(metadata.get("pending_manifest"))
    progress = metadata.get("progress", {})
    if not isinstance(progress, dict):
        return False
    compact = progress.get("context_compaction")
    observations = progress.get("model_observations")
    return bool(
        (compact and compact.get("phase") != "paired")
        or (observations and observations[-1].get("results"))
    )


class WorkJournal:
    def __init__(
        self,
        repository: WorkRepository,
        *,
        storage_policy: Callable[[], Awaitable[WorkStorageRuntimeConfig]] | None = None,
    ) -> None:
        self.repository = repository
        self.objects = ProtocolStore(repository.database, policy_source=storage_policy)

    @staticmethod
    async def prepare_current_route(control: WorkControl, identity: str) -> Publication:
        """Release only the routing preference of a transferable failed root.

        Inspect the two private objects outside the writer. Use the exact same
        checkpoint and authorized revision when publishing the resume.
        """
        from yuki.runtime.work_queries import WorkQueries

        eligible = WorkQueries._scoped(
            select(work.c.id), control.lease, control.source, local=True
        ).where(work.c.id == identity, work.c.parent_work_id.is_(None))
        async with control.repository.database.read_session() as reader:
            row = (
                await reader.execute(
                    select(work.c.revision, work.c.state, journal.c.phase, journal.c.payload_json)
                    .outerjoin(journal, journal.c.work_id == work.c.id)
                    .where(work.c.id.in_(eligible))
                )
            ).first()
        if row is None:
            raise ValueError("resume_work_not_authorized")
        if row.state != "failed" or row.phase != "paired":
            raise ValueError("work_route_requires_paired_failure")
        try:
            manifest = json.loads(row.payload_json)
            if manifest.get("format") == "protocol_objects_v1":
                store = ProtocolStore(control.repository.database)
                pending = await store.get(manifest["pending_ref"])
                metadata = await store.get(manifest["metadata_ref"])
            else:
                pending = manifest.get("pending")
                metadata = manifest.get("metadata", {})
            paused = metadata.get("progress", {}).get("provider_pause_replay")
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError("work_journal_corrupt") from exc
        if pending or paused:
            raise ValueError("work_route_requires_paired_failure")

        async def publish(writer: AsyncSession) -> None:
            changed = await writer.scalar(
                update(journal)
                .where(
                    journal.c.work_id.in_(
                        eligible.where(work.c.state == "failed", work.c.revision == row.revision)
                    ),
                    journal.c.phase == "paired",
                    journal.c.payload_json == row.payload_json,
                )
                .values(payload_json=func.json_remove(journal.c.payload_json, "$.model_route"))
                .returning(journal.c.work_id)
            )
            if changed is None:
                raise WorkConflict("version_conflict")

        return publish

    @staticmethod
    async def model_route(control: WorkControl) -> dict[str, Any] | None:
        """Select the original profile order before computing the recovery contract."""
        if control.current is None:
            return None
        async with control.repository.database.read_session() as reader:
            saved = await reader.scalar(
                select(func.json_extract(journal.c.payload_json, "$.model_route")).where(
                    journal.c.work_id == control.current["id"],
                    func.json_valid(journal.c.payload_json),
                )
            )
        return json.loads(saved) if saved else None

    async def load(
        self,
        lease: WorkLease,
        work_id: str,
        contract: str,
        *,
        source_control: WorkControl | None = None,
    ) -> JournalSnapshot:
        if source_control is not None and (
            source_control.lease != lease
            or source_control.current is None
            or source_control.current["id"] != work_id
        ):
            raise WorkConflict("work_journal_source_control_mismatch")
        loaded = await self._load(
            lease, work_id, contract, retain_source=source_control is not None
        )
        if loaded.reason != "source_changed" or loaded.record is None or source_control is None:
            return loaded
        # The read/file-hydration session above is closed before the guard opens
        # its own read snapshots. Never substitute newly assembled chat evidence.
        from dataclasses import replace

        from yuki.runtime.work_source_guard import WorkSourceGuard

        payload = json.loads(loaded.record["payload_json"])
        try:
            guard = WorkSourceGuard.restore(payload["metadata"]["source_guard"])
        except (KeyError, TypeError, ValueError) as exc:
            raise JournalUnavailable("work_journal_corrupt") from exc
        if not await guard.check(source_control):
            return replace(loaded, record=None)
        if loaded.record["phase"] == "dispatched":
            # The original sources still hold; the lost response stays unbought.
            return replace(loaded, reason="lost_response", record=None)
        if loaded.record["contract"] != contract:
            return replace(
                loaded,
                reason="contract_changed",
                record=loaded.record if _requires_settlement(payload) else None,
            )
        return JournalSnapshot("resume", loaded.record, loaded.previous_chain)

    async def _load(  # noqa: C901, PLR0912
        self, lease: WorkLease, work_id: str, contract: str, *, retain_source: bool
    ) -> JournalSnapshot:
        async with self.repository.database.read_session() as session:
            source = await session.get(CanonicalConversationModel, lease.conversation_id)
            row = (
                (await session.execute(select(journal).where(journal.c.work_id == work_id)))
                .mappings()
                .first()
            )
            if source is None or source.generation != lease.generation:
                raise WorkConflict("work_journal_generation_changed")
            if not row:
                used = await session.scalar(
                    select(work.c.model_requests).where(work.c.id == work_id)
                )
                if used:
                    raise JournalUnavailable("work_journal_missing")
                return JournalSnapshot("fresh")
            lost_response = row["phase"] == "dispatched"
            source_changed = bool(
                not lease.work_id and row["source_revision"] != source.prompt_source_revision
            )
        # The reader ends before protocol objects and media files are read from disk.
        result = dict(row)
        file_media: set[str] = set()
        payload: Any
        try:
            payload = await self.objects.hydrate(json.loads(result["payload_json"]))
            if not isinstance(payload, dict) or not isinstance(payload.get("metadata", {}), dict):
                raise ValueError("invalid_work_journal_metadata")
            retired = payload.get("format") == "source_changed"
            source_changed = source_changed or retired
            file_media = set(payload.get("file_media", []))
        except (ValueError, OSError, KeyError, TypeError) as exc:
            # A failed read of a dispatched record has no evidence distinguishing
            # staged mail from a fresh delivery. An unread orphan can still recover.
            raise JournalUnavailable(
                "work_journal_corrupt", dispatched_input_ids=None if lost_response else ()
            ) from exc
        dispatched_ids: tuple[int, ...] | None = ()
        if lost_response:
            # An earlier interruption may leave this dispatch's own mail staged.
            # A later activation can also have staged *new* mail before stopping
            # short of its own dispatch. The journal identifies which is which.
            ids = payload.get("metadata", {}).get("input_ids")
            dispatched_ids = (
                tuple(ids)
                if isinstance(ids, list) and all(type(item) is int for item in ids)
                else None
            )
            if not await self.repository.has_pending_business_inputs(
                lease, work_id, dispatched_input_ids=dispatched_ids
            ):
                raise JournalUnavailable(
                    "work_response_not_persisted", dispatched_input_ids=dispatched_ids
                )
        contract_changed = row["contract"] != contract
        pending_calls: tuple[dict[str, str], ...] = ()
        pending_sequence = 0
        if contract_changed or source_changed:
            raw_pending = payload.get("pending", [])
            pending_sequence = payload["metadata"].get("sequence", 0)
            if (
                not isinstance(raw_pending, list)
                or type(pending_sequence) is not int
                or pending_sequence < 0
                or any(
                    not isinstance(call, dict)
                    or not isinstance(call.get("id"), str)
                    or not call["id"]
                    or not isinstance(call.get("name"), str)
                    or not call["name"]
                    or (
                        "readonly_result_key" in call
                        and (
                            not isinstance(call["readonly_result_key"], str)
                            or not call["readonly_result_key"]
                        )
                    )
                    for call in raw_pending
                )
            ):
                raise JournalUnavailable("work_journal_corrupt")
            pending_calls = (
                tuple(raw_pending)
                if retired
                else tuple(
                    {
                        "id": call["id"],
                        "name": call["name"],
                        "arguments": call.get("arguments", ""),
                        **(
                            {"readonly_result_key": call["readonly_result_key"]}
                            if "readonly_result_key" in call
                            else {}
                        ),
                    }
                    for call in raw_pending
                )
            )
        progress = payload["metadata"].get("progress", {})
        progress = progress if isinstance(progress, dict) else {}
        handoff = payload["metadata"].get("handoff_work_id")
        paused = bool(progress.get("provider_pause_replay"))
        portable_search = progress.get("portable_search", [])
        if not isinstance(portable_search, list):
            portable_search = []
        portable_search = tuple(
            {
                "url": item["url"],
                "title": item.get("title", "")[:200],
                "snippet": item.get("snippet", "")[:512],
            }
            for item in portable_search[:16]
            if isinstance(item, dict)
            and isinstance(item.get("url"), str)
            and isinstance(item.get("title", ""), str)
            and isinstance(item.get("snippet", ""), str)
        )
        retain_original = (
            source_changed and retain_source and bool(payload["metadata"].get("source_guard"))
        )
        settle = contract_changed and not lost_response and _requires_settlement(payload)
        if (contract_changed or source_changed or lost_response) and not (
            retain_original or settle
        ):
            payload = None
        try:
            refs = references(payload)
            if any(not isinstance(digest, str) for digest in refs):
                raise ValueError("invalid media reference")
        except (TypeError, ValueError) as exc:
            raise JournalUnavailable("work_journal_corrupt") from exc
        if refs:
            async with self.repository.database.read_session() as session:
                blobs = {
                    str(item.sha256): bytes(item.content)
                    for item in (
                        await session.execute(select(media).where(media.c.sha256.in_(refs)))
                    ).all()
                }
            try:
                for digest in refs & file_media:
                    blobs[digest] = await self.objects.get_bytes(digest)
            except (OSError, ValueError) as exc:
                raise JournalUnavailable("work_journal_media_missing") from exc
            try:
                payload = hydrate(payload, blobs)
            except (ValueError, KeyError) as exc:
                raise JournalUnavailable("work_journal_media_missing") from exc
        if payload is not None:
            result["payload_json"] = json.dumps(payload, ensure_ascii=False)
        if source_changed or contract_changed or lost_response:
            reason = "lost_response" if lost_response else "contract_changed"
            keep = retain_original if source_changed else settle
            return JournalSnapshot(
                "source_changed" if source_changed else reason,
                record=result if keep else None,
                handoff_work_id=handoff,
                provider_paused=paused,
                interrupted_dispatch=progress.get("interrupted_dispatch") is True,
                dispatched_input_ids=dispatched_ids or (),
                unobserved_receipts=tuple(progress.get("unobserved_receipts", ())),
                previous_chain=row["chain_id"],
                portable_search=portable_search,
                portable_search_truncated=bool(progress.get("portable_search_truncated", False)),
                pending_calls=pending_calls,
                pending_sequence=pending_sequence,
                task_material=progress.get("task_material"),
            )
        return JournalSnapshot("resume", result, row["chain_id"])

    async def save(  # noqa: C901, PLR0912
        self,
        lease: WorkLease,
        work_id: str,
        contract: str,
        transcript: TurnTranscript,
        *,
        phase: str,
        pending: list[dict[str, Any]],
        source_revision: int,
        metadata: dict[str, Any],
        model_route: dict[str, Any] | None = None,
        compaction_versions: tuple[int, int] | None = None,
        publication: Publication | None = None,
        source_guard: WorkSourceGuard | None = None,
        source_actor_person_id: str | None = None,
    ) -> None:
        started = time.perf_counter()
        await self.objects.refresh_policy()
        request = transcript.request(checkpoint=True)
        encoded_items: list[dict[str, Any]] = []
        item_digests: list[str | None] = []
        for record in (*request.messages, *request.items):
            digest = await self.objects.put_record(record)
            item_digests.append(digest)
            encoded_items.append(
                {} if digest is not None else ProtocolStore._encoded_record(record)
            )
        encoded_transcript = {
            "chain_id": transcript.chain_id,
            "messages_count": len(request.messages),
            "items": encoded_items,
            "continuation": _checkpoint(transcript, detached=False),
        }
        blobs: dict[str, bytes] = {}
        # Opaque Responses items retain insertion order all the way to the next
        # HTTP request; generic encode_json sorts keys and changes that prefix.
        prepared = externalize(
            {
                "transcript": encoded_transcript,
                "pending": pending,
                "metadata": metadata,
            },
            blobs,
        )
        for digest, content in blobs.items():
            if await self.objects.put_bytes(content) != digest:
                raise ValueError("work_protocol_media_hash_mismatch")
        prepared["file_media"] = list(blobs)
        manifest = await self.objects.manifest(
            prepared, refresh_policy=False, item_digests=tuple(item_digests)
        )
        if model_route is not None:
            manifest["model_route"] = model_route
        payload = json.dumps(manifest, ensure_ascii=False, allow_nan=False)
        held = await self.objects.reads(manifest)
        required = held | blobs.keys() if blobs else held
        async with self.objects.verified_files(required) as digests:
            objects_ready = time.perf_counter()
            collect_phase_metrics(journal_preparation_seconds=objects_ready - started)
            # Sample ownership together with the journal it protects, under the
            # same file fence as GC and other publishers. Return the connection
            # before reading legacy manifests from disk or acquiring the writer.
            async with self.repository.database.read_session() as reader:
                prepared_objects = await self.objects.prepare_refs(reader, work_id, digests)
                retained = await reader.scalar(
                    select(journal.c.payload_json).where(journal.c.work_id == work_id)
                )
                input_media: set[str] = set()
                for value in await reader.scalars(
                    select(inputs.c.payload_json).where(
                        inputs.c.conversation_id == lease.conversation_id,
                        inputs.c.generation == lease.generation,
                        inputs.c.work_id == work_id,
                        inputs.c.state.in_(("pending", "staged")),
                    )
                ):
                    input_media.update(references(json.loads(value)))
            prepared_media = tuple(sorted(input_media))
            # The reference difference: objects the replaced journal read and this one
            # does not. Media blobs keep their own owners.
            released = (
                tuple(await self.objects.reads(json.loads(retained)) - held)
                if retained is not None
                else ()
            )
            preflight = time.perf_counter()
            collect_phase_metrics(journal_preflight_seconds=preflight - objects_ready)
            async with self.repository.database.immediate_session() as session:
                await self.repository._assert_lease(session, lease)
                source = await session.get(CanonicalConversationModel, lease.conversation_id)
                if source is None or source.generation != lease.generation:
                    raise WorkConflict("work_journal_generation_changed")
                if not lease.work_id and source.prompt_source_revision != source_revision:
                    raise WorkConflict("work_journal_source_changed")
                if source_guard is not None:
                    await source_guard.validate_cross_sources(
                        session,
                        work_id=work_id,
                        actor_person_id=source_actor_person_id,
                    )
                if compaction_versions is not None:
                    from yuki.execution_trace.db_models import ExecutionTraceStateModel

                    frozen_revision, frozen_privacy = compaction_versions
                    privacy = (
                        await session.scalar(
                            select(ExecutionTraceStateModel.privacy_generation).where(
                                ExecutionTraceStateModel.id == 1,
                            )
                        )
                        or 0
                    )
                    if (
                        source.prompt_source_revision != frozen_revision
                        or privacy != frozen_privacy
                    ):
                        raise WorkConflict("context_compaction_source_changed")
                if publication is not None:
                    await publication(session)
                else:
                    # Only protocol references and the private recovery checkpoint.
                    notify_only(session, self.repository.database.commit_hints.internal_commit)
                if phase == "response":
                    from yuki.runtime.work_recovery_schema import recovery

                    await session.execute(
                        update(recovery)
                        .where(recovery.c.work_id == work_id)
                        .values(attempts=0, failure_json="{}", not_before=0)
                    )
                # Prepared inputs own their images until staged inputs are paired
                # into the journal. Saving the current transcript must retain them.
                for offset in range(0, len(prepared_media), 256):
                    await session.execute(
                        insert(media_refs).on_conflict_do_nothing(),
                        [
                            {"work_id": work_id, "sha256": digest}
                            for digest in prepared_media[offset : offset + 256]
                        ],
                    )
                # Input append can race the prepare-reader. Keep active Work media
                # refs until archive/privacy cleanup; a paired save is not ownership.
                await self.objects.publish_refs(session, work_id, prepared_objects)
                await self.objects.release_refs(session, work_id, released)
                values = dict(
                    work_id=work_id,
                    chain_id=transcript.chain_id,
                    contract=contract,
                    source_revision=source.prompt_source_revision,
                    phase=phase,
                    payload_json=payload,
                    updated=time.time(),
                )
                await session.execute(
                    insert(journal)
                    .values(**values)
                    .on_conflict_do_update(
                        index_elements=[journal.c.work_id],
                        set_=values,
                    )
                )
        finished = time.perf_counter()
        collect_phase_metrics(
            journal_publication_seconds=finished - preflight,
            **{f"journal_{phase}_seconds": finished - started},
        )

    async def recovered_inputs(self, lease: WorkLease, included: list[int], work_id: str) -> None:
        """The restored transcript contains staged inputs; consume without appending again."""
        async with self.repository.database.immediate_session() as session:
            await self.repository._assert_lease(session, lease)
            await session.execute(
                update(inputs)
                .where(
                    inputs.c.conversation_id == lease.conversation_id,
                    inputs.c.generation == lease.generation,
                    inputs.c.work_id == work_id,
                    inputs.c.state == "staged",
                    inputs.c.id.in_(included),
                )
                .values(state="consumed")
            )
            await session.execute(
                update(inputs)
                .where(
                    inputs.c.conversation_id == lease.conversation_id,
                    inputs.c.generation == lease.generation,
                    inputs.c.work_id == work_id,
                    inputs.c.state == "staged",
                    inputs.c.id.not_in(included),
                )
                .values(state="pending", attempt_id=None)
            )

    async def _direct_delivery(self, control: WorkControl, key: str) -> str | None:
        """Look up a direct send by its original internal source and exact call."""
        from yuki.runtime.work_source import parse_work_source
        from yuki.social.repository import SocialOperationRepository

        assert control.current is not None
        source = parse_work_source(control.current["source_json"])
        if source.trigger_event_id is None:
            return None
        conversation = control.current["conversation_id"]
        operation = await SocialOperationRepository(self.repository.database).find(
            f"{conversation}:event:{source.trigger_event_id}", key
        )
        if operation is None:
            return None
        # Read the original plan, including missing child parts. There is no
        # Work-owned reservation to synthesize for this pre-admission action.
        async with self.repository.database.read_session() as reader:
            original = await SocialOperationRepository.delivery_facts(
                reader,
                operation.operation_id,
                conversation_id=conversation,
                tool_call_id=key,
                planned_file_parts=None,
            )
        if original is None:
            return None
        return json.dumps(
            {
                "ok": original["status"] in {"succeeded", "accepted"},
                "data": original,
                "original_domain_ref": f"social:{operation.operation_id}",
                "uncertain": original["status"] == "uncertain",
                "replay_forbidden": True,
            },
            ensure_ascii=False,
        )

    async def effect_result(  # noqa: C901, PLR0912
        self,
        key: str,
        *,
        original_tool: str = "legacy_tool",
        direct_source: WorkControl | None = None,
    ) -> str:
        def recorded_result(result: str, *, recovered: dict[str, Any] | None = None) -> str:
            # This is the original persisted receipt reader, never a live adapter.
            from yuki.runtime.effect_outcomes import (
                current_result_capture,
                historical_evidence,
            )

            capture = current_result_capture.get()
            if capture is not None:
                stored = json.loads(row["receipt_json"]) if row is not None else {}
                # A recovered domain receipt is read from its typed outcome, not its text.
                capture.evidence = historical_evidence(
                    stored
                    if row is not None
                    and recovered is None
                    and (row["state"] == "accepted" or row["kind"] == "final")
                    else {
                        **({"result": result} if recovered is None else {"outcome": recovered}),
                        **({"invocation": stored["invocation"]} if "invocation" in stored else {}),
                    },
                    state=row["state"]
                    if row is not None and row["kind"] == "final"
                    else "accepted",
                    original_tool=original_tool,
                    kind=row["kind"] if row is not None else "tool",
                )
                capture.observe_sources(
                    tuple(capture.evidence.get("source_event_ids", ())),
                    capture.evidence.get("source_privacy_generation"),
                )
            return result

        async with self.repository.database.read_session() as session:
            row = (
                (await session.execute(select(effects).where(effects.c.effect_key == key)))
                .mappings()
                .first()
            )
        if row is not None and row["state"] == "accepted":
            value = json.loads(row["receipt_json"])
            if isinstance(value.get("result"), str):
                media_ref = value.get("media_result_ref")
                if media_ref is not None:
                    if not isinstance(media_ref, str):
                        raise JournalUnavailable("work_effect_media_corrupt")
                    try:
                        payload = await self.objects.get(media_ref)
                        blobs = {
                            digest: await self.objects.get_bytes(digest)
                            for digest in references(payload)
                        }
                        images = tuple(ChatImage(**image) for image in hydrate(payload, blobs))
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        raise JournalUnavailable("work_effect_media_missing") from exc
                    return recorded_result(MediaResultText(value["result"], images))
                return recorded_result(str(value["result"]))
            if value.get("transport_accepted"):
                return recorded_result(
                    json.dumps({"ok": True, "receipt": value, "replay_forbidden": True})
                )
        from yuki.runtime.effect_outcomes import execution_evidence, recorded_tool

        if row is None and direct_source is not None:
            if recorded_tool(original_tool) == "send":
                delivery = await self._direct_delivery(direct_source, key)
                if delivery is not None:
                    return recorded_result(delivery)
            # A direct call could run before the first Work existed. Missing
            # Work evidence alone therefore proves neither success nor failure.
            return recorded_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "execution_outcome_unknown",
                        "uncertain": True,
                        "replay_forbidden": True,
                        "effect_key": key,
                    }
                )
            )
        if (
            row is None
            or (
                row["state"] == "failed"
                and json.loads(row["receipt_json"]).get("error") == "never_dispatched"
            )
            or (
                row["state"] == "prepared"
                and await self.repository.undispatched_intent(row["work_id"], key)
            )
        ):
            return recorded_result(
                json.dumps(
                    {
                        "ok": False,
                        "error": "never_dispatched",
                        "message": "原调用没有派发，也不会重放；需要时重新决定并调用。",
                        "executed": False,
                    }
                )
            )
        value = json.loads(row["receipt_json"])
        invocation = value.get("invocation", {})
        reference = invocation.get("original_domain_ref")
        if invocation.get("version") == 1:
            from yuki.runtime.effect_queries import RuntimeEffectQueries

            queries = RuntimeEffectQueries(self.repository.database)
            outcome = None
            if isinstance(reference, str) and reference.startswith("memory:"):
                outcome = await queries.inspect_memory_mutation(
                    reference=reference, operation_key=key
                )
            elif isinstance(reference, str) and reference.startswith("local_device:"):
                outcome = await queries.inspect_local_operation(
                    reference=reference, work_id=row["work_id"], operation_key=key
                )
            elif recorded_tool(str(invocation.get("tool_id"))) == "use_coding_agent" and (
                invocation.get("action") in {"steer", "respond", "answer", "cancel", "detach"}
            ):
                outcome = await queries.inspect_native_operation(
                    work_id=row["work_id"], operation_key=key, action=invocation["action"]
                )
            elif isinstance(reference, str) and reference.startswith("move:"):
                from yuki.runtime.work_moves import move_tool_result, moves

                async with self.repository.database.read_session() as reader:
                    location = (
                        (
                            await reader.execute(
                                select(moves).where(
                                    moves.c.id == reference.removeprefix("move:"),
                                    moves.c.command_key == key,
                                )
                            )
                        )
                        .mappings()
                        .one_or_none()
                    )
                    if location:
                        return recorded_result(json.dumps(await move_tool_result(reader, location)))
            elif reference == "goal:" + row["work_id"]:
                # Naming and this reference committed together before the
                # generic tool result could be lost. Never reapply as a new root.
                return recorded_result(
                    json.dumps(
                        {"id": row["work_id"], "status": "running", "replay_forbidden": True}
                    )
                )
            elif isinstance(reference, str) and reference.startswith("assignment:"):
                # The reference was committed with this exact original start.
                # Later completion or cancellation cannot undo its admission.
                return recorded_result(
                    json.dumps(
                        {
                            "id": reference.removeprefix("assignment:"),
                            "status": "queued",
                            "current_task": row["work_id"],
                            "replay_forbidden": True,
                        }
                    )
                )
            elif recorded_tool(str(invocation.get("tool_id"))) in {
                "start_subtask",
                "message_task",
                "manage_task",
            }:
                # A subtask tool aimed at a native executor registers its operation
                # under this call key; its original receipt is read, not replayed.
                outcome = await queries.inspect_delegation_operation(
                    work_id=row["work_id"], operation_key=key
                )
            if outcome is not None:
                return recorded_result(
                    json.dumps(
                        {
                            **outcome.model_payload(),
                            **({"original_domain_ref": reference} if reference else {}),
                            "work_effect_state": row["state"],
                            "replay_forbidden": True,
                        },
                        ensure_ascii=False,
                    ),
                    recovered=execution_evidence(
                        outcome,
                        tool=str(invocation.get("tool_id")),
                        side_effecting=True,
                        arguments=json.dumps({"action": invocation.get("action")}),
                    ),
                )
            original = (
                await queries.inspect_social_operation(
                    reference=reference, work_id=row["work_id"], operation_key=key
                )
                if isinstance(reference, str)
                else None
            )
            if original is not None:
                return recorded_result(
                    json.dumps(
                        {
                            "ok": original["status"] in {"succeeded", "accepted"},
                            "data": original,
                            "original_domain_ref": reference,
                            "uncertain": original["status"] == "uncertain",
                            "work_effect_state": row["state"],
                            "replay_forbidden": True,
                        },
                        ensure_ascii=False,
                    )
                )
        from hashlib import sha256

        from yuki.sandbox.db_models import SandboxTaskRunModel

        request_id = sha256(key.encode()).hexdigest()
        async with self.repository.database.read_session() as session:
            task = await session.get(SandboxTaskRunModel, request_id)
            if task is not None and task.run_id:
                completion = json.loads(task.completion_json or "{}")
                return recorded_result(
                    json.dumps(
                        {
                            "ok": True,
                            "data": {
                                **json.loads(task.progress_json),
                                **completion,
                                "run_id": task.run_id,
                                "request_id": request_id,
                                "pending": task.status != "completed",
                                "detail": "已恢复原执行标识，查询该 run_id，不重新执行命令。",
                            },
                        },
                        ensure_ascii=False,
                    )
                )
            if task is not None:
                progress = json.loads(task.progress_json)
                if progress.get("kind") in {"external_agent", "acp_prompt"}:
                    return recorded_result(
                        json.dumps(
                            {
                                "ok": False,
                                "data": {
                                    "error": "execution_outcome_unknown",
                                    "uncertain": True,
                                    "request_id": request_id,
                                    **{
                                        name: progress[name]
                                        for name in (
                                            "kind",
                                            "operation_id",
                                            "instance_id",
                                            "session_id",
                                            "execution_id",
                                            "resource_request_id",
                                            "peer_id",
                                        )
                                        if name in progress
                                    },
                                },
                                "replay_forbidden": True,
                                "detail": (
                                    "查询原资源和操作；会话不等于某次执行，不重发未知调用。"
                                ),
                            },
                            ensure_ascii=False,
                        )
                    )
        return recorded_result(
            json.dumps(
                {
                    "ok": False,
                    "error": "execution_outcome_unknown",
                    "uncertain": True,
                    "replay_forbidden": True,
                    "detail": "核对原执行回执或产物；禁止再次执行原副作用。",
                },
                ensure_ascii=False,
            )
        )

    async def record_effect(
        self,
        key: str,
        state: str,
        receipt: dict[str, Any],
        *,
        media_source: tuple[str, int, int] | None = None,
    ) -> None:
        """Publish immutable pixels with the existing receipt, before its writer."""
        images = result_images(receipt.get("result"))
        if not images:
            await self.repository.record_effect(key, state, receipt)
            return
        async with self.repository.database.read_session() as reader:
            work_id = await reader.scalar(
                select(effects.c.work_id).where(effects.c.effect_key == key)
            )
        if work_id is None:
            raise WorkConflict("work_effect_missing")
        await self.objects.refresh_policy()
        # Other calls can be preparing media for the same Work. Only this receipt
        # may publish its files. The database still owns the common GC fence.
        objects = ProtocolStore(self.repository.database, policy=self.objects.policy)
        blobs: dict[str, bytes] = {}
        prepared = externalize([asdict(image) for image in images], blobs)
        for digest, content in blobs.items():
            if await objects.put_bytes(content) != digest:
                raise JournalUnavailable("work_effect_media_corrupt")
        media_ref = await objects.put(prepared)
        private_receipt = {
            **receipt,
            "result": str(receipt["result"]),
            "media_result_ref": media_ref,
        }
        async with objects.publication(work_id) as prepared_protocol:
            await self.repository.record_effect(
                key,
                state,
                private_receipt,
                prepared_protocol=prepared_protocol,
                protocol_policy=objects.policy,
                media_source=media_source,
            )

    async def effect_state(self, key: str) -> str | None:
        """Read the original effect state without dispatching or changing it."""
        async with self.repository.database.read_session() as session:
            return await session.scalar(select(effects.c.state).where(effects.c.effect_key == key))
