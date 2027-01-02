"""One fenced work activation's dispatch and per-call recovery checkpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Set
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.capabilities.invocation import (
    direct_operation_id,
)
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import (
    ChatMessage,
    ChatTool,
    FunctionCallOutput,
    ToolCall,
    ToolFunction,
    prompt_json,
)
from yuki.execution_trace.phases import model_detail
from yuki.execution_trace.tool_disposition import record_tool_disposition
from yuki.llm.request_media import is_tool_media_observation
from yuki.persistence.database import write_failure_committed, write_failure_retryable
from yuki.runtime.effect_outcomes import (
    ResultCapture,
    current_result_capture,
    readonly_call_signature,
)
from yuki.runtime.work_journal import (
    JournalSnapshot,
    JournalUnavailable,
    WorkJournal,
    admission_action,
    decode_transcript,
    encode_transcript,
)
from yuki.runtime.work_layout import WakeLayout
from yuki.runtime.work_repository import WorkCapacityError, WorkConflict
from yuki.runtime.work_schema_v1 import inputs
from yuki.services.context_boundary import PreparedContextBoundary, Publication
from yuki.services.turn_transcript import (
    TurnTranscript,
    recorded_response,
    tool_result_evidence,
)
from yuki.web.base import WebSearchValidationError, normalize_public_url

if TYPE_CHECKING:
    from yuki.runtime.work_control import WorkControl
    from yuki.runtime.work_source_guard import WorkSourceGuard
    from yuki.services.context_compaction import PublicCompactContext

logger = logging.getLogger(__name__)


class WorkSession:
    def __init__(self, control: WorkControl, contract: str) -> None:
        self.control = control
        self.journal = WorkJournal(
            control.repository, storage_policy=control.deployment.storage_policy
        )
        self.contract = contract
        self.manifest_revision = ""
        self.definitions: tuple[ChatTool, ...] = ()
        self.plugin_contracts: dict[str, str] = {}
        # Only for settling an old response before the fresh chain starts.
        self.prior_manifest: dict[str, Any] | None = None
        self.cutover_initial: TurnTranscript | None = None
        self.settling_contract: str | None = None
        self.before_admission: set[str] = set()
        self.transcript: TurnTranscript | None = None
        self.source_revision = 0
        self.source_guard: WorkSourceGuard | None = None
        self.pending: list[dict[str, Any]] = []
        self.interrupted_batch = False
        self.pending_fragment_event_id: int | None = None
        # Only this response's exact reuse links live in its pending checkpoint.
        self.pending_readonly_keys: dict[str, str] = {}
        self.event_ids: list[int] = []
        self.source_keys: list[str] = []
        self.input_ids: list[int] = []
        self.sequence = 0
        self.progress: dict[str, Any] = {}
        self.wake_layout: WakeLayout | None = None
        self.handoff_work_id: str | None = None
        self.uses_recovery_transcript = False
        self.public_event_ids: set[int] = set()
        self.dispatch_boundary: PreparedContextBoundary | None = None

    def record_search_sources(self, sources: list[tuple[str, str] | tuple[str, str, str]]) -> None:
        """Keep bounded public search observations across a provider chain change."""
        retained = list(self.progress.get("portable_search", []))
        seen = {item.get("url") for item in retained if isinstance(item, dict)}
        for source in sources:
            url, title = source[:2]
            snippet = source[2] if len(source) > 2 else ""
            try:
                url = normalize_public_url(url)
            except WebSearchValidationError:
                continue
            if url in seen:
                continue
            if len(snippet) > 512 or len(title) > 200:
                self.progress["portable_search_truncated"] = True
            retained.append({"url": url, "title": title[:200], "snippet": snippet[:512]})
            seen.add(url)
        if len(retained) > 16:
            self.progress["portable_search_truncated"] = True
        self.progress["portable_search"] = retained[-16:]

    async def restore(  # noqa: C901, PLR0912
        self,
        initial: TurnTranscript,
        *,
        visible_event_ids: Set[int] = frozenset(),
        public_compaction: PublicCompactContext | None = None,
    ) -> TurnTranscript:
        control = self.control
        self.public_event_ids = set(visible_event_ids)
        with model_detail("work_restore_source_read"):
            async with control.repository.database.read_session() as session:
                source = (
                    await session.execute(
                        select(
                            CanonicalConversationModel.generation,
                            CanonicalConversationModel.prompt_source_revision,
                        ).where(CanonicalConversationModel.id == control.lease.conversation_id)
                    )
                ).one_or_none()
                if source is None or source.generation != control.lease.generation:
                    raise WorkConflict("work_source_generation_changed")
                self.source_revision = source.prompt_source_revision
        recovery = control.take_protocol_recovery()
        loaded: JournalSnapshot | None
        if (
            recovery is not None
            and control.current is not None
            and recovery.snapshot.record is not None
            and recovery.snapshot.record["work_id"] == control.current["id"]
            and recovery.snapshot.record["contract"] == self.contract
        ):
            loaded = recovery.snapshot
            self.journal = recovery.journal
        else:
            loaded = (
                await self.journal.load(
                    control.lease, control.current["id"], self.contract, source_control=control
                )
                if control.current
                else None
            )
        self.uses_recovery_transcript = False
        row = loaded.record if loaded else None
        if loaded:
            self.handoff_work_id = loaded.handoff_work_id
            # A change of evidence can discard the old prompt, never undo
            # the refusal to dispatch a call on the original Work.
            if loaded.interrupted_dispatch:
                self.progress["interrupted_dispatch"] = True
            if loaded.unobserved_receipts:
                self.progress["unobserved_receipts"] = list(loaded.unobserved_receipts)
            if loaded.reason == "contract_changed" and loaded.provider_paused:
                # The only safe continuation is the actual paused provider's
                # private checkpoint. Preserve it until that contract returns.
                raise JournalUnavailable("work_provider_pause_contract_changed")
        if loaded and loaded.reason in {"contract_changed", "source_changed", "lost_response"}:
            self.progress["chain_links"] = [
                {"from": loaded.previous_chain, "to": initial.chain_id, "reason": loaded.reason}
            ]
        self.transcript = initial
        if loaded and loaded.reason in {"contract_changed", "lost_response"}:
            # New static contract or unbought lost response, original task. A fresh
            # wakeup is not a replacement for the task that owned the previous chain.
            if loaded.task_material is not None:
                self.progress["task_material"] = deepcopy(loaded.task_material)
            if loaded.portable_search:
                self.record_search_sources(
                    [
                        (item["url"], item["title"], item.get("snippet", ""))
                        for item in loaded.portable_search
                    ]
                )
                if loaded.portable_search_truncated:
                    self.progress["portable_search_truncated"] = True
                initial.append(
                    ChatMessage(
                        role="user",
                        content=(
                            "[跨模型搜索观察：以下是上轮已成功搜索返回的公开 URL、标题和"
                            "有界摘要。]\n"
                            + prompt_json(
                                {
                                    "sources": self.progress["portable_search"],
                                    "truncated": bool(
                                        self.progress.get("portable_search_truncated")
                                    ),
                                },
                                separators=None,
                            )
                        ),
                    )
                )
        if not row and control.current and loaded and loaded.reason != "fresh":
            await control.refresh_effects()
            evidence = control.known_effects
            initial.append(
                ChatMessage(
                    role="user",
                    content=(
                        "[持续工作恢复：使用当前获准上下文接续原工作。"
                        "以下为已记录执行证据；状态不明的执行先查原 run_id，"
                        "不能盲目重跑或重复发送。]\n" + prompt_json(evidence, separators=None)
                    ),
                )
            )
        if (
            loaded
            and not row
            and loaded.reason in {"contract_changed", "source_changed"}
            and loaded.pending_calls
        ):
            # The old provider's response cannot be replayed on this chain. Audit
            # each original effect key instead; the original unknown call never
            # acquires permission to dispatch again.
            pending_audit: list[dict[str, Any]] = []
            assert loaded.previous_chain is not None
            await self._check_original_admission(
                loaded.pending_calls, loaded.previous_chain, loaded.pending_sequence
            )
            for call in loaded.pending_calls:
                key = await self._pending_result_key(
                    call,
                    direct_operation_id(loaded.previous_chain, loaded.pending_sequence, call["id"]),
                    chain_id=loaded.previous_chain,
                    sequence=loaded.pending_sequence,
                )
                state = await self.journal.effect_state(key)
                capture = ResultCapture(control.current["id"] if control.current else "", key)
                token = current_result_capture.set(capture)
                try:
                    await self.journal.effect_result(
                        key,
                        original_tool=call["name"],
                        direct_source=control if call["id"] in self.before_admission else None,
                    )
                finally:
                    current_result_capture.reset(token)
                if capture.evidence is None:
                    raise JournalUnavailable("original_effect_evidence_missing")
                outcome = dict(capture.evidence)
                outcome.setdefault("tool", call["name"])
                outcome["effect_key"] = key
                control.observe_evidence(outcome)
                run_id = outcome.get("run_id")
                if not isinstance(run_id, str) or not run_id:
                    run_id = None
                if outcome.get("uncertain"):
                    status = "unknown"
                elif outcome.get("executed") is False:
                    status = "not_dispatched"
                elif state == "accepted" or outcome.get("operation_id"):
                    status = "recorded"
                else:
                    status = "unknown"
                pending_audit.append(
                    {
                        "tool": call["name"],
                        "effect_key": key,
                        "run_id": run_id,
                        **{
                            key: outcome[key]
                            for key in ("request_id", "resource_request_id", "operation_id")
                            if key in outcome
                        },
                        "status": status,
                        "replay_forbidden": True,
                    }
                )
            await self._settle_interruption()
            initial.append(
                ChatMessage(
                    role="user",
                    content=(
                        "[旧模型链未配对调用的原始执行状态；这是后端按原 effect ID 只读对账，"
                        "不能重新发送或执行旧调用。unknown 必须先核验原回执。]\n"
                        + prompt_json(pending_audit, separators=None)
                    ),
                )
            )
        if row:
            self.uses_recovery_transcript = True
            value = json.loads(row["payload_json"])
            # The original chain is read to settle its calls and receipts. Unsettled
            # calls, Provider pause replay and child Works continue on it; a paired
            # root Work moves onto the current public composition below.
            metadata = value.get("metadata", {})
            transcript, progress = value["transcript"], metadata.get("progress", {})
            unanswered = progress.get("context_compaction")
            if unanswered is not None and "response" not in unanswered:
                # The compaction request itself was cut: continue from the input it kept.
                original = await self._before_compaction(unanswered)
                transcript, progress = original["transcript"], original["metadata"]["progress"]
            self.transcript = decode_transcript(transcript)
            self.handoff_work_id = metadata.get("handoff_work_id")
            self.progress = {
                key: value
                for key, value in progress.items()
                if key not in {"compaction_staging", "compaction_request_tokens"}
            }
            if metadata.get("source_guard"):
                from yuki.runtime.work_source_guard import WorkSourceGuard

                self.source_guard = WorkSourceGuard.restore(metadata["source_guard"])
            self.sequence = int(metadata.get("sequence", 0))
            if value["pending"]:
                await self._check_original_admission(
                    value["pending"], self.transcript.chain_id, self.sequence
                )
            if row["contract"] != self.contract:
                self.cutover_initial = initial
                self.settling_contract = row["contract"]
                self.prior_manifest = metadata.get("pending_manifest")
            self.event_ids = list(metadata.get("event_ids", []))
            self.source_keys = list(metadata.get("source_keys", []))
            self.input_ids = list(metadata.get("input_ids", []))
            compact = self.progress.get("context_compaction")
            if compact is not None and compact.get("phase") != "paired":
                if (
                    public_compaction is not None
                    and compact.get("valid")
                    and compact.get("public") is not None
                ):
                    public_count = len(public_compaction.messages)
                    from yuki.conversation.frozen_fragments import FrozenFragments
                    from yuki.services.context_compaction import current_public_compact

                    public, summary = await current_public_compact(
                        public_compaction, compact["public"], compact["response"]
                    )
                    # The original response is already durable in the model
                    # checkpoint. Select the current public prefix for resume.
                    self.progress["context_compaction"] = {
                        **compact,
                        "public": public,
                        "response": summary,
                    }
                await self.finish_context_compaction()
                if (
                    public_compaction is not None
                    and compact.get("valid")
                    and compact.get("public") is not None
                ):
                    adopted = await public_compaction.adopt(
                        summary, public["coverage"], FrozenFragments.load(public["items"])
                    )
                    extras = initial.request().messages[public_count:]
                    # adopt returns the fresh trigger too; it is already the
                    # first item after the old public prefix.
                    extras = extras[1:]
                    initial = TurnTranscript((*adopted, *extras))
                    if self.cutover_initial is not None:
                        self.cutover_initial = initial
            await control.refresh_effects()
            # Pair recorded/unknown outcomes. A definitely undispatched call
            # still belongs to the original paid response; retain the whole
            # batch until its receipts and media are paired.
            self.pending = []
            self.pending_readonly_keys = {
                call["id"]: call["readonly_result_key"]
                for call in value["pending"]
                if "readonly_result_key" in call
            }
            paired = self.paired_call_ids()
            recovered_results = []
            recovered_calls = []
            for call in value["pending"]:
                key = await self._pending_result_key(call, self.call_key(call["id"]))
                if self.pending or (
                    row["phase"] == "response"
                    and call["id"] not in paired
                    and await self.pending_dispatch(call, key)
                ):
                    self.pending.append(call)
                    continue
                capture = ResultCapture(control.current["id"] if control.current else "", key)
                token = current_result_capture.set(capture)
                try:
                    result = await self.journal.effect_result(
                        key,
                        original_tool=call["name"],
                        direct_source=control if call["id"] in self.before_admission else None,
                    )
                finally:
                    current_result_capture.reset(token)
                if capture.evidence is None:
                    raise JournalUnavailable("original_effect_evidence_missing")
                if call["id"] not in paired:
                    self.transcript.append_result(call["id"], result)
                    recovered_calls.append((call["id"], call["name"], capture.evidence))
                recovered_results.append((call["id"], result))
                recovered_evidence = dict(capture.evidence)
                recovered_evidence.setdefault("tool", call["name"])
                recovered_evidence["effect_key"] = key
                control.observe_evidence(recovered_evidence)
            if self.pending:
                # The runner observes the entire batch, including the prefix
                # already paired above. Only fully settled batches finish here.
                self.pending = list(value["pending"])
            else:
                self.transcript.append_tool_media(tuple(recovered_results))
                for identity, name, fact in recovered_calls:
                    await record_tool_disposition(identity, name, fact, reused=True)
            if self.pending or self.progress.get("provider_pause_replay"):
                # Original calls and provider continuations keep the exact
                # input selection. Dispatch still checks current dispositions.
                presented = metadata.get("presented_events")
                if presented is None:
                    presented = set(self.event_ids).intersection(
                        await control.pending_foreground_events()
                    )
                control.presented_events.update(presented)
                control.foreground_event_id = metadata.get("foreground_event_id")
                # The old trigger belongs only to already paid fragments. A timer
                # reopening that batch has no new speaker for the next request.
                if self.pending and "foreground_event_id" not in metadata:
                    self.pending_fragment_event_id = control.source.trigger_event_id
            if not self._source_present():
                if control.current_message is not None:
                    self.transcript.append(control.current_message)
            if (
                row["phase"] in {"response", "paired"}
                and not self.pending
                and not self.progress.get("provider_pause_replay")
            ):
                # Resolve the old response against its original call keys. No old
                # tool is executed again.
                if value["pending"] and self.cutover_initial is None:
                    await self.save("paired")
                if self.cutover_initial is not None:
                    await self.rebase_business(initial, reason="contract_changed")
                    if value["pending"]:
                        await self.save("paired")
                elif not control.lease.work_id:
                    # A paired root Work continues on the current public composition:
                    # the original unobserved round is presented once as portable
                    # evidence. Never copy the creation-time chat or opaque provider
                    # continuation. A child Work appends to its private chain.
                    await self.rebase_business(initial)
        if control.current is not None:
            # Restore ownership before assembling material. Unsent staged mail
            # will arrive via pending inputs, never a second time as history.
            included = (
                list(loaded.dispatched_input_ids)
                if loaded and loaded.dispatched_input_ids
                else self.input_ids
            )
            await self.journal.recovered_inputs(control.lease, included, control.current["id"])
            if not self.uses_recovery_transcript:
                await self._append_business_material()
        trigger = control.source.trigger_event_id
        if trigger is not None and trigger not in self.event_ids:
            self.event_ids.append(trigger)
        anchor = self._source_anchor()
        if anchor is not None and anchor not in self.source_keys:
            self.source_keys.append(anchor)
        await control.reconcile_completed_children()
        await control.restore_handoff(self.handoff_work_id)
        if control.handoff_work_id is not None:
            self.transcript.append(
                ChatMessage(
                    role="user",
                    content=(
                        f"[工作交接已提交：独立请求由 {control.handoff_work_id} 负责执行和交付。"
                        "当前工作只保留自己的原目标，不得代做或重发该独立请求。]"
                    ),
                )
            )
        return self.transcript

    async def rebase_business(
        self, initial: TurnTranscript, *, reason: str = "business_resume"
    ) -> None:
        """Continue a fully paired root Work on the current public composition."""
        assert self.transcript is not None
        unobserved_round = self._unobserved_tool_round()
        previous_chain = self.transcript.chain_id
        hint = self.progress.pop("wake_layout", {})
        if reason == "business_resume":
            self.wake_layout = WakeLayout.resume(
                self.transcript.request().messages if hint else (), hint
            )
        # Preserve only Host-selected pixels still needed by the Work.
        # A legal business chain does not replay old calls, opaque state,
        # incoming images or the retired conversation text. Source/byte
        # admission is checked again on the actual next dispatch.
        selected_media = tuple(
            message
            for message in self.transcript.checkpoint_images()
            if is_tool_media_observation(message)
            and all(image.source in {"history", "workspace", "tool"} for image in message.images)
        )
        self.transcript = initial
        self.prior_manifest = None
        self.cutover_initial = None
        self.settling_contract = None
        for message in selected_media:
            self.transcript.append(message)
        for message in unobserved_round:
            self.transcript.append(message)
        self.uses_recovery_transcript = False
        self.source_guard = None
        self.progress.setdefault("chain_links", []).append(
            {"from": previous_chain, "to": initial.chain_id, "reason": reason}
        )
        # Protocol objects remain the evidence owner. Historical full
        # outputs are no longer a second copy of current working data.
        if not unobserved_round:
            self.progress.pop("model_observations", None)

    def _unobserved_tool_round(self) -> tuple[ChatMessage, ...]:  # noqa: C901
        """Portable last response/results, derived from the original journal."""
        assert self.transcript is not None
        entries = self.transcript.portable_entries()
        observations = self.progress.get("model_observations", [])
        assistant: ChatMessage | None
        if observations:
            assistant = recorded_response(observations[-1])
        else:
            # Older portable checkpoints did not record model observations.
            assistant = next(
                (
                    entry
                    for entry in reversed(entries)
                    if isinstance(entry, ChatMessage) and entry.role == "assistant"
                ),
                None,
            )
        if assistant is None or not assistant.tool_calls:
            return ()
        recorded_results = (
            {result["call_id"]: result for result in observations[-1].get("results", [])}
            if observations
            else {}
        )
        results: dict[str, str] = {}
        keys: dict[str, str] = {}
        chain_changed = any(
            link["to"] == self.transcript.chain_id for link in self.progress.get("chain_links", [])
        )
        for entry in entries:
            if isinstance(entry, FunctionCallOutput):
                results[entry.call_id] = entry.output
            elif entry.role == "tool" and entry.tool_call_id:
                results[entry.tool_call_id] = entry.content or ""
        for call in assistant.tool_calls:
            recorded_result = recorded_results.get(call.id)
            if recorded_result is not None and "effect_key" in recorded_result:
                keys[call.id] = recorded_result["effect_key"]
            elif call.id in self.pending_readonly_keys:
                keys[call.id] = self.pending_readonly_keys[call.id]
            elif call.id in results and not chain_changed:
                # Capture original protocol keys before the first chain change.
                # An older compact may have kept the raw pair but discarded its
                # original key; the new chain cannot reconstruct that identity.
                keys[call.id] = self.call_key(call.id)
            if call.id not in results and recorded_result is not None:
                results[call.id] = recorded_result["output"]
        if any(call.id not in results for call in assistant.tool_calls):
            raise WorkConflict("work_unobserved_result_missing")
        observation = (
            dict(observations[-1])
            if observations
            else {
                "sequence": self.sequence,
                "content": assistant.content,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": call.type,
                        "function": {
                            "name": call.function.name,
                            "arguments": call.function.arguments,
                        },
                    }
                    for call in assistant.tool_calls
                ],
            }
        )
        observation["results"] = [
            {
                **recorded_results.get(call.id, {}),
                "call_id": call.id,
                "name": call.function.name,
                "arguments": call.function.arguments,
                "output": results[call.id],
                **({"effect_key": keys[call.id]} if call.id in keys else {}),
            }
            for call in assistant.tool_calls
        ]
        # The original Host observation is already an immutable journal object.
        # Keep only this unseen round across repeated rebases, not a text tag or
        # a second seen-state. The next normal response becomes the new boundary.
        self.progress["model_observations"] = [observation]
        # This is evidence on a fresh business chain, not a transplant of the
        # old Provider protocol. Native Responses requires its own opaque call
        # items; chat tool messages cannot stand in for those items. Present the
        # same portable evidence on every dialect without reasoning/signatures.
        # Original effects, budgets and IDs remain with the immutable journal.
        return (
            tool_result_evidence(
                assistant,
                results,
                call_key=keys.get,
            ),
        )

    def _append_work_material(self, fields: dict[str, Any], pending: set[str]) -> None:
        assert self.transcript is not None
        message = ChatMessage("user", prompt_json(fields, separators=None))
        self.transcript.append(message)
        if self.wake_layout is not None:
            self.wake_layout.material = message
            self.wake_layout.fields = fields
            self.wake_layout.pending = pending

    async def _unobserved_receipts(self) -> list[dict[str, Any]]:
        """Recover only the original scoped cards, without staging another delivery."""
        ids = self.progress.get("unobserved_receipts")
        if not ids or self.control.current is None:
            return []
        lease = self.control.lease
        async with self.control.repository.database.read_session() as reader:
            rows = await reader.execute(
                select(inputs.c.id, inputs.c.payload_json)
                .where(
                    inputs.c.id.in_(ids),
                    inputs.c.conversation_id == lease.conversation_id,
                    inputs.c.generation == lease.generation,
                    inputs.c.work_id == self.control.current["id"],
                    inputs.c.kind.in_(("subagent", "completion")),
                    inputs.c.state == "consumed",
                )
                .order_by(inputs.c.id)
            )
        return [
            {"input_id": identity, "text": json.loads(payload)["text"]}
            for identity, payload in rows
        ]

    async def _append_business_material(self) -> None:
        """Private requirements and receipts; runtime_context supplies the current goal."""
        assert self.control.current is not None and self.transcript is not None
        from yuki.runtime.subagent_repository import SubagentRepository
        from yuki.runtime.work_context_note import visible_context_note

        material = deepcopy(self.progress.get("task_material", {}))
        # Read all uncovered original requirements in indexed pages. A page is
        # not a limit on the number of requirements allowed in an active Work.
        task_inputs: list[dict[str, Any]] = []
        open_inputs: list[dict[str, Any]] = []
        cursor = 0
        while page := await self.task_inputs(after_id=cursor):
            for item in page:
                event_id = item["event_id"]
                if item.pop("open", False):
                    # This is still a separate decision. Re-present its ID on
                    # rebase without staging or charging a second delivery.
                    self.control.presented_events.add(event_id)
                    if event_id not in self.event_ids:
                        self.event_ids.append(event_id)
                    if event_id in self.public_event_ids:
                        item.pop("text")
                    open_inputs.append(item)
                elif event_id not in self.public_event_ids or item.get("assigned"):
                    task_inputs.append(item)
            cursor = page[-1]["input_id"]
        foreground = (
            {
                "open_inputs": open_inputs,
                "open_inputs_instruction": (
                    "这些是工作中收到、上一轮没来得及处理的本人消息。"
                    + self.control.interjection_guidance
                ),
            }
            if open_inputs
            else {}
        )
        note = await visible_context_note(self.control, include_saved_at=True)
        original_request = await self._original_request()
        needs_original = bool(
            original_request and original_request["event_id"] not in self.public_event_ids
        )
        subtasks = await SubagentRepository(self.control.repository).overview(
            self.control.current["id"]
        )
        window, pending = await self.execution_evidence()
        receipts = await self._unobserved_receipts()
        from yuki.runtime.foreground import handover

        prior = await handover(self.control)
        fields = {
            "kind": "work_current_material",
            "work_id": self.control.current["id"],
            "task_material": material,
            "original_inputs": task_inputs,
            **foreground,
            **({"handover": prior} if prior is not None else {}),
            "original_request": original_request if needs_original else None,
            "context_note": note,
            "execution_evidence": window,
            **({"unobserved_receipts": receipts} if receipts else {}),
            **({"subtasks": subtasks} if subtasks else {}),
            "instruction": (
                "继续原目标，按回执接续；原文按需回读。业务续跑只保留当前聊天、"
                "这份工作材料和上一段尚未观察的回执，不恢复此前整段工具往返。"
                "按需用 manage_task(action=update, note=…) 保存必要发现和下一步，"
                "沿原来源 refs 留下资料。"
            ),
        }
        self._append_work_material(fields, pending)
        media_ids = {item["input_id"] for item in task_inputs}
        open_media = {item["input_id"] for item in open_inputs if "text" in item}
        media_ids.update(open_media)
        if media_ids:
            async with self.control.repository.database.read_session() as reader:
                rows = (
                    (
                        await reader.execute(
                            select(inputs).where(
                                inputs.c.id.in_(media_ids),
                                inputs.c.work_id == self.control.current["id"],
                                inputs.c.conversation_id == self.control.lease.conversation_id,
                                inputs.c.generation == self.control.lease.generation,
                            )
                        )
                    )
                    .mappings()
                    .all()
                )
            for row in rows:
                images = await self.control.repository.input_images(dict(row))
                if images:
                    label = "新消息" if row["id"] in open_media else "原要求"
                    self.transcript.append(
                        ChatMessage(
                            "user",
                            f"[{label}附件 input:{row['id']}]",
                            images=images,
                        )
                    )

    async def _original_request(self) -> dict[str, Any] | None:
        """Read the real originating request by its admitted internal identity."""
        trigger = self.control.source.trigger_event_id
        if trigger is None or self.control.source.principal_kind == "self":
            return None
        from yuki.persistence.models import ChatEventModel

        async with self.control.repository.database.read_session() as reader:
            original = await reader.get(ChatEventModel, trigger)
            if (
                original is None
                or original.canonical_conversation_id != self.control.lease.conversation_id
                or original.direction != "inbound"
            ):
                return None
            return {"event_id": original.id, "text": original.content}

    def _source_present(self) -> bool:
        anchor = self._source_anchor()
        if anchor is not None:
            return anchor in self.source_keys
        return self.control.source.trigger_event_id in self.event_ids

    def _source_anchor(self) -> str | None:
        """Use the admitted Work identity for actorless initiative and scheduled turns."""
        if self.control.source.origin not in {"self_initiative", "scheduled_automation"}:
            return None
        current = self.control.current
        if current is None:
            return None
        return str(current["source_key"])

    async def _context_versions(self) -> dict[str, Any]:
        from yuki.execution_trace.db_models import ExecutionTraceStateModel

        assert self.transcript is not None
        async with self.control.repository.database.read_session() as reader:
            source = await reader.get(
                CanonicalConversationModel, self.control.lease.conversation_id
            )
            if source is None or source.generation != self.control.lease.generation:
                raise WorkConflict("work_source_generation_changed")
            privacy = (
                await reader.scalar(
                    select(ExecutionTraceStateModel.privacy_generation).where(
                        ExecutionTraceStateModel.id == 1,
                    )
                )
                or 0
            )
        return {
            "source_revision": source.prompt_source_revision,
            "privacy_generation": privacy,
        }

    async def task_inputs(self, *, after_id: int) -> list[dict[str, Any]]:
        """Read one indexed page, while the immutable input ledger retains all originals."""
        if self.control.current is None:
            return []
        result: list[dict[str, Any]] = []
        async with self.control.repository.database.read_session() as reader:
            rows = (
                (
                    await reader.execute(
                        select(inputs)
                        .where(
                            inputs.c.work_id == self.control.current["id"],
                            inputs.c.conversation_id == self.control.lease.conversation_id,
                            inputs.c.generation == self.control.lease.generation,
                            inputs.c.state.in_(("staged", "consumed")),
                            inputs.c.kind == "message",
                            or_(
                                self.control.repository._business_input_clause(),
                                inputs.c.disposition.in_(("open", "closed", "sending", "answered")),
                            ),
                            inputs.c.id > after_id,
                            func.json_extract(inputs.c.payload_json, "$.signal").is_(None),
                        )
                        .order_by(inputs.c.id)
                        .limit(16)
                    )
                )
                .mappings()
                .all()
            )
        for row in rows:
            payload = json.loads(row["payload_json"])
            item = {
                "input_id": row["id"],
                "event_id": row["event_id"],
                "text": payload.get("text", ""),
            }
            if row["disposition"] == "open":
                item["open"] = True
            else:
                item["source_key"] = row["source_key"]
                if row["disposition"] == "answered":
                    item["answered"] = True
            # One event can carry several instructions. Its appearance in
            # public history does not convey this Work's explicit assignment.
            if payload.get("origin") == "work_reply" and item["text"] != payload.get("source_text"):
                item["assigned"] = True
            result.append(item)
        return result

    async def execution_evidence(self) -> tuple[list[dict[str, Any]], set[str]]:
        """The Work tree's recent receipts and all unresolved facts, with their keys."""
        assert self.control.current is not None
        return await self.control.repository.effect_window(
            self.control.lease, self.control.current["id"], limit=32
        )

    async def prepare_context_compaction(
        self,
        initial: tuple[ChatMessage, ...],
        retained: tuple[ChatMessage, ...],
        public: dict[str, Any] | None = None,
    ) -> None:
        """Keep the original input before dispatching its maintenance request."""
        from datetime import datetime, timedelta, timezone

        assert self.transcript is not None
        guard = await self._context_versions()
        original = await self.journal.objects.manifest(
            {
                "transcript": encode_transcript(self.transcript),
                "pending": self.pending,
                "metadata": {
                    "sequence": self.sequence,
                    "event_ids": self.event_ids,
                    "source_keys": self.source_keys,
                    "input_ids": self.input_ids,
                    "progress": deepcopy(self.progress),
                    "source_guard": self.source_guard.snapshot() if self.source_guard else None,
                },
            }
        )
        # Preserve the last original call keys before adopting a new chain.
        if not self._unobserved_tool_round():
            self.progress.pop("model_observations", None)
        self.progress["context_compaction"] = {
            "previous_protocol_ref": await self.journal.objects.put(original),
            "prefix": encode_transcript(TurnTranscript(initial)),
            "retained": encode_transcript(TurnTranscript(retained)),
            "source_revision": guard["source_revision"],
            "privacy_generation": guard["privacy_generation"],
            "public": public,
        }
        if public is None:
            self.progress["context_compaction"]["input_prepared_at"] = datetime.now(
                timezone(timedelta(hours=8))
            ).isoformat()
        sequence = self.transcript.request()
        if sequence.layout_public_initial is not None:
            self.progress["context_compaction"]["layout"] = {
                "public": encode_transcript(TurnTranscript(sequence.layout_public_initial)),
                "host": encode_transcript(TurnTranscript(sequence.layout_host_initial)),
                "inputs": encode_transcript(TurnTranscript(sequence.layout_current_inputs)),
            }

    async def _before_compaction(self, state: dict[str, Any]) -> dict[str, Any]:
        """The checkpoint this compaction was prepared from."""
        manifest = await self.journal.objects.get(state["previous_protocol_ref"])
        return await self.journal.objects.hydrate(manifest)

    async def finish_context_compaction(self) -> TurnTranscript:
        """Publish an already durable response; never dispatch another model."""
        state = self.progress["context_compaction"]
        summary = state.get("response")
        if summary is None:
            raise JournalUnavailable("context_compaction_outcome_unknown")
        from yuki.services.context_compaction import (
            compacted_transcript,
            public_compact_publication,
        )

        original = self.transcript
        old_progress = deepcopy(self.progress)
        publication = None
        if state.get("valid"):
            self.transcript = compacted_transcript(state)
            if state.get("public") is not None:
                from yuki.conversation.projections import PromptProjectionRepository

                self.progress.pop("wake_layout", None)
                publication = await public_compact_publication(
                    PromptProjectionRepository(self.control.repository.database),
                    state["public"],
                    summary,
                )
            else:
                material = self.progress.setdefault("task_material", {})
                material["execution_checkpoint"] = summary
                if "input_prepared_at" in state:
                    material["execution_checkpoint_input_prepared_at"] = state["input_prepared_at"]
                else:
                    # An older paid summary has no known input time.
                    material.pop("execution_checkpoint_input_prepared_at", None)
            self.progress.setdefault("chain_links", []).append(
                {
                    "from": original.chain_id if original else None,
                    "to": self.transcript.chain_id,
                    "reason": "compact",
                }
            )
            self.progress.pop("context_compaction", None)
        else:
            hydrated = await self._before_compaction(state)
            self.transcript = decode_transcript(hydrated["transcript"])
            state["phase"] = "paired"
        try:
            await self.save(
                "paired",
                compaction_versions=(state["source_revision"], state["privacy_generation"]),
                publication=publication,
            )
        except BaseException:
            self.transcript = original
            self.progress = old_progress
            raise
        assert self.transcript is not None
        return self.transcript

    def call_key(self, call_id: str) -> str:
        assert self.transcript is not None
        return direct_operation_id(self.transcript.chain_id, self.sequence, call_id)

    async def _check_original_admission(
        self, calls: list[dict[str, Any]] | tuple[dict[str, str], ...], chain: str, sequence: int
    ) -> None:
        """Direct calls can precede a successful start, even in one response."""
        assert self.control.current is not None
        checkpoint = json.loads(self.control.current["checkpoint_json"])
        if self.control.lease.work_id or checkpoint.get("admission") == "host_execution":
            return
        for index, call in enumerate(calls):
            if admission_action(call) is None:
                continue
            key = direct_operation_id(chain, sequence, call["id"])
            if checkpoint.get("admission_call") == key and self.uses_recovery_transcript:
                # This exact paid response admitted the owner. Its remaining
                # starts still refer to the same user event after a restart.
                self.control.admission_calls = tuple(
                    ToolCall(item["id"], ToolFunction(item["name"], item["arguments"]))
                    for item in calls
                )
            if await self.journal.effect_state(key) == "accepted":
                self.before_admission = {prior["id"] for prior in calls[:index]}
                return

    async def pending_dispatch(self, call: dict[str, Any], key: str) -> bool:
        """Only a missing post-admission effect or an unspent T1 may run."""
        if "readonly_result_key" in call:
            return False
        state = await self.journal.effect_state(key)
        if state is None:
            return call["id"] not in self.before_admission
        assert self.control.current is not None
        return state == "prepared" and await self.control.repository.undispatched_intent(
            self.control.current["id"], key
        )

    async def finish_cutover(self) -> None:
        self.pending_fragment_event_id = None
        if self.cutover_initial is not None:
            await self.rebase_business(self.cutover_initial, reason="contract_changed")
            await self._append_business_material()

    @staticmethod
    def declaration_key(call: ToolCall) -> str:
        """An older paid resume with event_id but no text was never a valid transfer."""
        name = call.function.name
        if name == "manage_task":
            try:
                args = json.loads(call.function.arguments)
            except ValueError:
                return name
            if (
                isinstance(args, dict)
                and args.get("action") == "resume"
                and args.get("event_id") is not None
                and args.get("text") is None
            ):
                return "manage_task:resume_event"
        return name

    def declaration_hashes(self, calls: tuple[ToolCall, ...]) -> dict[str, str]:
        """Keep the binding for each paid operation, including mixed resume batches."""
        names = {call.function.name for call in calls}
        hashes = {
            tool.name: hashlib.sha256(
                repr((replace(tool, description=""), self.plugin_contracts.get(tool.name))).encode()
            ).hexdigest()
            for tool in self.definitions
            if tool.name in names
        }
        return {
            self.declaration_key(call): hashes[call.function.name]
            for call in calls
            if call.function.name in hashes
        }

    def paired_call_ids(self) -> set[str]:
        """Read only this response's pairing; Provider IDs may repeat later."""
        from yuki.domain.messages import ProviderContinuation

        assert self.transcript is not None
        paired = set()
        for entry in reversed(self.transcript.entries()):
            if isinstance(entry, ProviderContinuation) or (
                isinstance(entry, ChatMessage) and entry.role == "assistant"
            ):
                break
            if isinstance(entry, FunctionCallOutput):
                paired.add(entry.call_id)
            elif entry.role == "tool" and entry.tool_call_id is not None:
                paired.add(entry.tool_call_id)
        return paired

    async def _pending_result_key(  # noqa: C901
        self,
        call: dict[str, Any],
        original: str,
        *,
        chain_id: str | None = None,
        sequence: int | None = None,
    ) -> str:
        """Follow only a Host-persisted readonly link owned by this original Work."""
        key = call.get("readonly_result_key")
        if key is None:
            return original
        if not isinstance(key, str) or not key:
            raise JournalUnavailable("work_readonly_reuse_corrupt")
        assert self.transcript is not None
        expected_chain = self.transcript.chain_id if chain_id is None else chain_id
        maximum = self.sequence if sequence is None else sequence
        hashed = key.startswith("invocation:v1:")
        try:
            if hashed:
                digest = key.removeprefix("invocation:v1:")
                if len(digest) != 64 or set(digest) - set("0123456789abcdef"):
                    raise ValueError("invalid readonly identity")
            else:
                # Provider IDs after these two Host fields stay opaque. The
                # current alias may itself use a hash, so read its trusted
                # chain/sequence from the restored journal, not its key text.
                chain, original_sequence, identity = key.split(":", 2)
                if (
                    chain != expected_chain
                    or not 0 <= int(original_sequence) <= maximum
                    or not identity
                ):
                    raise ValueError("invalid readonly source")
        except ValueError as exc:
            raise JournalUnavailable("work_readonly_reuse_corrupt") from exc
        from yuki.runtime.work_schema_v1 import effects

        assert self.control.current is not None
        async with self.control.repository.database.read_session() as reader:
            row = (
                (
                    await reader.execute(
                        select(effects).where(
                            effects.c.effect_key == key,
                            effects.c.work_id == self.control.current["id"],
                        )
                    )
                )
                .mappings()
                .first()
            )
        # A crash before the representative dispatched is still not permission
        # to run it, nor evidence that this alias succeeded.
        if row is None:
            return original
        if row["state"] != "accepted":
            return original
        receipt = json.loads(row["receipt_json"])
        if hashed:
            metadata = receipt.get("invocation")
            if (
                not isinstance(metadata, dict)
                or metadata.get("version") != 1
                or metadata.get("operation_id") != key
                or metadata.get("owner_execution_id") != self.control.current["id"]
                or metadata.get("chain_id") != expected_chain
                or type(metadata.get("request_sequence")) is not int
                or not 0 <= metadata["request_sequence"] <= maximum
                or not isinstance(metadata.get("provider_call_id"), str)
                or not metadata["provider_call_id"]
                or direct_operation_id(
                    metadata["chain_id"], metadata["request_sequence"], metadata["provider_call_id"]
                )
                != key
            ):
                raise JournalUnavailable("work_readonly_reuse_corrupt")
        outcome = receipt.get("outcome", {})
        if (
            not isinstance(outcome, dict)
            or outcome.get("side_effecting") is not False
            or outcome.get("tool") != call["name"]
            or outcome.get("readonly_call_signature")
            != (
                call.get("readonly_call_signature")
                or readonly_call_signature(call["name"], call.get("arguments", ""))
            )
        ):
            raise JournalUnavailable("work_readonly_reuse_corrupt")
        return key

    async def _settle_interruption(self) -> None:
        """Pairing and source-change audits both settle the original response."""
        if not self.interrupted_batch:
            return
        if self.control.accepted_ending() == "completed":
            await self.control.retire_accepted()
        self.progress["interrupted_dispatch"] = True
        self.interrupted_batch = False

    async def save_failed_request(self) -> None:
        """The paired checkpoint owns this batch even though the model failed.

        A new arrival must still wake the Work. Only retire the batch included
        in this request, in the transaction that makes it recoverable.
        """
        attempt = self.control.staged_attempt

        async def retire(writer: AsyncSession) -> None:
            if attempt is not None:
                await self.control.repository.consume(self.control.lease, attempt, writer=writer)

        await self.save("paired", publication=retire if attempt is not None else None)
        self.control.staged_attempt = None
        self.control.staged_public_inputs = {}

    async def save(
        self,
        phase: str,
        calls: tuple[ToolCall, ...] = (),
        *,
        compaction_versions: tuple[int, int] | None = None,
        publication: Publication | None = None,
        work_id: str | None = None,
    ) -> None:
        """Publish this activation's checkpoint for its current Work.

        ``work_id`` names a Work that ``publication`` admits in the same writer.
        """
        candidate = self.dispatch_boundary if phase == "dispatched" else None
        if phase == "paired":
            await self._settle_interruption()
            if "interrupted_dispatch" in self.progress and self.control.accepted is not None:
                self.progress.pop("interrupted_dispatch")
        if candidate is not None:
            candidate.stage()

        async def publish(writer: AsyncSession) -> None:
            if candidate is not None:
                await candidate.publication(writer)
            if publication is not None:
                await publication(writer)

        try:
            await self._save(
                phase,
                calls,
                compaction_versions=compaction_versions,
                publication=publish if candidate is not None else publication,
                work_id=work_id,
            )
        except BaseException:
            if candidate is not None:
                candidate.rollback()
                self.dispatch_boundary = None
            raise
        if candidate is not None:
            candidate.finalize()
            self.dispatch_boundary = None

    async def _save(  # noqa: C901
        self,
        phase: str,
        calls: tuple[ToolCall, ...] = (),
        *,
        compaction_versions: tuple[int, int] | None = None,
        publication: Publication | None = None,
        work_id: str | None = None,
    ) -> None:
        if work_id is None:
            if self.control.current is None:
                return
            work_id = str(self.control.current["id"])
        assert self.transcript is not None
        self.handoff_work_id = self.control.handoff_work_id or self.handoff_work_id
        self.pending = [
            {
                "id": call.id,
                "name": call.function.name,
                "arguments": call.function.arguments,
                **(
                    {"readonly_result_key": self.pending_readonly_keys[call.id]}
                    if phase == "response" and call.id in self.pending_readonly_keys
                    else {}
                ),
            }
            for call in calls
        ]
        pending_metadata: dict[str, Any] = (
            {
                "presented_events": sorted(self.control.presented_events),
                "foreground_event_id": self.control.foreground_event_id,
            }
            if self.pending or self.progress.get("provider_pause_replay")
            else {}
        )
        if self.pending and self.manifest_revision:
            pending_metadata["pending_manifest"] = {
                "revision": self.manifest_revision,
                "declarations": self.declaration_hashes(calls),
            }
        try:
            while True:
                try:
                    await self.journal.save(
                        self.control.lease,
                        work_id,
                        self.settling_contract or self.contract,
                        self.transcript,
                        phase=phase,
                        pending=self.pending,
                        source_revision=self.source_revision,
                        compaction_versions=compaction_versions,
                        publication=publication,
                        source_guard=self.source_guard,
                        source_actor_person_id=self.control.source.actor_person_id,
                        model_route=self.control.model_route,
                        metadata={
                            **pending_metadata,
                            "sequence": self.sequence,
                            "event_ids": list(
                                dict.fromkeys(self.event_ids[:1] + self.event_ids[-255:])
                            ),
                            "source_keys": list(
                                dict.fromkeys(self.source_keys[:1] + self.source_keys[-255:])
                            ),
                            "input_ids": self.input_ids[-256:],
                            "progress": self.progress,
                            "handoff_work_id": self.handoff_work_id,
                            "source_guard": self.source_guard.snapshot()
                            if self.source_guard is not None
                            else None,
                        },
                    )
                    break
                except OperationalError as exc:
                    if not write_failure_retryable(exc):
                        # A paid response cannot be repurchased merely because
                        # publishing it failed. The prior checkpoint and budgets
                        # remain authoritative; the new response is not durable.
                        if write_failure_committed(exc) is not False:
                            raise JournalUnavailable("work_journal_unavailable") from exc
                        raise
                    # The failed writer has rolled back and closed. Rebuild
                    # this same in-memory publication; the new transaction
                    # rechecks lease, owner and source before publishing.
                    await asyncio.sleep(0.05)
                    continue
                except WorkConflict as exc:
                    if (
                        exc.code != "work_journal_source_changed"
                        or write_failure_committed(exc) is not False
                        or compaction_versions is not None
                        or self.source_guard is None
                    ):
                        raise
                    # The failed publication/writer has closed. A conversation
                    # revision may advance for an unselected event; only the
                    # original activation and source guard can approve it.
                    await self.control.validate()
                    if not await self.source_guard.check(self.control):
                        raise
                    # Retry this same journal, never the model or tool effects.
        except ValueError as exc:
            if str(exc) in {
                "work_journal_capacity",
                "work_protocol_object_capacity",
                "work_protocol_storage_capacity",
            }:
                raise WorkCapacityError(str(exc)) from exc
            raise
