"""Real DB/route host contracts with synthetic semantics, never a real Jev/QQ call."""

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from tests.support.event_seed import seed_event
from yuki_participation.models import Choice, Observation
from yuki_participation.rubric import CRITERIA, REVISION

from yuki.config import BotIdentity
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    SpaceActiveRouteModel,
)
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage, SenderIdentity
from yuki.identity.db_models import CanonicalSpaceModel, SpaceBindingModel
from yuki.persistence.repositories import EventLedgerRepository
from yuki.services.participation_snapshot import AsyncSnapshotStore
from yuki.services.semantic_participation import SemanticParticipationService

pytestmark = pytest.mark.asyncio


def _choice(dimension, option):
    return Choice(
        choice=option,
        probabilities={key: float(key == option) for key in CRITERIA[dimension]},
    )


def _observation(snapshot, *, unknown=False, act="invite_yuki", unit=None):
    answers = {
        "interaction_mark": _choice("interaction_mark", "unknown" if unknown else act),
        "information_state": _choice("information_state", "unknown" if unknown else "refine"),
        "floor_state": _choice("floor_state", "unknown" if unknown else "yuki"),
        "boundary_scope": _choice("boundary_scope", "unknown" if unknown else "target_thread"),
    }
    resolved = None
    if snapshot.focus.unit_ambiguous:
        selected = "unknown" if unknown else unit or snapshot.focus.unit_options[0].key
        answers["unit_selection"] = Choice(
            choice=selected,
            probabilities={
                **{
                    option.key: float(option.key == selected)
                    for option in snapshot.focus.unit_options
                },
                "unknown": float(selected == "unknown"),
            },
        )
        resolved = next((o for o in snapshot.focus.unit_options if o.key == selected), None)
    return Observation(
        observation_id=f"fixture:{snapshot.focus.ref.event_id}:{snapshot.sequence}",
        snapshot=snapshot,
        provider="synthetic_fixture",
        model_revision="test",
        rubric_revision=REVISION,
        received_at=max(time.time(), snapshot.issued_at),
        answers=answers,
        resolved_unit=resolved,
    )


class Observer:
    def __init__(self, *, unknown=False):
        self.unknown = unknown
        self.calls = []
        self.aclose = AsyncMock()

    async def evaluate(self, snapshot, **_kwargs):
        self.calls.append(snapshot)
        return _observation(snapshot, unknown=self.unknown)


async def _event_and_route(
    database, ledger, *, group="2001", content="Yuki也来说说吧", age_seconds=40
):
    event, _ = await seed_event(
        ledger,
        bot_user_id="8000",
        origin_key=str(uuid4()),
        scope_type=ScopeType.GROUP,
        sender_user_id="1001",
        direction="inbound",
        content=content,
        group_id=group,
        occurred_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
    )
    async with database.immediate_session() as db:
        conv = await db.get(CanonicalConversationModel, event.canonical_conversation_id)
        space = await db.get(CanonicalSpaceModel, conv.space_id)
        space.enabled = space.autonomous_enabled = True
        binding = await db.scalar(
            select(SpaceBindingModel).where(
                SpaceBindingModel.space_id == conv.space_id,
                SpaceBindingModel.status == "active",
            )
        )
        route = await db.get(SpaceActiveRouteModel, conv.space_id)
        if route is None:
            db.add(
                SpaceActiveRouteModel(
                    space_id=conv.space_id,
                    space_binding_id=binding.id,
                    presence_id=event.ingress_presence_id,
                    route_generation=1,
                    paused=False,
                    revision=1,
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )
    return event


def _message(event):
    return InboundMessage(
        ingress_key=event.origin_key,
        native_message_id=event.origin_key,
        event_type="message",
        scope_type=ScopeType.GROUP,
        sender=SenderIdentity(user_id=event.sender_user_id),
        text=event.content,
        bot_user_id=event.bot_user_id,
        group_id=event.group_id,
        conversation_id=event.canonical_conversation_id,
        presence_id=event.ingress_presence_id,
        source_event_id=event.id,
    )


async def _host(database, tmp_path, *, observer=True, clock=time.time):
    from yuki.admin.models import ConversationRuntimeConfig

    policy = ConversationRuntimeConfig(
        autonomous_debounce_seconds=3,
        autonomous_admission_threshold=1,
        autonomous_batch_limit=64,
        autonomous_presence_window_seconds=300,
        interrupt_autonomous_on_new_message=True,
        autonomous_enabled=True,
        semantic_participation_enabled=True,
        auto_reply_enabled=True,
        proactive_wakeup_enabled=True,
    )
    from tests.conftest import make_settings

    from yuki.admin.config_service import RuntimeConfigService

    config = RuntimeConfigService(
        settings=make_settings(database.url, conversation_semantic_participation_enabled=True),
        database=database,
    )
    host = SemanticParticipationService(
        database=database,
        ledger=EventLedgerRepository(database),
        settings=SimpleNamespace(
            character_identity=BotIdentity("Yuki", ("Yuki", "由纪")),
            semantic_participation_model_config_file=tmp_path / "autonomous-model.json",
        ),
        runtime_config=SimpleNamespace(
            inspect_configs=config.inspect_configs,
            snapshot=AsyncMock(return_value=SimpleNamespace(conversation_policy=lambda: policy)),
            participation_policy=AsyncMock(return_value=policy),
        ),
        validate_turn_snapshot=AsyncMock(return_value=True),
        promote=AsyncMock(),
        clock=clock,
    )
    host._store = await AsyncSnapshotStore.open(tmp_path / f"participation-{uuid4()}.db")
    host._observer = Observer() if observer else None
    return host, policy


async def _item(host, event):
    scene = await host._scene(event.canonical_conversation_id)
    assert scene is not None, "fixture must use the real route resolver"
    item = await host._session(scene)
    await host._hydrate(item)
    return item
