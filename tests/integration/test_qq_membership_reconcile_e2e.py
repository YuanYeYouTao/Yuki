"""A historical QQ label cannot poison the connection's other route checks.

Unaddressable labels must neither be mistaken for another QQ number nor change
existing routes. Other groups still recover. A gateway error is not a label.
Use a real Registry, OneBot operations, RouteMonitor and synthetic SQLite data.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.support.canonical_identity import ensure_presence, ensure_space
from tests.support.gateway import builtin_registry
from tests.support.social_identity_cases import Bot

from yuki.conversation.canonical_db_models import (
    SpaceActiveRouteModel,
    SpaceBindingIngestRouteModel,
)
from yuki.identity.db_models import SpaceBindingModel
from yuki.identity.routing import PresenceRouter, RouteMonitor

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "qq-membership-reconcile.json"


async def _routes(database):
    async with database.read_session() as session:
        rows = await session.execute(
            select(SpaceBindingModel, SpaceActiveRouteModel, SpaceBindingIngestRouteModel)
            .outerjoin(
                SpaceActiveRouteModel, SpaceActiveRouteModel.space_id == SpaceBindingModel.space_id
            )
            .outerjoin(SpaceBindingIngestRouteModel)
        )
        return {
            binding.external_space_id: (
                (send.presence_id, send.route_generation, send.revision) if send else None,
                (ingest.ingest_presence_id, ingest.route_generation, ingest.revision)
                if ingest
                else None,
            )
            for binding, send, ingest in rows
        }


async def test_legacy_qq_group_name_does_not_interrupt_connection_reconciliation(database):
    bot = Bot("80001")
    registry = builtin_registry()
    router = PresenceRouter(database, registry)
    monitor = RouteMonitor(router)
    legacy = "旧群名"
    aliases = ["20_007", "020007", "+20007", "２０００７", "-20007", "0"]
    now = datetime.now(UTC)
    async with database.immediate_session() as session:
        presence = await ensure_presence(session, bot.self_id)
        old = await ensure_space(session, legacy)
        binding_id = await session.scalar(
            select(SpaceBindingModel.id).where(SpaceBindingModel.space_id == old)
        )
        session.add(
            SpaceActiveRouteModel(
                space_id=old,
                space_binding_id=binding_id,
                presence_id=presence,
                created_at=now,
                updated_at=now,
            )
        )
        session.add(
            SpaceBindingIngestRouteModel(
                space_binding_id=binding_id,
                ingest_presence_id=presence,
                created_at=now,
                updated_at=now,
            )
        )
        for label in aliases:
            await ensure_space(session, label)
        await ensure_space(session, "20002")

    before = await _routes(database)
    # The shared database template already contains other valid QQ groups.
    valid = before.keys() - {legacy, *aliases}
    registry.connect(bot, provider_id="snowluma", presence_id=presence)
    await monitor.on_connection_change()
    after = await _routes(database)
    pin = (presence, 1, 1)
    assert before[legacy] == (pin, pin)
    assert after == {**before, **dict.fromkeys(valid, (pin, pin))}
    await monitor.on_connection_change()
    assert await _routes(database) == after

    from yuki.gateway.social import MembershipAddressUnavailable

    with pytest.raises(MembershipAddressUnavailable):
        await router.space_send_pin_healthy(old)
    groups = {
        params["group_id"] for action, params in bot.calls if action == "get_group_member_info"
    }
    assert groups == {int(group) for group in valid}

    failure = ValueError("gateway response decoding")

    async def broken_api(action, **params):
        raise failure

    bot.call_api = broken_api
    with pytest.raises(ValueError) as caught:
        await monitor.on_connection_change()
    assert caught.value is failure
    assert await _routes(database) == after
    ARTIFACT.parent.mkdir(exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "probed_groups": sorted(groups),
                "before": before,
                "after": after,
                "legacy_pin": "unknown",
                "gateway_error": type(failure).__name__,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
