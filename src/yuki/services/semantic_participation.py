"""Host-owned participation state, human admission and autonomous selector.

Human invitations use ordinary admission; autonomous proposals register SELF Work.
Observer HTTP and source hydration finish before the short admission transaction.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from yuki_participation.controller import Controller, original_actor
from yuki_participation.models import (
    CandidateKind,
    EventMention,
    Feedback,
    HostUnitOption,
    Proposal,
    ScopedEvent,
    SourceRef,
)
from yuki_participation.observer import JevObserver, SemanticConnection
from yuki_participation.participation import ParticipationUnit, UnitBinding
from yuki_participation.self_report import SelfDelta, SelfReport
from yuki_participation.session import ObservationSession
from yuki_participation.snapshot import freeze, thaw

from yuki.admin.config_service import RuntimeConfigService
from yuki.admin.models import ConversationRuntimeConfig, RuntimeConfigSnapshot
from yuki.config import Settings
from yuki.conversation.autonomy_binding import (
    AcceptedInitiative,
    AutonomyBinding,
    AutonomyOwner,
    InitiativeSourceKind,
)
from yuki.conversation.autonomy_repository import AutonomyRepository
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    SpaceActiveRouteModel,
    SpaceBindingIngestRouteModel,
)
from yuki.conversation.initiative_sources import source_revision
from yuki.conversation.ordinary_admission import (
    OrdinaryAdmission,
    OrdinaryAdmissionConflict,
    OrdinaryAdmissionRepository,
    OrdinaryParticipationBinding,
)
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.conversation.self_initiative import validate_self_initiative
from yuki.domain.memory_config import MemoryConfigScope
from yuki.domain.messages import InboundMessage, mention_snapshots
from yuki.execution_trace.recorder import TraceRecorder, trace_span
from yuki.identity.db_models import (
    CanonicalSpaceModel,
    IdentityBindingModel,
    PresenceModel,
    SpaceBindingModel,
)
from yuki.memory.self_origin import read_self_initiative_revisions
from yuki.model_runtime.secrets import read_model_secrets
from yuki.model_runtime.semantic_observation import (
    INVALID,
    UNLOADED,
    SemanticConfigError,
    normalize_semantic_section,
    runtime_connection,
)
from yuki.persistence.database import Database
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repository_helpers import keeper_event_clause
from yuki.persistence.repository_records import EventRecord
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import SelfWorkSource, parse_work_source
from yuki.services.participation_feedback import (
    admission_continuation,
    admission_unit_binding,
    replay,
    scope_social_rows,
    settle_runs,
    sync_scope_effects,
)
from yuki.services.participation_ordinary import (
    ImplicitReason,
    PreparedContinuation,
    continuation_basis,
    continuation_sources_current,
    current_family,
    freeze_continuation,
    host_binding,
    invalid_continuation,
    invitation_basis,
    invitation_unit,
)
from yuki.services.participation_parameters import (
    DEFAULT_AUTONOMY_PARAMETERS,
    AutonomyParameters,
)
from yuki.services.participation_scope import (
    Scene,
    ScopeSession,
    actor_identity,
    frozen_source,
    sources_current,
)
from yuki.services.participation_snapshot import AsyncSnapshotStore
from yuki.services.participation_trace import TracedSemanticObserver
from yuki.services.policies import calls_by_name
from yuki.services.self_wakeup import TIMER_NOTE, timer_wakeup

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from yuki.domain.messages import ChatResponse
    from yuki.services.agent_tools import ToolRuntime


def timestamp(value: datetime) -> float:
    return value.replace(tzinfo=UTC).timestamp() if value.tzinfo is None else value.timestamp()


# An idle scope (no new input, queued observation, candidate or pending proposal) advances on
# new input or after this long. It stays well inside the 600 s event and Social receipt
# windows, and the controller draws its intrinsic arrival over the real elapsed time.
IDLE_ADVANCE_SECONDS = 60.0


class SemanticParticipationService:
    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        ledger: EventLedgerRepository,
        runtime_config: RuntimeConfigService,
        validate_turn_snapshot: Callable[[ConversationTurnSnapshot], Awaitable[bool]],
        promote: Callable[[int, OrdinaryParticipationBinding], Awaitable[object]],
        model_config_path: Path | None = None,
        traces: TraceRecorder | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.database = database
        # Idle scope due times and the timed SELF wake's slot clock; the last slot it
        # admitted (self_wakeup).
        self._clock = clock
        self._timer_slot: str | None = None
        self.settings = settings
        self.ledger = ledger
        self.runtime_config = runtime_config
        self.validate_turn_snapshot = validate_turn_snapshot
        self.repository = AutonomyRepository(self.database)
        self.work = WorkRepository(self.database)
        self.ordinary = OrdinaryAdmissionRepository(self.database)
        self._promote = promote
        self._promotions: dict[str, asyncio.Task[None]] = {}
        self._store: AsyncSnapshotStore | None = None
        self._observer: JevObserver | None = None
        self._loaded_semantic: Any = UNLOADED
        self._traces = traces
        self._sessions: dict[tuple[str, int], ScopeSession] = {}
        self._dirty: dict[str, dict[int, bool]] = {}
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._session_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._last_discovery_at = 0.0
        self._discovery_cursor = 0
        self._model_config_path = (
            model_config_path or settings.semantic_participation_model_config_file
        )
        self._model_parameters = DEFAULT_AUTONOMY_PARAMETERS
        self._model_seen_digest = ""
        self._model_active_digest = "default"
        self._model_config_error: str | None = None

    def _refresh_model_parameters(self) -> None:
        """Read one atomic profile per tick; invalid edits keep the last good profile."""
        try:
            payload = self._model_config_path.read_bytes()
        except FileNotFoundError:
            payload = None
        except OSError as exc:
            self._model_config_error = type(exc).__name__
            return
        digest = hashlib.sha256(payload).hexdigest() if payload is not None else "default"
        if digest == self._model_seen_digest:
            if digest == self._model_active_digest:
                self._model_config_error = None
            return
        self._model_seen_digest = digest
        try:
            parameters = (
                AutonomyParameters.model_validate_json(payload)
                if payload is not None
                else DEFAULT_AUTONOMY_PARAMETERS
            )
        except ValueError as exc:
            self._model_config_error = type(exc).__name__
            logger.warning("participation_model_config_invalid category=%s", type(exc).__name__)
            return
        self._model_parameters = parameters
        self._model_active_digest = digest
        self._model_config_error = None
        for item in self._sessions.values():
            item.controller.set_parameters(parameters)

    def semantic_loaded_for_compare(self) -> Any:
        return self._loaded_semantic

    def _observation_ready(self) -> bool:
        observer = self._observer
        if observer is None:
            return False
        available = getattr(observer, "available", None)
        return True if available is None else bool(available())

    def _semantic_lookup(self, keys: Mapping[str, str]) -> Callable[[str], str]:
        def lookup(name: str) -> str:
            if name in keys:
                return keys[name]
            env = os.environ.get(name, "")
            if env:
                return env
            if name == "SEMANTIC_PARTICIPATION_API_KEY":
                return self.settings.semantic_participation_api_key.get_secret_value()
            return ""

        return lookup

    async def apply_configuration(
        self,
        section: Mapping[str, Any] | None,
        keys: Mapping[str, str],
        *,
        usable: bool,
    ) -> None:
        """Install the connection selected by the current model file. No provider I/O."""

        self._loaded_semantic = section if usable else INVALID
        fields = (
            runtime_connection(
                section,
                environment_model=self.settings.semantic_participation_model,
                lookup=self._semantic_lookup(keys),
            )
            if usable
            else None
        )
        if fields is None:
            if self._observer is not None:
                self._observer.replace_connection(
                    SemanticConnection(
                        endpoint="inactive",
                        api_key="",
                        request_model="inactive",
                        response_model="inactive",
                        timeout_seconds=12,
                        name="inactive",
                        revision="",
                    )
                )
            return
        connection = SemanticConnection(**fields)
        if self._observer is None:
            self._observer = JevObserver(
                connection.api_key,
                identity=self._observer_identity,
                endpoint=connection.endpoint,
                request_model=connection.request_model,
                response_model=connection.response_model,
                timeout_seconds=connection.timeout_seconds,
                name=connection.name,
                revision=connection.revision,
            )
            await self._attach_observer()
            return
        self._observer.replace_connection(connection)

    async def _attach_observer(self) -> None:
        if self._observer is None:
            return
        async with self._session_lock:
            for item in self._sessions.values():
                if item.observation is None:
                    item.observation = ObservationSession(
                        item.controller,
                        TracedSemanticObserver(
                            self._observer, self._traces, database=self.database
                        ),
                    )

    async def reload_semantic_configuration(self) -> None:
        path = self.settings.model_profiles_file
        try:
            _secret_bytes, keys = read_model_secrets(path)
        except ValueError:
            keys = {}
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            await self.apply_configuration(None, keys, usable=True)
            return
        except OSError:
            await self.apply_configuration(None, keys, usable=False)
            return
        try:
            raw = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            await self.apply_configuration(None, keys, usable=False)
            return
        if "semantic_observation" not in raw:
            await self.apply_configuration(None, keys, usable=True)
            return
        try:
            section = normalize_semantic_section(raw["semantic_observation"])
        except SemanticConfigError:
            await self.apply_configuration(None, keys, usable=False)
            return
        await self.apply_configuration(section, keys, usable=True)

    async def start(self) -> None:
        self._refresh_model_parameters()
        self._store = await AsyncSnapshotStore.open(self.settings.semantic_participation_state_path)
        await self.reload_semantic_configuration()
        for conversation_id, generation in await self.repository.list_current_autonomous_scopes():
            scene = await self._scene(conversation_id)
            if (
                scene is not None
                and scene.generation == generation
                and (await self._policy(scene)).semantic_participation_enabled
            ):
                await self._session(scene)
                self._discovery_cursor += 1
        self._task = asyncio.create_task(self._loop(), name="semantic-participation")

    def _observer_identity(self) -> dict[str, object]:
        identity = self.settings.character_identity
        return {"display_name": identity.display_name, "aliases": identity.aliases}

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        promotions = tuple(self._promotions.values())
        for task in promotions:
            task.cancel()
        if promotions:
            await asyncio.gather(*promotions, return_exceptions=True)
        async with self._lock, self._session_lock:
            for item in self._sessions.values():
                await self._save(item)
            if self._observer is not None:
                await self._observer.aclose()
            if self._store is not None:
                await self._store.close()
                self._store = None
            self._sessions.clear()
            self._dirty.clear()

    @asynccontextmanager
    async def _event_scope(
        self,
        event_id: int,
        *,
        record: EventRecord | None = None,
        runtime: RuntimeConfigSnapshot | None = None,
    ) -> AsyncIterator[tuple[EventRecord, ScopeSession, ScopedEvent, Callable[[str], str]] | None]:
        # These immutable reads do not own a Controller. Another conversation can
        # prepare its input while the existing application lock is occupied.
        row = record if record is not None else await self.ledger.get_event(event_id)
        if row is None or not row.canonical_conversation_id:
            yield None
            return
        scene = await self._scene(row.canonical_conversation_id)
        if scene is None or not scene.enabled:
            yield None
            return
        if runtime is None:
            runtime = await self.runtime_config.snapshot(group_id=scene.space_id)
        if not runtime.conversation_policy().semantic_participation_enabled:
            yield None
            return
        async with self._lock:
            if self._store is None:
                yield None
                return
            # Preparation may have waited behind another application. Do not replace
            # a newer route/generation with the scene read before that wait.
            current = await self._scene(scene.conversation_id)
            if current is None or not current.enabled or current.generation != scene.generation:
                yield None
                return
            if current.space_id != scene.space_id:
                runtime = await self.runtime_config.snapshot(group_id=current.space_id)
            async with self._hydrated_scope(row, current, runtime) as found:
                yield found

    @asynccontextmanager
    async def _hydrated_scope(
        self,
        row: EventRecord,
        scene: Scene,
        runtime: RuntimeConfigSnapshot,
    ) -> AsyncIterator[tuple[EventRecord, ScopeSession, ScopedEvent, Callable[[str], str]] | None]:
        """Recover an owner under the existing application/session locks."""
        item = await self._session(scene)
        item.pins += 1
        try:
            await sync_scope_effects(self.database, item)
            if await self._hydrate(item, runtime=runtime) is None:
                yield None
                return
            await self._validate_boundaries(item)
            identity = await actor_identity(
                self.database, item, (row.author_person_id,) if row.author_person_id else ()
            )
            event = self._event(row, item, actor_identity=identity)
            if event is None or event.kind != "human":
                yield None
            else:
                item.controller.observe_committed_event(event)
                yield row, item, event, identity
        finally:
            item.pins -= 1

    @asynccontextmanager
    async def _admitted_scope(
        self, conversation_id: str, generation: int, event_id: int
    ) -> AsyncIterator[
        tuple[
            OrdinaryAdmission, ScopeSession, ScopedEvent, UnitBinding, Callable[[str], str] | None
        ]
        | None
    ]:
        """Apply feedback to its real admitted owner; hydrate only on cold recovery."""
        async with self._lock:
            if self._store is None:
                yield None
                return
            sources = await self.ordinary.current_sources(conversation_id, generation, (event_id,))
            if not sources:
                yield None
                return
            admission, row = sources[0]
            item = self._sessions.get((conversation_id, generation))
            if item is None:
                scene = await self._scene(conversation_id)
                if scene is None or not scene.enabled or scene.generation != generation:
                    yield None
                    return
                runtime = await self.runtime_config.snapshot(group_id=scene.space_id)
                if not runtime.conversation_policy().semantic_participation_enabled:
                    yield None
                    return
                async with self._hydrated_scope(row, scene, runtime) as found:
                    if found is None:
                        yield None
                        return
                    unit = await self._observe_admitted_input(found[1], admission, found[2])
                    yield (
                        (admission, found[1], found[2], unit, found[3])
                        if unit is not None
                        else None
                    )
                return
            item.pins += 1
            try:
                event = self._event(row, item)
                if event is None:
                    yield None
                    return
                unit = await self._observe_admitted_input(item, admission, event)
                yield (admission, item, event, unit, None) if unit is not None else None
            finally:
                item.pins -= 1

    async def _observe_admitted_input(
        self,
        item: ScopeSession,
        admission: OrdinaryAdmission,
        event: ScopedEvent,
    ) -> UnitBinding | None:
        unit = admission_unit_binding(admission)
        if unit is None or not all(
            (await sources_current(self.database, item, unit.basis)).values()
        ):
            return None
        # The admission may have committed while its derived feedback failed. Both
        # input feedback and the later hint recover that exact input idempotently.
        item.controller.observe_committed_event(event)
        item.controller.observe_unit_input(
            unit, event.ref, continuation=admission_continuation(admission)
        )
        return unit

    async def binding_for_event(
        self,
        event_id: int,
        *,
        record: EventRecord | None = None,
        runtime: RuntimeConfigSnapshot | None = None,
    ) -> OrdinaryParticipationBinding | None:
        async with self._event_scope(event_id, record=record, runtime=runtime) as found:
            if found is None:
                return None
            row, item, event, identity = found
            view = item.controller.participation_view(event, time.time(), actor_identity=identity)
            if not view.source_valid:
                return None
            matched = view.matched_unit
            if matched is not None:
                basis = continuation_basis(item, matched, event)
                if all((await sources_current(self.database, item, basis)).values()):
                    return host_binding(row, item, matched.unit, basis)
                return None
            invited = invitation_unit(item, event, actor_identity=identity)
            if invited is not None:
                basis = invitation_basis(item, event)
                if all((await sources_current(self.database, item, basis)).values()):
                    return host_binding(row, item, invited, basis)
                return None
            # A direct real input can establish its own unit. This is Host admission,
            # never an observed semantic interpretation of an unscored focus.
            if not (await sources_current(self.database, item, (event.ref,)))[event.ref]:
                return None
            return host_binding(
                row, item, ParticipationUnit(thread=event.thread, target=event.author), (event.ref,)
            )

    async def continuation_for_event(
        self,
        event_id: int,
        *,
        prepared: PreparedContinuation | None = None,
        source_basis: tuple[SourceRef, ...] = (),
    ) -> tuple[OrdinaryParticipationBinding, ImplicitReason] | None:
        """Classify an implicit source: a verified invitation first, then a matched unit."""
        async with self._event_scope(event_id) as found:
            if found is None:
                return None
            row, item, event, identity = found
            if prepared is not None and prepared.invalid_refs:
                await sources_current(self.database, item, prepared.invalid_refs)
            if source_basis and not all(
                (await sources_current(self.database, item, source_basis)).values()
            ):
                return None
            view = item.controller.participation_view(event, time.time(), actor_identity=identity)
            if not view.source_valid:
                return None
            invited = invitation_unit(item, event, actor_identity=identity)
            if invited is not None:
                basis = invitation_basis(item, event)
                if all((await sources_current(self.database, item, basis)).values()):
                    return host_binding(row, item, invited, basis), "semantic_invitation"
            matched = view.matched_unit
            if matched is not None:
                basis = continuation_basis(item, matched, event)
                if all((await sources_current(self.database, item, basis)).values()):
                    return host_binding(row, item, matched.unit, basis), "continuation"
            return None

    async def prepare_continuation(
        self,
        binding: OrdinaryParticipationBinding,
    ) -> PreparedContinuation | None:
        """Prepare this family's current facts and sources outside the writer."""
        prepared, invalid = await self._prepare_continuation(binding)
        if prepared is None or not invalid:
            return prepared
        return replace(prepared, sources_valid=False, invalid_refs=invalid)

    async def _prepare_continuation(
        self,
        binding: OrdinaryParticipationBinding,
    ) -> tuple[PreparedContinuation | None, tuple[SourceRef, ...]]:
        key = (binding.conversation_id, binding.generation)
        item = self._sessions.get(key)
        if item is None:
            return None, ()
        space_id = item.scene.space_id
        event = item.controller.state.events.get(f"event:{binding.event_id}")
        if event is None:
            return invalid_continuation(space_id), ()
        try:
            basis = tuple(
                SourceRef(event_id=source, revision=revision) for source, revision in binding.basis
            )
            unit = UnitBinding(
                scope=event.scope,
                unit=ParticipationUnit(thread=binding.unit_key, target=binding.target_hint),
                actor=event.author,
                basis=basis,
            )
        except ValueError:
            return invalid_continuation(space_id), ()
        async with self.database.read_session() as reader:
            conversation = await reader.get(CanonicalConversationModel, binding.conversation_id)
            if (
                conversation is None
                or conversation.generation != binding.generation
                or conversation.kind != "space"
                or conversation.person_id is not None
                or conversation.space_id != space_id
            ):
                return invalid_continuation(space_id), ()
            root, family = await current_family(reader, event.author)
            current = self._sessions.get(key)
            if current is None:
                return None, ()
            current_event = current.controller.state.events.get(event.ref.event_id)
            if (
                current.scene.space_id != space_id
                or current_event is None
                or current_event.ref != event.ref
                or current_event.scope != event.scope
                or current_event.author != event.author
            ):
                return invalid_continuation(space_id), ()
            return await freeze_continuation(
                reader, conversation, current, event, unit, root, family
            )

    async def continuation_matches(  # noqa: C901
        self,
        binding: OrdinaryParticipationBinding,
        prepared: PreparedContinuation | None,
        *,
        session: AsyncSession,
    ) -> bool:
        """Recheck this family's actual facts at the existing selection boundary."""
        if prepared is None:
            if (binding.conversation_id, binding.generation) in self._sessions:
                raise OrdinaryAdmissionConflict("ordinary_participation_preparation_changed")
            return False
        if not prepared.sources_valid:
            raise OrdinaryAdmissionConflict("ordinary_participation_preparation_changed")
        unit = cast(UnitBinding, prepared.unit)
        root, family = await current_family(session, unit.actor)
        if root != prepared.root or family != prepared.family:
            raise OrdinaryAdmissionConflict("ordinary_participation_preparation_changed")
        if not await continuation_sources_current(binding, prepared, session):
            raise OrdinaryAdmissionConflict("ordinary_participation_preparation_changed")
        item = self._sessions.get((binding.conversation_id, binding.generation))
        if item is None:
            return False

        event = item.controller.state.events.get(f"event:{binding.event_id}")
        versions = cast(
            dict[str, Any], item.controller.state.host_checkpoint.get("source_versions", {})
        )
        if event is None or versions.get(event.ref.event_id) != [
            event.ref.revision,
            binding.source_revision,
        ]:
            return False
        if any(
            versions.get(ref.event_id) != [ref.revision, digest]
            for ref, digest in prepared.source_digests
        ):
            raise OrdinaryAdmissionConflict("ordinary_participation_preparation_changed")
        now = time.time()
        if (
            item.controller.continuation_family_facts(event.ref, now, family=family, binding=unit)
            != prepared.facts
        ):
            raise OrdinaryAdmissionConflict("ordinary_participation_preparation_changed")

        def identity(actor: str) -> str:
            return root if actor in family else actor

        invited = invitation_unit(item, event, actor_identity=identity, family=family)
        if (
            invited is not None
            and invited.thread == binding.unit_key
            and identity(invited.target) == identity(binding.target_hint)
        ):
            return True
        return item.controller.continuation_current_for_family(
            event.ref,
            unit,
            now,
            family=family,
            actor_identity=identity,
        )

    async def continuation_current(self, binding: OrdinaryParticipationBinding) -> bool:
        """Read eligibility without borrowing a writer for controller preparation."""
        try:
            basis = tuple(
                SourceRef(event_id=key, revision=revision) for key, revision in binding.basis
            )
        except ValueError:
            return False
        while True:
            prepared = await self.prepare_continuation(binding)
            async with self.database.read_session() as reader:
                try:
                    return await self.continuation_matches(binding, prepared, session=reader)
                except OrdinaryAdmissionConflict as exc:
                    if str(exc) != "ordinary_participation_preparation_changed":
                        raise
            selected = await self.continuation_for_event(
                binding.event_id, prepared=prepared, source_basis=basis
            )
            if selected is None:
                return False

    async def on_ordinary_admitted(
        self,
        binding: OrdinaryParticipationBinding | None,
        admission: OrdinaryAdmission,
    ) -> None:
        if binding is None:
            return
        async with self._admitted_scope(
            binding.conversation_id, binding.generation, admission.event_id
        ) as found:
            if found is None:
                return
            _, item, _, _, _ = found
            await self._save(item)

    async def runtime_context(self, runtime: ToolRuntime) -> dict[str, Any] | None:  # noqa: C901, PLR0912
        """Read applied facts for the original admission, without hydration or an observer lock."""
        conversation = runtime.effective_conversation_id
        event_id = runtime.effective_trigger_event_id
        if conversation is None or event_id is None:
            return None
        snapshot = runtime.turn_snapshot
        if snapshot is not None and (conversation, snapshot.generation) not in self._sessions:
            return None
        if (
            runtime.runtime_config is not None
            and not runtime.runtime_config.conversation_policy().semantic_participation_enabled
        ):
            return None
        admission = await self.ordinary.get(
            event_id,
            conversation_id=conversation,
            generation=snapshot.generation if snapshot is not None else None,
        )
        if admission is None or admission.binding is None:
            return None
        item = self._sessions.get((admission.conversation_id, admission.generation))
        if item is None:
            return None
        identity = await actor_identity(self.database, item, (admission.actor_person_id,))
        binding = admission.binding
        reports: list[dict[str, Any]] = []
        for report in item.controller.participation_context_reports(
            binding.unit_key, binding.target_hint, actor_identity=identity
        ):
            facts: dict[str, Any] = {"actor_person_id": report.actor}
            if (hint := report.hint) is not None:
                facts["self_intent"] = {
                    "engage": hint.engage,
                    "source": hint.source.model_dump(mode="json") if hint.source else None,
                    "basis": [ref.model_dump(mode="json") for ref in hint.basis],
                    "source_at": hint.at,
                    "sequence": hint.sequence,
                }
            if (review := report.review) is not None:
                facts["semantic_review"] = {
                    "interaction": review.interaction,
                    "floor": review.floor,
                    "source": review.source.model_dump(mode="json"),
                    "source_at": review.at,
                    "source_order": review.source_order,
                    "sequence": review.sequence,
                }
                if review.boundary_scope is not None:
                    facts["semantic_review"]["boundary_scope"] = review.boundary_scope
            reports.append(facts)
        boundaries = []
        for boundary in item.controller.state.boundaries.values():
            if (
                boundary.released_by is not None
                or boundary.thread != binding.unit_key
                or (
                    not boundary.group_wide
                    and identity(boundary.target) != identity(binding.target_hint)
                )
            ):
                continue
            stop: dict[str, Any] = {
                "source": boundary.source.model_dump(mode="json"),
                "actor_person_id": boundary.author,
                "scope": "group_thread" if boundary.group_wide else "target_thread",
                "interaction": "ask_yuki_stop" if boundary.explicit_stop else "close_topic",
            }
            source = item.controller.state.seen.get(boundary.source.event_id)
            if source is not None and source.revision == boundary.source.revision:
                stop.update(source_at=source.at, source_order=source.source_order)
            boundaries.append(stop)
        if not reports and not boundaries:
            return None
        context: dict[str, Any] = {
            "thread": binding.unit_key,
            "target_person_id": binding.target_hint,
        }
        if reports:
            context["reports"] = reports
        if boundaries:
            context["boundaries"] = boundaries
        return context

    async def observe_main_response(
        self,
        runtime: ToolRuntime,
        request_sequence: int,
        response: ChatResponse,
        delta: SelfDelta | None,
    ) -> None:
        snapshot = runtime.turn_snapshot
        event_id = runtime.effective_trigger_event_id
        if delta is None or snapshot is None or event_id is None:
            return
        if not await self.validate_turn_snapshot(snapshot):
            return
        async with self._admitted_scope(
            snapshot.conversation_id, snapshot.generation, event_id
        ) as found:
            if found is None:
                return
            admission, item, event, unit, identity = found
            if identity is None:
                identity = await actor_identity(self.database, item, (event.author,))
            # Dispatch ordering is source time, not the arrival time of a late response.
            report = SelfReport(
                run_ref=admission.activation_id,
                sequence=request_sequence,
                response_id=response.provider_request_id
                or f"{admission.activation_id}:{request_sequence}",
                at=event.at,
                source=event.ref,
                delta=delta,
            )
            if delta.engage == "quiet" and runtime.visible_event_ids:
                continuations = item.controller.participation_continuation_sources(
                    unit.unit.thread,
                    admission.actor_person_id,
                    unit.unit.target,
                    (f"event:{event_id}" for event_id in runtime.visible_event_ids),
                    actor_identity=identity,
                )
                refs = {
                    event_id: continuations[f"event:{event_id}"]
                    for event_id in runtime.visible_event_ids
                    if f"event:{event_id}" in continuations
                }
                observed = await self.ordinary.current_admissions(
                    admission.conversation_id, admission.generation, tuple(refs)
                )
                covered = tuple(
                    refs[source.event_id]
                    for source in observed
                    if source.activation_id == admission.activation_id
                    and identity(source.actor_person_id) == identity(admission.actor_person_id)
                    and source.binding is not None
                    and source.binding.unit_key == unit.unit.thread
                    and identity(source.binding.target_hint) == identity(unit.unit.target)
                )
                unit = unit.model_copy(
                    update={"basis": tuple(dict.fromkeys((*unit.basis, *covered)))}
                )
            if item.controller.observe_unit_hint(unit, report, actor_identity=identity):
                await self._save(item)

    async def _promote_invitations(self, item: ScopeSession) -> None:  # noqa: C901
        callback = self._promote
        conversation = item.scene.conversation_id
        if conversation in self._promotions:
            return
        identity = await actor_identity(
            self.database,
            item,
            (candidate.event.author for candidate in item.controller.state.candidates.values()),
        )
        for candidate in tuple(item.controller.state.candidates.values()):
            event = candidate.event
            unit = invitation_unit(item, event, actor_identity=identity)
            if (
                unit is None
                or not (await sources_current(self.database, item, (event.ref,)))[event.ref]
            ):
                continue
            key, _, event_identity = event.ref.event_id.partition(":")
            if key != "event" or not event_identity.isdecimal():
                continue
            if (
                await self.ordinary.get(int(event_identity), generation=item.scene.generation)
                is not None
            ):
                item.controller.set_state_entry("consumed", event.ref.event_id, event.ref.revision)
                item.controller.remove_state_entry("candidates", event.ref.event_id)
                continue
            row = await self.ledger.get_event(int(event_identity))
            if row is None:
                continue
            basis = invitation_basis(item, event)
            if not all((await sources_current(self.database, item, basis)).values()):
                continue
            binding = host_binding(row, item, unit, basis)

            async def run(event_id: int, frozen: OrdinaryParticipationBinding) -> None:
                try:
                    await callback(event_id, frozen)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning("participation_promotion_failed category=%s", type(exc).__name__)
                finally:
                    self._promotions.pop(frozen.conversation_id, None)

            self._promotions[conversation] = asyncio.create_task(
                run(row.id, binding), name="participation-human-admission"
            )
            return

    async def health(self) -> dict[str, object]:
        return {
            "running": self._task is not None and not self._task.done(),
            "configured": self._observation_ready(),
            "model_config_error": self._model_config_error,
        }

    def observe_context(self, message: InboundMessage, *, direct: bool) -> None:
        if message.group_id and message.conversation_id and message.source_event_id:
            # Keep already queued scopes on overload. This is bounded observation work,
            # not the ordinary chat queue; a later real event can hydrate the ledger again.
            if message.conversation_id not in self._dirty and len(self._dirty) >= 128:
                return
            pending = self._dirty.setdefault(message.conversation_id, {})
            pending[message.source_event_id] = pending.get(message.source_event_id, False) or direct
            if len(pending) > 64:
                pending.pop(next(iter(pending)))

    async def _policy(self, scene: Scene) -> ConversationRuntimeConfig:
        return await self.runtime_config.participation_policy(
            group_id=scene.space_id if scene.enabled else None
        )

    async def _scene(self, conversation_id: str) -> Scene | None:
        async with self.database.read_session() as session:
            row = (
                await session.execute(
                    select(
                        CanonicalConversationModel,
                        CanonicalSpaceModel,
                        SpaceBindingModel,
                        PresenceModel,
                    )
                    .outerjoin(
                        CanonicalSpaceModel,
                        CanonicalSpaceModel.id == CanonicalConversationModel.space_id,
                    )
                    .outerjoin(
                        SpaceActiveRouteModel,
                        SpaceActiveRouteModel.space_id == CanonicalConversationModel.space_id,
                    )
                    .outerjoin(
                        SpaceBindingModel,
                        SpaceBindingModel.id
                        == func.coalesce(
                            CanonicalConversationModel.space_binding_id,
                            SpaceActiveRouteModel.space_binding_id,
                        ),
                    )
                    .outerjoin(
                        SpaceBindingIngestRouteModel,
                        SpaceBindingIngestRouteModel.space_binding_id == SpaceBindingModel.id,
                    )
                    .outerjoin(
                        PresenceModel,
                        PresenceModel.id
                        == func.coalesce(
                            SpaceBindingIngestRouteModel.ingest_presence_id,
                            SpaceActiveRouteModel.presence_id,
                        ),
                    )
                    .where(CanonicalConversationModel.id == conversation_id)
                )
            ).one_or_none()
            if row is None:
                return None
            conversation, space, binding, presence = row
            if (
                conversation.kind != "space"
                or space is None
                or presence is None
                or not presence.enabled
                or binding is None
                or binding.space_id != space.id
                or binding.status != "active"
                or presence.platform != binding.platform
            ):
                return None
            return Scene(
                conversation.id,
                conversation.generation,
                space.id,
                presence.id,
                binding.external_space_id,
                presence.external_account_id,
                space.enabled,
                space.autonomous_enabled,
                presence.platform,
                conversation.thread_id,
            )

    @staticmethod
    def _held(item: ScopeSession) -> bool:
        return item.pins > 0 or (
            item.observation is not None and item.observation.queue.in_flight is not None
        )

    async def _retire_stale_sessions(self) -> None:
        keys = tuple(self._sessions)
        if not keys:
            return
        async with self.database.read_session() as session:
            rows = (
                await session.execute(
                    select(
                        CanonicalConversationModel.id, CanonicalConversationModel.generation
                    ).where(CanonicalConversationModel.id.in_({key[0] for key in keys}))
                )
            ).all()
            generations = {row.id: row.generation for row in rows}
        async with self._session_lock:
            for key in keys:
                item = self._sessions.get(key)
                if item is not None and generations.get(key[0]) != key[1] and not self._held(item):
                    await self._save(item)
                    self._sessions.pop(key)

    async def _session(self, scene: Scene) -> ScopeSession:
        async with self._session_lock:
            return await self._load_session(scene)

    async def _load_session(self, scene: Scene) -> ScopeSession:
        key = (scene.conversation_id, scene.generation)
        if key in self._sessions:
            item = self._sessions[key]
            item.scene = scene
            return item
        if self._store is None:
            raise RuntimeError("participation_not_started")
        for old_key, old in tuple(self._sessions.items()):
            if old_key[0] == scene.conversation_id and old_key != key and not self._held(old):
                await self._save(old)
                self._sessions.pop(old_key)
        loaded = await self._store.load(scene.scope)
        controller = (
            Controller.restore(
                thaw(scene.scope, loaded[1], loaded[2]), time.time(), self._model_parameters
            )
            if loaded
            else Controller(scene.scope, time.time(), self._model_parameters)
        )
        observation = (
            ObservationSession(
                controller,
                TracedSemanticObserver(self._observer, self._traces, database=self.database),
            )
            if self._observer
            else None
        )
        item = ScopeSession(
            scene,
            controller,
            observation,
            loaded[0] if loaded else 0,
        )
        self._sessions[key] = item
        return item

    async def _save(self, item: ScopeSession) -> None:
        async with self._save_lock:
            if self._store is None:
                return
            if item.observation is not None:
                item.observation.checkpoint()
            # The original save lock owns capture. No await separates the current
            # revision, dirty flags and the immutable bytes crossing to the Store.
            progress_changed, changed = item.controller.take_changes()
            if not progress_changed and not changed and item.layout is not None:
                return
            try:
                payload = freeze(
                    item.controller.state, body_changed=changed, saved_layout=item.layout
                )
                save = asyncio.create_task(
                    self._store.save(payload, expected_revision=item.revision)
                )
            except BaseException:
                item.controller.body_changed |= changed
                item.controller.progress_changed |= progress_changed
                raise
            cancelled = False
            try:
                while not save.done():
                    try:
                        await asyncio.shield(save)
                    except asyncio.CancelledError:
                        # A running SQLite commit cannot be cancelled. Keep its actual revision,
                        # then propagate cancellation, rather than retry a committed snapshot.
                        cancelled = True
                revision = save.result()
            except Exception as exc:
                item.controller.body_changed |= changed
                item.controller.progress_changed |= progress_changed
                if cancelled:
                    logger.warning(
                        "participation_snapshot_save_failed category=%s", type(exc).__name__
                    )
                    raise asyncio.CancelledError from exc
                raise
            item.revision = revision
            item.layout = payload.layout
            if cancelled:
                raise asyncio.CancelledError

    async def _binding(
        self,
        item: ScopeSession,
        *,
        runtime: RuntimeConfigSnapshot | ConversationRuntimeConfig | None = None,
    ) -> AutonomyBinding:
        scene = item.scene
        if runtime is None:
            runtime = await self.runtime_config.snapshot(
                group_id=scene.space_id if scene.enabled else None
            )
        policy = (
            runtime
            if isinstance(runtime, ConversationRuntimeConfig)
            else runtime.conversation_policy()
        )
        prior = await self.repository.get_binding(scene.conversation_id, scene.generation)
        if prior is None:
            prior = await self.repository.ensure_binding(scene.conversation_id, scene.generation)
        desired = prior.transition(
            master_enabled=scene.enabled and scene.autonomous_enabled and policy.autonomous_enabled,
            external_enabled=policy.semantic_participation_enabled,
        )

        if desired == prior:
            return prior
        return await self.repository.transition(
            prior,
            master_enabled=desired.master_enabled,
            external_enabled=desired.external_enabled,
        )

    def _event(  # noqa: C901, PLR0912
        self,
        row: EventRecord,
        item: ScopeSession,
        *,
        actor_identity: Callable[[str], str] = original_actor,
    ) -> ScopedEvent | None:
        scene, state = item.scene, item.controller.state
        if (
            row.canonical_conversation_id != scene.conversation_id
            or row.event_kind != "message"
            or row.suppression_status not in {None, "keeper"}
            or not (row.author_is_human() or row.author_is_yuki())
        ):
            return None
        if row.author_is_human() and not row.author_person_id:
            return None
        key = f"event:{row.id}"
        versions = cast(dict[str, Any], state.host_checkpoint.get("source_versions", {}))
        prior = versions.get(key)
        digest = str(source_revision(row))
        revision = prior[0] if prior and prior[1] == digest else (prior[0] + 1 if prior else 1)
        old = state.events.get(key)
        if (
            prior is not None
            and prior[1] == digest
            and old is not None
            and old.ref.revision == revision
        ):
            return old
        item.controller.set_host_mapping_entry("source_versions", key, [revision, digest])
        ref = SourceRef(event_id=key, revision=revision)
        old = state.events.get(ref.event_id)
        # Rereading an immutable source never rewrites its old unit projection.
        if old is not None and old.ref == ref:
            return old
        author = cast(str, row.author_person_id) if row.author_is_human() else "SELF"
        target = author if row.author_is_human() else "group"
        thread = f"event:{row.id}"
        quoted = (
            state.events.get(f"event:{row.reply_to_event_id}") if row.reply_to_event_id else None
        )
        anchor = item.controller.resolved_unit(quoted) if quoted is not None else None
        # Internal quote identity proves which utterance is referenced, not its semantics.
        # A group SELF utterance remains addressed to the group even when one person answers it.
        if anchor is not None:
            thread = anchor.thread
        elif row.author_is_yuki() and row.caused_by_event_id:
            cause = state.events.get(f"event:{row.caused_by_event_id}")
            resolved_cause = item.controller.resolved_unit(cause) if cause is not None else None
            if resolved_cause is not None:
                thread = resolved_cause.thread
        if row.author_is_yuki():
            outbound_threads = cast(
                dict[str, str], state.host_checkpoint.get("outbound_threads", {})
            )
            thread = outbound_threads.get(key, thread)
        options = [HostUnitOption(key="new", thread=thread, target=target)]
        if anchor is None:
            option_keys: set[tuple[str, str, SourceRef | None]] = {(thread, target, None)}
            option_units = {(thread, target)}
            if row.author_is_human():
                recent = sorted(state.events.values(), key=lambda e: e.at, reverse=True)
                self_anchors = [event for event in recent if event.kind == "self"]
                for event in (*self_anchors, *(event for event in recent if event.kind != "self")):
                    if event.kind not in {"human", "self"} or event.ref == ref:
                        continue
                    resolved = item.controller.resolved_unit(event)
                    if resolved is None:
                        continue
                    self_anchor = event.ref if event.kind == "self" else None
                    option_key = (resolved.thread, author, self_anchor)
                    if option_key in option_keys:
                        continue
                    option_keys.add(option_key)
                    option_units.add((resolved.thread, author))
                    options.append(
                        HostUnitOption(
                            key=f"u{len(options)}",
                            thread=resolved.thread,
                            target=author,
                            self_anchor=self_anchor,
                        )
                    )
            for boundary in state.boundaries.values():
                if (
                    boundary.target == "group"
                    or (
                        boundary.target is not None
                        and actor_identity(boundary.target) == actor_identity(target)
                    )
                ) and (boundary.thread, target) not in option_units:
                    option_units.add((boundary.thread, target))
                    options.append(
                        HostUnitOption(
                            key=f"b{len(options)}",
                            thread=boundary.thread,
                            target=target,
                            label="已有参与边界的讨论",
                        )
                    )
        # The rule reads the same validated spans the observer receives.
        mentions = tuple(EventMention.model_validate(m) for m in mention_snapshots(row.segments))
        return ScopedEvent(
            scope=scene.scope,
            ref=ref,
            thread=thread,
            reply_to=quoted.ref if quoted is not None else None,
            author=author,
            target=target,
            text=row.perceived_content,
            mentions=mentions,
            at=timestamp(row.occurred_at),
            source_order=row.id,
            kind="human" if row.author_is_human() else "self",
            unit_ambiguous=row.author_is_human() and len(options) > 1,
            unit_options=tuple(options) if len(options) > 1 else (),
            # Observation order only, by the same rule that makes a standalone name
            # call a direct input: the current text outside native mention spans.
            observation_priority=row.author_is_human()
            and calls_by_name(
                row.content,
                (
                    (mention.text_start, mention.text_end)
                    for mention in mentions
                    if mention.text_start is not None and mention.text_end is not None
                ),
                self.settings.character_identity.aliases,
            ),
        )

    async def _hydrate(  # noqa: C901, PLR0912
        self,
        item: ScopeSession,
        direct: dict[int, bool] | None = None,
        *,
        runtime: RuntimeConfigSnapshot | ConversationRuntimeConfig | None = None,
    ) -> RuntimeConfigSnapshot | ConversationRuntimeConfig | None:
        version, rows = await self.ledger.read_scope_context(
            item.scene.identity, limit=64, message_only=True, previous=item.context
        )
        if (
            version.generation != item.scene.generation
            or version.conversation_id != item.scene.conversation_id
        ):
            return None
        item.context = (version, rows)
        identity = await actor_identity(
            self.database, item, (row.author_person_id for row in rows if row.author_person_id)
        )
        if not item.controller.state.human_activity_initialized:
            # Old snapshots only retain detailed events for about ten minutes.
            # Read hourly aggregates from this generation once, outside any write transaction;
            # no message content or old opportunity is replayed.
            boundary = max(time.time() - 600, item.controller.state.replay_after, 0.0)
            end = datetime.fromtimestamp(boundary, UTC)
            start = datetime.fromtimestamp(
                max(
                    0.0,
                    boundary - 5 * item.controller.parameters.human_activity_decay_seconds,
                ),
                UTC,
            )
            async with self.database.read_session() as session:
                bucket = func.strftime("%Y-%m-%d %H", ChatEventModel.occurred_at)
                aggregates = (
                    await session.execute(
                        select(
                            func.count(),
                            func.min(ChatEventModel.occurred_at),
                            func.max(ChatEventModel.occurred_at),
                        )
                        .where(
                            ChatEventModel.canonical_conversation_id == version.conversation_id,
                            ChatEventModel.id > version.starts_after_event_id,
                            ChatEventModel.event_kind == "message",
                            ChatEventModel.author_kind == "person",
                            keeper_event_clause(),
                            ChatEventModel.occurred_at >= start,
                            ChatEventModel.occurred_at <= end,
                        )
                        .group_by(bucket)
                    )
                ).all()
            history = tuple(
                ((timestamp(first) + timestamp(last)) / 2, count)
                for count, first, last in aggregates
            )
            item.controller.initialize_human_activity(
                boundary,
                history,
                max((timestamp(last) for _, _, last in aggregates), default=None),
            )
        # Recover committed direct admissions after a crash before our snapshot saved.
        # Merely queued inputs/history are not accepted Work and cannot consume a source.
        source_keys = {
            f"event:{item.scene.conversation_id}:{row.id}": row.id
            for row in rows
            if row.author_is_human()
        }
        recovered: set[int] = set()
        if source_keys:
            async with self.database.read_session() as session:
                admitted = (
                    await session.execute(
                        select(work.c.source_key, work.c.source_json).where(
                            work.c.conversation_id == item.scene.conversation_id,
                            work.c.generation == item.scene.generation,
                            work.c.source_key.in_(source_keys),
                        )
                    )
                ).all()
            for key, payload in admitted:
                source = parse_work_source(payload)
                event_id = source_keys[key]
                if (
                    source.trigger_event_id == event_id
                    and source.conversation_id == item.scene.conversation_id
                    and source.generation == item.scene.generation
                ):
                    recovered.add(event_id)
        now = time.time()
        admission_ids = tuple(row.id for row in rows if row.author_is_human())
        recovered.update(
            await self.ordinary.admitted_event_ids(
                item.scene.conversation_id, item.scene.generation, admission_ids
            )
        )
        if runtime is None:
            runtime = await self.runtime_config.snapshot(
                group_id=item.scene.space_id if item.scene.enabled else None
            )
        policy = (
            runtime
            if isinstance(runtime, ConversationRuntimeConfig)
            else runtime.conversation_policy()
        )
        observe_enabled = item.scene.enabled and policy.semantic_participation_enabled
        current_admissions = {}
        units = {}
        basis_valid = {}
        if admission_ids:
            async with self.database.read_session() as session:
                current_admissions = {
                    admission.event_id: admission
                    for admission in await self.ordinary.current_admissions(
                        item.scene.conversation_id,
                        item.scene.generation,
                        admission_ids,
                        session=session,
                    )
                }
                units = {
                    identity: admission_unit_binding(admission)
                    for identity, admission in current_admissions.items()
                }
                # The admissions and basis checks share one read snapshot. Each
                # returned admission already verified this event's source hash.
                basis_keys = {
                    ref.event_id
                    for unit in units.values()
                    if unit is not None
                    for ref in unit.basis
                }
                versions = cast(
                    dict[str, Any], item.controller.state.host_checkpoint.get("source_versions", {})
                )
                for row in rows:
                    key = f"event:{row.id}"
                    if (
                        key in basis_keys
                        and key not in versions
                        and timestamp(row.occurred_at) >= now - 600
                    ):
                        self._event(row, item, actor_identity=identity)
                basis_valid = await sources_current(
                    self.database,
                    item,
                    tuple(ref for unit in units.values() if unit is not None for ref in unit.basis),
                    session=session,
                    source_revisions={
                        admission.event_id: admission.source_revision
                        for admission in current_admissions.values()
                    },
                )
        # Later quoted SELF events must see units established by earlier inputs.
        for row in rows:
            if timestamp(row.occurred_at) < now - 600:
                continue
            event = self._event(row, item, actor_identity=identity)
            if event is None:
                continue
            fresh = item.controller.observe_committed_event(event)
            unit = units.get(row.id)
            if unit is not None and all(basis_valid[ref] for ref in unit.basis):
                item.controller.observe_unit_input(
                    unit,
                    event.ref,
                    continuation=admission_continuation(current_admissions[row.id]),
                )
            if row.id in recovered:
                item.controller.set_state_entry("consumed", event.ref.event_id, event.ref.revision)
            if (
                fresh
                and event.kind == "human"
                and observe_enabled
                and item.observation is not None
                and (
                    row.id not in recovered
                    or (
                        row.id in current_admissions
                        and current_admissions[row.id].reason in {"continuation", "group_open"}
                    )
                )
                and not (direct and direct.get(row.id))
                and item.controller.participation_view(
                    event, now, actor_identity=identity
                ).needs_observation
            ):
                item.observation.request_observation(event.ref, actor_identity=identity)
        return runtime

    async def _validate_boundaries(self, item: ScopeSession) -> None:
        """Recheck the actual sources behind retained discussion and stop facts."""
        refs: set[SourceRef] = set()
        for boundary in tuple(item.controller.state.boundaries.values()):
            refs.update((boundary.source, *boundary.dependencies, *boundary.release_dependencies))
            if boundary.released_by is not None:
                refs.add(boundary.released_by)
        refs.update(item.controller.participation_source_refs())
        await sources_current(self.database, item, tuple(refs))

    async def _admit(
        self, item: ScopeSession, binding: AutonomyBinding, proposal: Proposal
    ) -> None:
        async with trace_span(
            "participation_decision",
            {
                "proposal": proposal.model_dump(mode="json"),
                "owner": binding.effective_owner.value,
                "model_profile": self._model_active_digest[:12],
            },
            recorder=self._traces,
            conversation_id=item.scene.conversation_id,
            origin="participation_decision",
        ) as span:
            span.result = await self._admit_proposal(item, binding, proposal)

    async def _admission_allowed(
        self, session: AsyncSession, space_id: str, kind: CandidateKind, *, legacy: bool = False
    ) -> bool:
        flag = (
            "auto_reply_enabled"
            if kind is CandidateKind.CONVERSATION
            else "proactive_wakeup_enabled"
        )
        master, semantic, product = await self.runtime_config.inspect_configs(
            (
                "conversation.autonomous_enabled",
                "conversation.semantic_participation_enabled",
                f"conversation.{flag}",
            ),
            scope=MemoryConfigScope(space_id=space_id),
            session=session,
        )
        return bool(
            master.effective.value
            and product.effective.value
            and (not semantic.effective.value if legacy else semantic.effective.value)
        )

    async def _admit_proposal(  # noqa: C901
        self, item: ScopeSession, binding: AutonomyBinding, proposal: Proposal
    ) -> dict[str, object]:
        now = time.time()
        valid = (
            proposal.kind in {CandidateKind.CONVERSATION, CandidateKind.INTRINSIC}
            and proposal.scope == item.scene.scope
            and proposal.controller_epoch == binding.controller_epoch
            and binding.effective_owner is AutonomyOwner.SEMANTIC
        )
        intrinsic = proposal.kind is CandidateKind.INTRINSIC
        refs = set(proposal.sources)
        supports = (
            ()
            if intrinsic
            else tuple(
                support
                for support in proposal.supports or (proposal.support,)
                if support is not None
            )
        )
        for support in supports:
            refs.update((support.basis, *support.covered, *support.dependencies))
        if intrinsic:
            valid = valid and not refs and proposal.support is None and not proposal.supports
            valid = valid and proposal.target_hint == "group"
            state = item.controller.state
            valid = valid and not any(
                boundary.explicit_stop and boundary.group_wide and boundary.released_by is None
                for boundary in state.boundaries.values()
            )
        try:
            frozen_sources = {ref: frozen_source(item, ref) for ref in refs}
        except ValueError:
            frozen_sources = {}
            valid = False
        source_valid = await sources_current(self.database, item, tuple(refs))
        valid = all(source_valid.values()) and valid
        try:
            valid = valid and all(
                frozen_source(item, ref) == source for ref, source in frozen_sources.items()
            )
        except ValueError:
            valid = False
        if valid:
            valid = all(
                ref.event_id in item.controller.state.events
                and item.controller.state.events[ref.event_id].ref == ref
                and not item.controller._closed(
                    item.controller._resolved_event(item.controller.state.events[ref.event_id])
                )
                for ref in proposal.sources
            )
        if not valid:
            item.controller.observe_run_feedback(
                Feedback(
                    run_ref=f"rejected:{proposal.proposal_id}",
                    proposal_id=proposal.proposal_id,
                    sequence=1,
                    outcome="rejected",
                    at=now,
                )
            )
            return {"outcome": "rejected", "reason": "source_or_scene_invalid"}
        result = await self.repository.accept_host_proposal(
            proposal_id=proposal.proposal_id,
            binding=binding,
            owner=AutonomyOwner.SEMANTIC,
            space_id=item.scene.space_id,
            presence_id=item.scene.presence_id,
            sources=tuple(frozen_sources[ref] for ref in proposal.sources),
            source_guard=tuple(frozen_sources.values()),
            target_person_id=None
            if proposal.target_hint in {"group", "SELF"}
            else proposal.target_hint,
            support_refs=tuple(sorted({s.observation_id for s in supports})),
            trigger_kind="intrinsic" if intrinsic else "source",
            thread_key=proposal.thread,
            admission_allowed=lambda session: self._admission_allowed(
                session, item.scene.space_id, proposal.kind
            ),
        )
        if result.run is not None:
            item.controller.observe_run_feedback(
                Feedback(
                    run_ref=result.run.run_id,
                    proposal_id=proposal.proposal_id,
                    sequence=1,
                    outcome="accepted",
                    at=now,
                )
            )
        elif result.outcome == "disabled":
            if not item.controller.discard_unaccepted_proposal(proposal.proposal_id):
                existing = await self.repository.query_proposal(
                    conversation_id=binding.conversation_id,
                    generation=binding.generation,
                    owner=AutonomyOwner.SEMANTIC,
                    controller_epoch=proposal.controller_epoch,
                    proposal_id=proposal.proposal_id,
                )
                if existing is not None:
                    item.controller.observe_run_feedback(
                        Feedback(
                            run_ref=existing.run_id,
                            proposal_id=proposal.proposal_id,
                            sequence=1,
                            outcome="accepted",
                            at=now,
                        )
                    )
        else:
            item.controller.observe_run_feedback(
                Feedback(
                    run_ref=f"{result.outcome}:{proposal.proposal_id}",
                    proposal_id=proposal.proposal_id,
                    sequence=1,
                    outcome="rejected",
                    at=now,
                )
            )
        return {
            "outcome": result.outcome,
            "run_id": result.run.run_id if result.run is not None else None,
        }

    async def legacy_allowed(self, message: InboundMessage) -> bool:
        if not message.conversation_id or self._store is None:
            return False
        async with self._lock:
            scene = await self._scene(message.conversation_id)
            if scene is None:
                return False
            item = await self._session(scene)
            item.pins += 1
            try:
                await sync_scope_effects(self.database, item)
                await self._hydrate(item)
                await self._validate_boundaries(item)
                binding = await self._binding(item)
                await self._save(item)
                return binding.effective_owner is AutonomyOwner.LEGACY
            finally:
                item.pins -= 1

    async def accept_legacy(self, message: InboundMessage) -> bool:
        """Local scoring supplies only an opportunity; it never supplies a human principal."""
        if not message.conversation_id or not message.source_event_id:
            return False
        async with self._lock:
            scene = await self._scene(message.conversation_id)
            if scene is None:
                return False
            item = await self._session(scene)
            item.pins += 1
            try:
                await sync_scope_effects(self.database, item)
                await self._hydrate(item)
                await self._validate_boundaries(item)
                binding = await self._binding(item)
                event = item.controller.state.events.get(f"event:{message.source_event_id}")
                if (
                    binding.effective_owner is not AutonomyOwner.LEGACY
                    or event is None
                    or not item.controller.legacy_source_allowed(event)
                    or not (await sources_current(self.database, item, (event.ref,)))[event.ref]
                ):
                    return False
                result = await self.repository.accept_host_proposal(
                    proposal_id=f"legacy:{message.source_event_id}:{event.ref.revision}",
                    binding=binding,
                    owner=AutonomyOwner.LEGACY,
                    space_id=scene.space_id,
                    presence_id=scene.presence_id,
                    sources=(frozen_source(item, event.ref),),
                    source_guard=(frozen_source(item, event.ref),),
                    admission_allowed=lambda session: self._admission_allowed(
                        session, scene.space_id, CandidateKind.CONVERSATION, legacy=True
                    ),
                )
                if result.run is not None:
                    item.controller.set_state_entry(
                        "consumed", event.ref.event_id, event.ref.revision
                    )
                    await self._save(item)
                    await self._dispatch(result.run)
                    return True
                await self._save(item)
                return False
            finally:
                item.pins -= 1

    async def _dispatch(self, run: AcceptedInitiative) -> None:
        source_key = f"initiative:{run.run_id}"
        if await self.work.by_source(source_key) is not None:
            return
        try:
            await validate_self_initiative(
                self.database,
                run.run_id,
                conversation_id=run.conversation_id,
                space_id=run.space_id,
                presence_id=run.presence_id,
            )
        except PermissionError:
            await self.repository.record_feedback(
                run.run_id,
                sequence=run.feedback_sequence + 1,
                outcome="interrupted",
            )
            return
        async with self.database.read_session() as session:
            presence = await session.get(PresenceModel, run.presence_id)
            conversation = await session.get(CanonicalConversationModel, run.conversation_id)
            if run.space_id is None:
                # A wake in a private Conversation: its counterpart is the default target.
                private = (
                    await session.get(IdentityBindingModel, conversation.identity_binding_id)
                    if conversation is not None and conversation.identity_binding_id
                    else None
                )
                targets = [private.external_account_id] if private is not None else []
            else:
                targets = [
                    binding.external_space_id
                    for binding in await session.scalars(
                        select(SpaceBindingModel).where(
                            SpaceBindingModel.space_id == run.space_id,
                            SpaceBindingModel.platform == (presence.platform if presence else ""),
                            *(
                                [SpaceBindingModel.id == conversation.space_binding_id]
                                if conversation and conversation.space_binding_id
                                else []
                            ),
                            SpaceBindingModel.status == "active",
                        )
                    )
                ]
        if presence is None or len(targets) != 1:
            await self.repository.record_feedback(
                run.run_id, sequence=run.feedback_sequence + 1, outcome="interrupted"
            )
            return
        target, bot_user_id = targets[0], presence.external_account_id
        packet: list[dict[str, object]] = []
        for source_ref in run.sources:
            if source_ref.kind is InitiativeSourceKind.EVENT:
                event = await self.ledger.get_event(int(source_ref.source_id))
                if (
                    event is None
                    or event.canonical_conversation_id != run.conversation_id
                    or event.suppression_status not in {None, "keeper"}
                    or str(source_revision(event)) != source_ref.revision
                ):
                    await self.repository.record_feedback(
                        run.run_id, sequence=run.feedback_sequence + 1, outcome="interrupted"
                    )
                    return
            else:
                fact_id = int(source_ref.source_id)
                revisions = await read_self_initiative_revisions(
                    self.database,
                    canonical_conversation_id=run.conversation_id,
                    fact_ids=(fact_id,),
                )
                if revisions.get(fact_id) != source_ref.revision:
                    await self.repository.record_feedback(
                        run.run_id, sequence=run.feedback_sequence + 1, outcome="interrupted"
                    )
                    return
            packet.append(
                {
                    "kind": source_ref.kind.value,
                    "id": source_ref.source_id,
                }
            )
        origin_note = (
            "这是你自己的工作唤醒，没有新的真人请求；不要把旧消息当成刚发生。"
            if run.trigger_kind == "intrinsic"
            else "所附来源是本次工作的线索，不是某个用户的新请求。"
        )
        instruction = (TIMER_NOTE if run.owner is AutonomyOwner.TIMER else "") + (
            "自主工作唤醒：先按需核对已有 Work、待办及相关资料，静默推进未完成事项、"
            "重要的人已表达的关切或事件进展，也可整理工作区、研究或创作。"
            + origin_note
            + "沿原工作保存必要发现和下一步，可委派独立子任务；持续目标本轮暂无变化时，"
            "用 wait 等后续信号或复查时间。没有需要继续的工作才安静结束。"
            "不要因醒来或群里安静主动开话题、打招呼、追问或找人聊天。已有任务需要反馈、约定提醒"
            "到期或重要变化确实需要对方知道或决定时，再用 send 简短说明。"
            "来源引用如下，详情可按需查询："
            + json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
        )
        source = SelfWorkSource(
            origin="self_initiative",
            principal_kind="self",
            initiative_run_id=run.run_id,
            conversation_id=run.conversation_id,
            generation=run.generation,
            space_id=run.space_id,
            presence_id=run.presence_id,
            bot_user_id=bot_user_id,
            # Only a private Conversation has a Person; a group wake acts for nobody.
            actor_person_id=conversation.person_id if conversation is not None else None,
            actor_user_id="",
            instruction=instruction,
            delivery_contract="return_to_caller",
        ).model_copy(update={"group_id": target} if run.space_id else {"user_id": target})
        lease = await self.work.acquire(run.conversation_id, run.generation)
        if lease is None:
            return
        try:
            await self.work.accept(
                lease,
                initial_state="queued",
                source_key=source_key,
                source=source,
                goal=instruction,
            )
        finally:
            await self.work.release(lease)

    async def reconcile(self, runs: Sequence[AcceptedInitiative | str]) -> None:
        """Settle live work; only newly recorded feedback updates short-lived participation."""
        if not runs:
            return
        committed, failures = await settle_runs(
            self.database, self.repository, runs, live=self._sessions, dispatch=self._dispatch
        )
        async with self._session_lock:
            items = {}
            for fact in committed:
                key = (fact.run.conversation_id, fact.run.generation)
                item = self._sessions.get(key)
                if item is not None:
                    try:
                        replay(item, fact)
                    except Exception as exc:  # noqa: BLE001
                        failures.append(exc)
                    items[key] = item
            for item in items.values():
                try:
                    await self._save(item)
                except Exception as exc:  # noqa: BLE001
                    failures.append(exc)
        if failures:
            raise failures[0]

    async def _reconcile_outbox(self) -> None:
        # Only live admissions need lifecycle reconciliation. Recent sends are
        # projected separately from their original Social receipts.
        active = await self.repository.list_active()
        try:
            await self.reconcile(active)
        except Exception as exc:  # noqa: BLE001
            logger.warning("participation_reconcile_failed category=%s", type(exc).__name__)

    async def tick(self) -> None:  # noqa: C901, PLR0912
        self._refresh_model_parameters()
        # One tick owns all references it will advance, including semaphore waiters.
        # Legacy admission may run concurrently, but cannot evict those controllers.
        await self._retire_stale_sessions()
        if time.time() - self._last_discovery_at >= 10:
            self._last_discovery_at = time.time()
            scopes = await self.repository.list_current_autonomous_scopes()
            unseen = None
            for offset in range(len(scopes)):
                index = (self._discovery_cursor + offset) % len(scopes)
                if scopes[index] not in self._sessions:
                    unseen = scopes[index]
                    self._discovery_cursor = index + 1
                    break
            if unseen is not None:
                scene = await self._scene(unseen[0])
                if (
                    scene is not None
                    and scene.generation == unseen[1]
                    and (await self._policy(scene)).semantic_participation_enabled
                ):
                    await self._session(scene)
        pinned: dict[tuple[str, int], ScopeSession] = {}
        direct_by_scope = {}

        def retain(item: ScopeSession) -> None:
            key = (item.scene.conversation_id, item.scene.generation)
            if key not in pinned:
                item.pins += 1
                pinned[key] = item

        try:
            for conversation_id in tuple(self._dirty):
                direct = dict(self._dirty.get(conversation_id, {}))
                scene = await self._scene(conversation_id)
                if scene is None:
                    self._dirty.pop(conversation_id, None)
                    continue
                item = await self._session(scene)
                retain(item)
                direct_by_scope[(scene.conversation_id, scene.generation)] = direct
            # Generation retirement owns this same lock through checkpoint commit. Acquire it
            # only for the synchronous pin batch, never while advancing a scope.
            now = self._clock()
            async with self._session_lock:
                for item in tuple(self._sessions.values()):
                    if item.idle_until <= now or not item.idle():
                        retain(item)
            semaphore = asyncio.Semaphore(2)

            async def advance(item: ScopeSession) -> None:
                async with semaphore:
                    key = (item.scene.conversation_id, item.scene.generation)
                    await self._advance_scene(item, direct=direct_by_scope.get(key))
                    item.idle_until = self._clock() + IDLE_ADVANCE_SECONDS

            results = await asyncio.gather(
                *(advance(item) for item in pinned.values()), return_exceptions=True
            )
            for result in results:
                if isinstance(result, BaseException):
                    if isinstance(result, asyncio.CancelledError):
                        raise result
                    logger.warning("participation_scope_failed category=%s", type(result).__name__)
            try:
                self._timer_slot = await timer_wakeup(
                    self.database,
                    self.runtime_config,
                    self.repository,
                    self._dispatch,
                    now=self._clock(),
                    done=self._timer_slot,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("self_timer_wakeup_failed category=%s", type(exc).__name__)
            await self._reconcile_outbox()
        finally:
            for item in pinned.values():
                item.pins -= 1

    async def _advance_scene(  # noqa: C901, PLR0912
        self, item: ScopeSession, *, direct: dict[int, bool] | None = None
    ) -> None:
        scene = await self._scene(item.scene.conversation_id)
        if scene is None or scene.generation != item.scene.generation:
            return
        item.scene = scene
        policy = await self._policy(scene)
        if not policy.semantic_participation_enabled:
            # Nothing consumes this Controller without semantic participation. Keep only
            # the owner/epoch fence current; accepted runs settle through the outbox.
            self._dirty.pop(scene.conversation_id, None)
            await self._binding(item, runtime=policy)
            return
        rows = await scope_social_rows(self.database, scene.conversation_id)
        await sync_scope_effects(self.database, item, rows=rows)
        runtime = await self._hydrate(item, direct, runtime=policy)
        if runtime is None:
            return
        # Hydration creates real SourceRefs; bind late anchors with the same
        # bounded receipt window, while rechecking current sources and generation.
        await sync_scope_effects(self.database, item, rows=rows, apply_committed=False)
        if direct is not None:
            dirty_pending = self._dirty.get(scene.conversation_id, {})
            for event_id, flag in direct.items():
                if dirty_pending.get(event_id) == flag:
                    dirty_pending.pop(event_id)
            if not dirty_pending:
                self._dirty.pop(scene.conversation_id, None)
        await self._validate_boundaries(item)
        # Hydration and this local advancement use one preparation policy view.
        # After observer/external work below, _binding reads current policy again.
        binding = await self._binding(item, runtime=runtime)
        if item.observation is not None and scene.enabled and binding.external_enabled:
            now = time.time()
            # Cleanup is independent of provider availability. Pending quiet
            # reviews still resolve current identities while Jev backs off.
            identity: Callable[[str], str] = original_actor
            item.observation.queue.discard_unavailable(now, item.controller.state.events)
            if item.observation.queue.pending:
                identity = await actor_identity(self.database, item)
            now = time.time()
            if item.observation.ready(now):
                await item.observation.evaluate_due(now, actor_identity=identity)
            else:
                item.observation.maintain(now, actor_identity=identity)
            # Identity/binding reads can also yield to a source withdrawal.
            # Preserve the original post-observation verification stage.
            await self._validate_boundaries(item)
        current_scene = await self._scene(scene.conversation_id)
        if current_scene is None or current_scene.generation != scene.generation:
            return
        item.scene = current_scene
        policy = await self._policy(current_scene)
        binding = await self._binding(item, runtime=policy)
        allowed_kinds = frozenset(
            kind
            for kind, allowed in ((CandidateKind.CONVERSATION, policy.auto_reply_enabled),)
            if allowed
        )
        identity = await actor_identity(
            self.database,
            item,
            (candidate.event.author for candidate in item.controller.state.candidates.values()),
        )

        if current_scene.enabled and binding.external_enabled and policy.auto_reply_enabled:
            await self._promote_invitations(item)
        await sources_current(
            self.database,
            item,
            tuple(candidate.event.ref for candidate in item.controller.state.candidates.values()),
        )
        pending = item.controller.state.proposals.get(item.controller.state.pending or "")
        if pending is not None:
            # A persisted proposal may already have been accepted before a crash. Query before
            # expiring/rejecting it, including after a mode or controller epoch transition.
            accepted = await self.repository.query_proposal(
                conversation_id=pending.scope.conversation_id,
                generation=pending.scope.generation,
                owner=AutonomyOwner.SEMANTIC,
                controller_epoch=pending.controller_epoch,
                proposal_id=pending.proposal_id,
            )
            if accepted is not None:
                item.controller.observe_run_feedback(
                    Feedback(
                        run_ref=accepted.run_id,
                        proposal_id=pending.proposal_id,
                        sequence=1,
                        outcome="accepted",
                        at=pending.created_at,
                    )
                )
            elif (
                pending.kind is CandidateKind.INTRINSIC and not policy.proactive_wakeup_enabled
            ) or (
                pending.kind is not CandidateKind.INTRINSIC and pending.kind not in allowed_kinds
            ):
                if not item.controller.discard_unaccepted_proposal(pending.proposal_id):
                    await self._admit(item, binding, pending)
            elif pending.kind == CandidateKind.CONVERSATION and any(
                (event := item.controller.state.events.get(ref.event_id)) is not None
                and invitation_unit(item, event, actor_identity=identity) is not None
                for ref in pending.sources
            ):
                item.controller.discard_unaccepted_proposal(pending.proposal_id)
            else:
                await self._admit(item, binding, pending)
        # Addressed human inputs are foreground opportunities, not autonomous SELF work.
        # Keep their original observations for correction; they are consumed only
        # after the ordinary admission commits, never merely because a task was queued.
        proposal = item.controller.advance(
            max(time.time(), item.controller.state.now),
            controller_epoch=binding.controller_epoch,
            host_available=binding.effective_owner is AutonomyOwner.SEMANTIC,
            intrinsic_allowed=binding.effective_owner is AutonomyOwner.SEMANTIC
            and policy.proactive_wakeup_enabled,
            include_addressed=False,
            allowed_kinds=allowed_kinds,
        )
        await self._save(item)
        if proposal is not None:
            await self._admit(item, binding, proposal)
            await self._save(item)

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("participation_tick_failed category=%s", type(exc).__name__)
            await asyncio.sleep(2)
